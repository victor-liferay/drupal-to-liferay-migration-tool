"""
tests/test_deployer.py
----------------------
Unit tests for ``migrator.deployer`` — the Site Initializer auto-deploy
helper.

The tests build a fake bundles tree on ``tmp_path`` and either pre-populate
``catalina.out`` (synchronous case) or spawn a small thread that appends the
expected log markers a few hundred milliseconds after ``deploy_site_initializer``
starts tailing.

Coverage
~~~~~~~~
* :func:`compute_si_digest` returns a 64-char hex string and is stable.
* ``_validate_bundles_path`` rejects missing bundles / osgi / tomcat dirs.
* ``deploy_site_initializer`` copies the ZIP atomically and detects
  ``STARTED <erc>`` even when the marker arrives after the copy.
* Failure path — ``FAILED <erc>`` raises :class:`DeployFailed`.
* Timeout path — no marker → :class:`DeployTimeout`.
* Log rotation between copy and the STARTED line is handled gracefully.
"""

from __future__ import annotations

import threading
import time
import zipfile
from pathlib import Path

import pytest

from migrator.deployer import (
    DeployFailed,
    DeployTimeout,
    compute_si_digest,
    deploy_site_initializer,
    _validate_bundles_path,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def bundles_tree(tmp_path: Path) -> Path:
    """Return a minimal Liferay bundles folder layout under ``tmp_path``.

    Contains the two directories ``deploy_site_initializer`` requires
    (``osgi/client-extensions`` and ``tomcat/logs``) plus an empty
    ``catalina.out`` file.
    """
    bundles = tmp_path / "bundles"
    (bundles / "osgi" / "client-extensions").mkdir(parents=True)
    (bundles / "tomcat" / "logs").mkdir(parents=True)
    (bundles / "tomcat" / "logs" / "catalina.out").write_bytes(b"")
    return bundles


@pytest.fixture
def fake_si_zip(tmp_path: Path) -> Path:
    """Return a tiny but real ZIP file representing a packaged SI."""
    zip_path = tmp_path / "drupal-schema-acme.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("client-extension.yaml", "assemble:\n  - from: site-initializer\n")
        zf.writestr("site-initializer/site.json", "{}")
    return zip_path


# ---------------------------------------------------------------------------
# Helpers — log writers
# ---------------------------------------------------------------------------

def _spawn_log_writer(
    log_path: Path,
    line: str,
    delay_s: float = 0.4,
) -> threading.Thread:
    """Append *line* to *log_path* after *delay_s* seconds in a daemon thread.

    Returns the started thread so the test can ``.join()`` it on teardown.
    """
    def _run() -> None:
        time.sleep(delay_s)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return t


# ---------------------------------------------------------------------------
# compute_si_digest
# ---------------------------------------------------------------------------

class TestComputeDigest:
    def test_returns_sha256_hex(self, fake_si_zip: Path):
        digest = compute_si_digest(fake_si_zip)
        assert len(digest) == 64
        assert all(c in "0123456789abcdef" for c in digest)

    def test_stable_across_calls(self, fake_si_zip: Path):
        assert compute_si_digest(fake_si_zip) == compute_si_digest(fake_si_zip)

    def test_changes_when_contents_change(self, tmp_path: Path):
        a = tmp_path / "a.zip"
        b = tmp_path / "b.zip"
        with zipfile.ZipFile(a, "w") as zf:
            zf.writestr("x.txt", "hello")
        with zipfile.ZipFile(b, "w") as zf:
            zf.writestr("x.txt", "goodbye")
        assert compute_si_digest(a) != compute_si_digest(b)

    def test_missing_file_raises(self, tmp_path: Path):
        with pytest.raises(FileNotFoundError):
            compute_si_digest(tmp_path / "nope.zip")


# ---------------------------------------------------------------------------
# _validate_bundles_path
# ---------------------------------------------------------------------------

class TestValidateBundles:
    def test_passes_for_well_formed_tree(self, bundles_tree: Path):
        _validate_bundles_path(bundles_tree)  # no raise

    def test_missing_bundles_root(self, tmp_path: Path):
        with pytest.raises(FileNotFoundError, match="does not exist"):
            _validate_bundles_path(tmp_path / "nonexistent")

    def test_missing_osgi(self, tmp_path: Path):
        bundles = tmp_path / "bundles"
        (bundles / "tomcat" / "logs").mkdir(parents=True)
        with pytest.raises(FileNotFoundError, match="osgi"):
            _validate_bundles_path(bundles)

    def test_missing_tomcat_logs(self, tmp_path: Path):
        bundles = tmp_path / "bundles"
        (bundles / "osgi").mkdir(parents=True)
        with pytest.raises(FileNotFoundError, match="tomcat"):
            _validate_bundles_path(bundles)


# ---------------------------------------------------------------------------
# deploy_site_initializer — happy path
# ---------------------------------------------------------------------------

class TestDeployHappyPath:
    def test_copies_zip_and_detects_started(
        self, bundles_tree: Path, fake_si_zip: Path
    ):
        log_path = bundles_tree / "tomcat" / "logs" / "catalina.out"
        marker = (
            "2026-04-24 12:00:00 INFO [Refresh Thread] "
            "[BundleStartStopLogger] STARTED drupal-schema-acme_1.0.0 [42]"
        )
        t = _spawn_log_writer(log_path, marker, delay_s=0.3)

        try:
            result = deploy_site_initializer(
                zip_path=fake_si_zip,
                erc="drupal-schema-acme",
                bundles_path=bundles_tree,
                timeout_s=5,
            )
        finally:
            t.join(timeout=2)

        # Copied to client-extensions/
        target = bundles_tree / "osgi" / "client-extensions" / fake_si_zip.name
        assert target.exists()
        # Bytes match the source
        assert target.read_bytes() == fake_si_zip.read_bytes()
        # No leftover .tmp file
        assert not any(p.name.endswith(".tmp") for p in target.parent.iterdir())
        # Result fields
        assert result.erc == "drupal-schema-acme"
        assert result.target_zip == target
        assert result.digest == compute_si_digest(fake_si_zip)
        assert "STARTED drupal-schema-acme" in result.started_line
        assert result.elapsed_s >= 0.0

    def test_pre_existing_log_lines_are_ignored(
        self, bundles_tree: Path, fake_si_zip: Path
    ):
        """Old STARTED markers from a prior CE must not satisfy this deploy."""
        log_path = bundles_tree / "tomcat" / "logs" / "catalina.out"
        log_path.write_text(
            "STARTED drupal-schema-acme_0.9.0 [5]\n"  # pre-existing — ignore
            "INFO unrelated chatter\n",
            encoding="utf-8",
        )

        marker = "STARTED drupal-schema-acme_1.0.0 [99]"
        t = _spawn_log_writer(log_path, marker, delay_s=0.3)
        try:
            result = deploy_site_initializer(
                zip_path=fake_si_zip,
                erc="drupal-schema-acme",
                bundles_path=bundles_tree,
                timeout_s=5,
            )
        finally:
            t.join(timeout=2)
        assert "1.0.0" in result.started_line


# ---------------------------------------------------------------------------
# deploy_site_initializer — failure paths
# ---------------------------------------------------------------------------

class TestDeployFailurePaths:
    def test_failed_marker_raises(
        self, bundles_tree: Path, fake_si_zip: Path
    ):
        log_path = bundles_tree / "tomcat" / "logs" / "catalina.out"
        marker = (
            "ERROR [main] [BundleStartStopLogger] "
            "FAILED drupal-schema-acme_1.0.0 — bundle could not resolve"
        )
        t = _spawn_log_writer(log_path, marker, delay_s=0.3)
        try:
            with pytest.raises(DeployFailed) as excinfo:
                deploy_site_initializer(
                    zip_path=fake_si_zip,
                    erc="drupal-schema-acme",
                    bundles_path=bundles_tree,
                    timeout_s=5,
                )
        finally:
            t.join(timeout=2)
        assert excinfo.value.erc == "drupal-schema-acme"
        assert "FAILED" in excinfo.value.log_excerpt

    def test_timeout_when_no_marker(
        self, bundles_tree: Path, fake_si_zip: Path
    ):
        with pytest.raises(DeployTimeout):
            deploy_site_initializer(
                zip_path=fake_si_zip,
                erc="drupal-schema-acme",
                bundles_path=bundles_tree,
                timeout_s=1,  # short — no writer thread
            )

    def test_missing_zip_raises_filenotfound(
        self, bundles_tree: Path, tmp_path: Path
    ):
        with pytest.raises(FileNotFoundError):
            deploy_site_initializer(
                zip_path=tmp_path / "nope.zip",
                erc="drupal-schema-acme",
                bundles_path=bundles_tree,
                timeout_s=1,
            )

    def test_non_zip_extension_raises_value_error(
        self, bundles_tree: Path, tmp_path: Path
    ):
        bogus = tmp_path / "schema.tar"
        bogus.write_bytes(b"x")
        with pytest.raises(ValueError, match="Expected .zip"):
            deploy_site_initializer(
                zip_path=bogus,
                erc="drupal-schema-acme",
                bundles_path=bundles_tree,
                timeout_s=1,
            )


# ---------------------------------------------------------------------------
# Edge — log rotation & exact ERC match
# ---------------------------------------------------------------------------

class TestDeployEdgeCases:
    def test_log_rotation_does_not_break_tail(
        self, bundles_tree: Path, fake_si_zip: Path
    ):
        """Truncating catalina.out between copy and STARTED still works."""
        log_path = bundles_tree / "tomcat" / "logs" / "catalina.out"
        # Pre-existing content so the start_offset is non-zero.
        log_path.write_text("noise\n" * 100, encoding="utf-8")

        marker = "STARTED drupal-schema-acme_1.0.0 [7]"

        def _rotate_and_write() -> None:
            time.sleep(0.2)
            # Simulate logrotate/rolling appender — file shrinks.
            log_path.write_text(marker + "\n", encoding="utf-8")

        t = threading.Thread(target=_rotate_and_write, daemon=True)
        t.start()
        try:
            result = deploy_site_initializer(
                zip_path=fake_si_zip,
                erc="drupal-schema-acme",
                bundles_path=bundles_tree,
                timeout_s=5,
            )
        finally:
            t.join(timeout=2)
        assert "STARTED" in result.started_line

    def test_started_match_is_word_bounded(
        self, bundles_tree: Path, fake_si_zip: Path
    ):
        """A different ERC ending in our own must NOT trigger a false positive."""
        log_path = bundles_tree / "tomcat" / "logs" / "catalina.out"
        confusing = "STARTED other-drupal-schema-acme_1.0.0 [1]"
        # We do NOT write the real marker — only the confusing line — so the
        # only correct outcome is a timeout.
        _spawn_log_writer(log_path, confusing, delay_s=0.2)

        with pytest.raises(DeployTimeout):
            deploy_site_initializer(
                zip_path=fake_si_zip,
                erc="drupal-schema-acme",
                bundles_path=bundles_tree,
                timeout_s=1,
            )
