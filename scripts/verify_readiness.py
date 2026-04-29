"""
scripts/verify_readiness.py
---------------------------
Site Initializer pre-flight validator (IN-05).

Walks a generated Site Initializer folder, collects every ERC the SI is
expected to provision (object_definition, ddm_structure, picklist), and
checks via the live LiferayTargetConnector that each one resolves to a
numeric ID.  Used as a guardrail before Phase 1 (data import) so the
operator catches a missing-or-stuck SI deploy *before* the pipeline
starts shovelling content.

Exit codes
----------
* ``0`` — every ERC resolved.
* ``1`` — at least one ERC missing OR the SI folder is empty / malformed.
* ``2`` — connector could not connect to Liferay (network / auth error).

Usage
-----
::

    python scripts/verify_readiness.py \\
        --config config.yaml \\
        --site-initializer client-extensions/drupal-schema/site-initializer

Programmatic use
----------------
The :func:`verify_readiness` function returns a structured report
(:class:`ReadinessReport`) so the migrator pipeline can call it as a
pre-flight step without spawning a subprocess.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

# Make sibling packages importable when run as a script.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from connectors.liferay import LiferayTargetConnector  # noqa: E402
from migrator.config import MigrationConfig, load_config  # noqa: E402

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data shapes
# ---------------------------------------------------------------------------


#: SI subfolders → logical entity_type used by the connector.
#: Folders not listed here are ignored (e.g. ``layouts/``, ``documents/``).
#:
#: Path mapping is aligned with what the generator actually emits for
#: Liferay DXP 2026.Q1.1 LTS:
#:   - object-definitions/        → Object Definitions (flat JSON)
#:   - list-type-definitions/     → Picklists           (flat JSON)
#:   - ddm-structures/            → DDM Structures      (legacy XML)
#: The "journal/structures/" and "content-structures/" paths are kept as
#: fallbacks so SI folders generated before the G1 fix still resolve
#: cleanly during validation.
_SI_FOLDER_TO_TYPE: dict[str, str] = {
    "object-definitions": "object_definition",
    "ddm-structures": "ddm_structure",
    "journal/structures": "ddm_structure",  # pre-G1 (incorrect) layout
    "content-structures": "ddm_structure",  # legacy pre-LTS layout
    "list-type-definitions": "picklist",
}

#: Pretty label for each entity_type, used in the report.
_TYPE_LABEL: dict[str, str] = {
    "object_definition": "Object Definition",
    "ddm_structure": "DDM Structure    ",
    "picklist": "Picklist         ",
}


@dataclass
class ReadinessCheck:
    """Result of a single ERC resolution attempt."""

    entity_type: str
    erc: str
    source_file: str
    resolved_id: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.resolved_id is not None


@dataclass
class ReadinessReport:
    """Aggregate of all readiness checks for a single SI folder."""

    si_folder: str
    checks: list[ReadinessCheck] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(c.ok for c in self.checks)

    @property
    def total(self) -> int:
        return len(self.checks)

    @property
    def passed(self) -> int:
        return sum(1 for c in self.checks if c.ok)

    @property
    def failed(self) -> int:
        return sum(1 for c in self.checks if not c.ok)


# ---------------------------------------------------------------------------
# ERC discovery — walks the SI folder
# ---------------------------------------------------------------------------


def discover_ercs(si_folder: Path) -> list[tuple[str, str, Path]]:
    """Return a list of ``(entity_type, erc, source_file)`` tuples.

    Walks the immediate subdirectories of *si_folder*; any folder name
    listed in :data:`_SI_FOLDER_TO_TYPE` is processed.

    For ``object-definitions/`` and ``list-type-definitions/`` each
    ``.json`` file must have a top-level ``externalReferenceCode``.

    For ``ddm-structures/`` (the post-G1 layout) the file is XML in the
    legacy DDM format — there is no ERC field, so the canonical
    ``drupal-ddm-{machine_name}`` ERC is reconstructed from the file
    name (Liferay uses the file stem as the structure key).

    Files that fail to parse are logged at ``WARNING`` and skipped — the
    caller can decide whether that's fatal (it usually is, but we leave
    that policy to the caller).
    """
    discovered: list[tuple[str, str, Path]] = []

    for subfolder, entity_type in _SI_FOLDER_TO_TYPE.items():
        type_dir = si_folder / subfolder
        if not type_dir.is_dir():
            logger.debug("SI subfolder %r not present — skipping", subfolder)
            continue

        # ddm-structures/ holds legacy DDM XML files; the rest are JSON.
        if entity_type == "ddm_structure" and subfolder == "ddm-structures":
            for xml_path in sorted(type_dir.glob("*.xml")):
                erc = _erc_from_ddm_xml(xml_path)
                if not erc:
                    logger.warning(
                        "%s could not be parsed as DDM XML — skipping",
                        xml_path,
                    )
                    continue
                discovered.append((entity_type, erc, xml_path))
            continue

        for json_path in sorted(type_dir.glob("*.json")):
            try:
                data = json.loads(json_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning(
                    "Could not parse %s: %s — skipping", json_path, exc,
                )
                continue

            erc = data.get("externalReferenceCode") if isinstance(data, dict) else None
            if not erc:
                logger.warning(
                    "%s has no top-level 'externalReferenceCode' — skipping",
                    json_path,
                )
                continue

            discovered.append((entity_type, str(erc), json_path))

    return discovered


def _erc_from_ddm_xml(xml_path: Path) -> Optional[str]:
    """Reconstruct the canonical ``drupal-ddm-{machine_name}`` ERC.

    The legacy DDM XML format the Site Initializer consumes has no
    ``externalReferenceCode`` field — only ``<name>`` (which becomes the
    structure's display name) and an implicit key derived from the file
    name.  The migrator generator names files after the bundle's
    ``drupal_internal__type``, so the file stem is the most reliable
    handle.

    We also lightly validate that the file parses as XML and contains a
    ``<structure>`` element so a malformed file fails loudly instead of
    silently masquerading as a missing-but-discovered ERC.
    """
    try:
        tree = ET.parse(xml_path)
    except (OSError, ET.ParseError) as exc:
        logger.warning("Could not parse %s as XML: %s", xml_path, exc)
        return None
    root = tree.getroot()
    structure = root.find("structure") if root is not None else None
    if structure is None:
        logger.warning(
            "%s missing <structure> element — not a DDM XML file?",
            xml_path,
        )
        return None
    machine_name = re.sub(r"[^A-Za-z0-9_]+", "_", xml_path.stem).strip("_").lower()
    if not machine_name:
        return None
    return f"drupal-ddm-{machine_name}"


# ---------------------------------------------------------------------------
# Verification — drives the connector
# ---------------------------------------------------------------------------


def verify_readiness(
    config: MigrationConfig,
    si_folder: Path,
    connector: Optional[LiferayTargetConnector] = None,
) -> ReadinessReport:
    """Run the full readiness check and return a :class:`ReadinessReport`.

    Parameters
    ----------
    config:
        Loaded migration config (Liferay URL + creds + site_id come from here).
    si_folder:
        Path to the generated Site Initializer folder (the one that contains
        ``object-definitions/``, ``ddm-structures/``, ``list-type-definitions/``).
    connector:
        Optional pre-built connector — handy for tests that want to inject a
        stub session.  When omitted, a fresh :class:`LiferayTargetConnector`
        is built and ``connect()`` is called on it.

    Raises
    ------
    ConnectionError
        Propagated from :meth:`LiferayTargetConnector.connect` when the
        Liferay endpoint is unreachable or credentials are wrong.
    """
    report = ReadinessReport(si_folder=str(si_folder))

    discovered = discover_ercs(si_folder)
    if not discovered:
        logger.warning(
            "No SI artifacts discovered under %s — is this the right folder?",
            si_folder,
        )
        return report

    if connector is None:
        connector = LiferayTargetConnector(config)
        connector.connect()

    for entity_type, erc, source_file in discovered:
        resolved = connector.resolve_id_by_erc(entity_type, erc)
        report.checks.append(
            ReadinessCheck(
                entity_type=entity_type,
                erc=erc,
                source_file=str(source_file.relative_to(si_folder.parent))
                if source_file.is_absolute() else str(source_file),
                resolved_id=resolved,
            )
        )

    return report


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def format_report(report: ReadinessReport) -> str:
    """Render a :class:`ReadinessReport` as the user-facing text block.

    Format mirrors §6.3 of ``docs/site-initializer-architecture.md``:

    ::

        Site Initializer readiness report
        ---------------------------------
        [OK]   DDM Structure         drupal-ddm-article          → id=42301
        [FAIL] Picklist              drupal-picklist-event-region → 404
    """
    lines: list[str] = [
        "Site Initializer readiness report",
        "---------------------------------",
        f"folder: {report.si_folder}",
        "",
    ]

    if not report.checks:
        lines.append(
            "  (no SI artifacts discovered — check the --site-initializer path)"
        )
        return "\n".join(lines)

    # Sort by type then ERC for stable output.
    type_order = {"ddm_structure": 0, "object_definition": 1, "picklist": 2}
    sorted_checks = sorted(
        report.checks, key=lambda c: (type_order.get(c.entity_type, 99), c.erc)
    )
    erc_width = max(len(c.erc) for c in sorted_checks)

    for c in sorted_checks:
        label = _TYPE_LABEL.get(c.entity_type, c.entity_type)
        if c.ok:
            lines.append(
                f"[OK]   {label}  {c.erc:<{erc_width}}  → id={c.resolved_id}"
            )
        else:
            lines.append(
                f"[FAIL] {label}  {c.erc:<{erc_width}}  → not found"
            )

    lines.append("")
    if report.ok:
        lines.append(
            f"All {report.total} schema artifacts resolved. "
            "Phase 1 (data import) is safe to run."
        )
    else:
        lines.append(
            f"{report.failed} of {report.total} schema artifacts missing. "
            "The Site Initializer may not have finished registering — "
            "retry in a few seconds, or check catalina.out for SI deploy errors."
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="verify_readiness.py",
        description=(
            "Pre-flight check: confirm every ERC the Site Initializer is "
            "supposed to provision actually resolves in Liferay before the "
            "data import starts."
        ),
    )
    parser.add_argument(
        "--config",
        required=True,
        help="Path to migration YAML config (same one used by the migrator).",
    )
    parser.add_argument(
        "--site-initializer",
        required=True,
        help=(
            "Path to the generated Site Initializer folder "
            "(must contain object-definitions/, ddm-structures/, "
            "list-type-definitions/)."
        ),
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress the human-readable report; rely on exit code only.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable DEBUG logging from the connector.",
    )
    return parser


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = _build_arg_parser().parse_args(list(argv) if argv is not None else None)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    config_path = Path(args.config)
    si_path = Path(args.site_initializer)

    if not config_path.is_file():
        print(f"ERROR: config file not found: {config_path}", file=sys.stderr)
        return 1
    if not si_path.is_dir():
        print(f"ERROR: site-initializer folder not found: {si_path}", file=sys.stderr)
        return 1

    config = load_config(config_path)

    try:
        report = verify_readiness(config, si_path)
    except ConnectionError as exc:
        print(f"ERROR: cannot reach Liferay: {exc}", file=sys.stderr)
        return 2

    if not args.quiet:
        print(format_report(report))

    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
