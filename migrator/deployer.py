"""
migrator/deployer.py
--------------------
Site Initializer auto-deploy helper for the Drupal → Liferay migration tool.

Given a packaged Site Initializer Client Extension (a single ``.zip`` file)
and the path to a Liferay bundles folder, this module:

1. Computes a SHA-256 digest of the ZIP bytes so callers can decide whether
   the deploy is worth repeating (idempotency lives at the call-site, in
   :class:`~migrator.state.MigrationState`).
2. Copies the ZIP into ``<bundles>/osgi/client-extensions/`` atomically —
   write to a sibling ``.tmp`` file, then ``os.replace`` so OSGi never sees
   a half-written archive.
3. Tails the active Liferay log (newest ``<bundles>/logs/liferay.*.log``,
   falling back to ``<bundles>/tomcat/logs/catalina.out`` if no daily log
   has been rolled yet) waiting for either the Liferay ``STARTED {erc}``
   line (success) or a matching ``FAILED`` / ``ERROR`` line for the same
   ERC, with a configurable timeout.

This module is **I/O only** — no business logic, no Drupal/Liferay
HTTP calls, no SQL.  Idempotency, hashing-vs-state lookup, and CLI
plumbing are all handled by ``migrator.cli``.

Public API
----------
* :func:`compute_si_digest` — SHA-256 of a file's bytes.
* :func:`deploy_site_initializer` — top-level entry point.
* :class:`DeployTimeout` — log marker never appeared within the timeout.
* :class:`DeployFailed` — Liferay reported a deploy failure for *erc*.

Example
-------
>>> from pathlib import Path
>>> from migrator.deployer import deploy_site_initializer
>>> deploy_site_initializer(
...     zip_path=Path("client-extensions/drupal-schema-acme.zip"),
...     erc="drupal-schema-acme",
...     bundles_path=Path("/opt/liferay/bundles"),
...     timeout_s=180,
... )
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class DeployError(RuntimeError):
    """Base class for all auto-deploy failures."""


class DeployTimeout(DeployError):
    """The expected ``STARTED {erc}`` line never appeared within *timeout_s*."""


class DeployFailed(DeployError):
    """Liferay reported a deploy failure for the given ERC.

    Attributes
    ----------
    erc:
        ExternalReferenceCode of the CE that failed to start.
    log_excerpt:
        The matched log line (or a short excerpt around it) for diagnostics.
    """

    def __init__(self, erc: str, log_excerpt: str) -> None:
        self.erc = erc
        self.log_excerpt = log_excerpt
        super().__init__(f"Liferay deploy failed for {erc}: {log_excerpt}")


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------

@dataclass
class DeployResult:
    """Outcome of a successful auto-deploy."""

    erc: str
    """ExternalReferenceCode of the deployed CE."""

    digest: str
    """SHA-256 (hex) of the deployed ZIP bytes."""

    target_zip: Path
    """Final path of the ZIP inside ``<bundles>/osgi/client-extensions/``."""

    started_line: str
    """The ``STARTED {erc}`` log line that confirmed the deploy."""

    elapsed_s: float
    """Wall-clock seconds between copy completion and the ``STARTED`` line."""


# ---------------------------------------------------------------------------
# Digest helper
# ---------------------------------------------------------------------------

def compute_si_digest(zip_path: Path) -> str:
    """Return the lowercase SHA-256 hex digest of *zip_path*'s bytes.

    Used by callers to decide whether the ZIP about to be deployed differs
    from the last one recorded in the state DB.  Streams the file in 64 KiB
    chunks so the helper does not blow up the heap on large CEs.

    Raises
    ------
    FileNotFoundError
        If *zip_path* does not exist.
    """
    if not zip_path.exists():
        raise FileNotFoundError(f"ZIP not found: {zip_path}")

    h = hashlib.sha256()
    with zip_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

def _client_extensions_dir(bundles_path: Path) -> Path:
    """Return ``<bundles>/osgi/client-extensions`` (existence not enforced)."""
    return bundles_path / "osgi" / "client-extensions"


def _catalina_out(bundles_path: Path) -> Path:
    """Return ``<bundles>/tomcat/logs/catalina.out`` (existence not enforced).

    Kept for backwards compatibility with older setups; new code should
    call :func:`_resolve_log_path` which prefers the daily Liferay log.
    """
    return bundles_path / "tomcat" / "logs" / "catalina.out"


def _resolve_log_path(bundles_path: Path) -> Path:
    """Locate the log file most likely to contain ``STARTED <erc>`` lines.

    Liferay 7.4+ writes the bulk of its application log to
    ``<bundles>/logs/liferay.<YYYY-MM-DD>.log`` (rolled daily by Logback).
    On many setups the legacy ``<bundles>/tomcat/logs/catalina.out``
    stays empty — Tomcat only redirects ``System.out`` there, and most
    Liferay subsystems (including ``BundleStartStopLogger`` and
    ``BundleSiteInitializer``) bypass it.

    Resolution order:

    1. Newest ``<bundles>/logs/liferay.*.log`` (mtime descending).
       This is what the operator actually sees when troubleshooting,
       and it always carries the ``STARTED`` / ``Initializing`` /
       ``Initialized`` lines we tail for.
    2. ``<bundles>/tomcat/logs/catalina.out`` as a last resort, for
       legacy or unusual logging configurations.

    The function is total: when *no* candidate exists yet (e.g. Liferay
    has not started since the workspace was bootstrapped), we still
    return the catalina.out path so the caller can create/tail it
    when it appears.
    """
    liferay_logs_dir = bundles_path / "logs"
    if liferay_logs_dir.is_dir():
        candidates = sorted(
            liferay_logs_dir.glob("liferay.*.log"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if candidates:
            return candidates[0]
    return _catalina_out(bundles_path)


def _validate_bundles_path(bundles_path: Path) -> None:
    """Raise :class:`FileNotFoundError` with a friendly message if the
    expected bundle layout is not present.

    The deployer requires both the ``osgi/client-extensions`` deploy folder
    (or its parent so we can create it) and ``tomcat/logs/`` to exist —
    without those, we have nothing to copy into and nothing to tail.
    """
    if not bundles_path.is_dir():
        raise FileNotFoundError(
            f"liferay_bundles_path does not exist or is not a directory: "
            f"{bundles_path}"
        )

    osgi_dir = bundles_path / "osgi"
    if not osgi_dir.is_dir():
        raise FileNotFoundError(
            f"Expected '{osgi_dir}' to exist — is this really a Liferay "
            "bundles folder?  Run 'blade server init' first."
        )

    tomcat_logs = bundles_path / "tomcat" / "logs"
    if not tomcat_logs.is_dir():
        raise FileNotFoundError(
            f"Expected '{tomcat_logs}' to exist — start Liferay at least "
            "once so catalina.out is created before auto-deploying."
        )


# ---------------------------------------------------------------------------
# Copy + tail
# ---------------------------------------------------------------------------

def _atomic_copy(zip_path: Path, target: Path) -> None:
    """Copy *zip_path* to *target* via a sibling ``.tmp`` file + ``os.replace``.

    OSGi watches ``client-extensions/`` for new files — copying directly would
    let it pick up a partially-written archive and fail.  Copying to a sibling
    ``.tmp`` first and then renaming is atomic on the same filesystem.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    if tmp.exists():
        tmp.unlink()
    shutil.copyfile(str(zip_path), str(tmp))
    os.replace(str(tmp), str(target))


def _tail_lines(
    log_path: Path,
    start_offset: int,
    deadline: float,
    poll_interval_s: float = 0.5,
) -> Iterator[str]:
    """Yield new lines appended to *log_path* after *start_offset* until
    *deadline* is reached.

    Restarts from offset 0 if the file is rotated (size shrinks).  The
    iterator does not raise on timeout — the caller is expected to compare
    ``time.monotonic()`` against *deadline*.

    Parameters
    ----------
    log_path:
        Path to the log file (typically ``catalina.out``).
    start_offset:
        Byte position from which to start reading.  Use the current file
        size at copy time so we only see lines logged *after* the deploy.
    deadline:
        ``time.monotonic()`` value after which iteration stops.
    poll_interval_s:
        Sleep between empty reads.
    """
    offset = start_offset
    buffer = ""
    while time.monotonic() < deadline:
        try:
            size = log_path.stat().st_size
        except FileNotFoundError:
            time.sleep(poll_interval_s)
            continue

        if size < offset:
            # Log rotated — start over.
            offset = 0
            buffer = ""

        if size == offset:
            time.sleep(poll_interval_s)
            continue

        with log_path.open("rb") as fh:
            fh.seek(offset)
            new_bytes = fh.read(size - offset)
        offset = size

        chunk = buffer + new_bytes.decode("utf-8", errors="replace")
        # Hold back a partial line if the chunk doesn't end on a newline so
        # we never yield half a "STARTED ..." marker.
        if not chunk.endswith("\n"):
            buffer_split = chunk.rsplit("\n", 1)
            if len(buffer_split) == 2:
                lines, buffer = buffer_split
            else:
                buffer = buffer_split[0]
                continue
        else:
            lines = chunk.rstrip("\n")
            buffer = ""

        for line in lines.split("\n"):
            yield line


def _wait_for_started(
    log_path: Path,
    erc: str,
    start_offset: int,
    timeout_s: int,
) -> str:
    """Tail *log_path* and return the line that confirms ERC startup.

    Liferay 2026.Q1.1 emits markers similar to::

        2026-04-24 12:34:56.789 INFO  [Refresh Thread]
            [BundleStartStopLogger:39] STARTED drupal-schema-acme_1.0.0 [123]

    For failures::

        ... ERROR [...] [BundleStartStopLogger] FAILED drupal-schema-acme ...

    We match either marker token surrounded by word boundaries so a longer
    ERC ending in our own does not produce a false positive.
    """
    deadline = time.monotonic() + timeout_s
    # In Liferay log lines the version follows the ERC with an underscore
    # ("STARTED drupal-schema-acme_1.0.0"), and `_` counts as a word char so
    # `\b` after the ERC would NOT match.  Accept whitespace, underscore, end
    # of string, or punctuation as a terminator instead.
    erc_pat = re.escape(erc)
    started_re = re.compile(rf"\bSTARTED\s+{erc_pat}(?:[\s_\[]|$)")
    failed_re = re.compile(
        rf"\b(FAILED|ERROR)\b.*\b{erc_pat}(?:[\s_\[]|$)",
        re.IGNORECASE,
    )

    for line in _tail_lines(log_path, start_offset, deadline):
        if started_re.search(line):
            return line
        if failed_re.search(line):
            raise DeployFailed(erc, line.strip())

    raise DeployTimeout(
        f"Did not see 'STARTED {erc}' in {log_path} within {timeout_s}s"
    )


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def deploy_site_initializer(
    zip_path: Path,
    erc: str,
    bundles_path: Path,
    timeout_s: int = 180,
) -> DeployResult:
    """Copy the Site Initializer ZIP into Liferay and wait for it to start.

    Parameters
    ----------
    zip_path:
        Path to the packaged Site Initializer Client Extension.  The file
        must end in ``.zip`` and exist on disk.
    erc:
        externalReferenceCode of the CE.  Used to find the ``STARTED {erc}``
        marker in ``catalina.out``.  Typically the CE folder name (e.g.
        ``drupal-schema-acme``).
    bundles_path:
        Liferay bundles folder (the directory that contains ``osgi/`` and
        ``tomcat/``).
    timeout_s:
        How many seconds to wait for the startup marker.  Defaults to 180.

    Returns
    -------
    DeployResult
        Dataclass with the digest, target ZIP path, the matched log line,
        and the elapsed seconds between copy and the ``STARTED`` marker.

    Raises
    ------
    FileNotFoundError
        If *zip_path* or the expected sub-folders of *bundles_path* are
        missing.
    DeployTimeout
        The ``STARTED {erc}`` marker did not appear within *timeout_s*.
    DeployFailed
        Liferay logged a ``FAILED`` / ``ERROR`` line for *erc* before any
        ``STARTED`` marker.
    """
    zip_path = Path(zip_path)
    bundles_path = Path(bundles_path)

    if not zip_path.is_file():
        raise FileNotFoundError(f"Site Initializer ZIP not found: {zip_path}")
    if zip_path.suffix.lower() != ".zip":
        raise ValueError(f"Expected .zip, got: {zip_path}")

    _validate_bundles_path(bundles_path)

    digest = compute_si_digest(zip_path)
    target = _client_extensions_dir(bundles_path) / zip_path.name
    # Prefer the daily Liferay log over catalina.out — see
    # :func:`_resolve_log_path` for the reasoning. Resolved at call time
    # so a log roll over midnight does not strand the tailer on the
    # previous day's file.
    log_path = _resolve_log_path(bundles_path)

    # Snapshot log size BEFORE copying so we never miss a fast STARTED line.
    try:
        start_offset = log_path.stat().st_size
    except FileNotFoundError:
        # Log not created yet — start from 0; the tailer handles the case
        # where the file later appears.
        start_offset = 0

    logger.info("Deploying SI %s → %s (digest=%s)", zip_path.name, target, digest[:12])
    _atomic_copy(zip_path, target)

    started_at = time.monotonic()
    started_line = _wait_for_started(log_path, erc, start_offset, timeout_s)
    elapsed = time.monotonic() - started_at

    logger.info("SI %s started after %.1fs", erc, elapsed)
    return DeployResult(
        erc=erc,
        digest=digest,
        target_zip=target,
        started_line=started_line,
        elapsed_s=elapsed,
    )
