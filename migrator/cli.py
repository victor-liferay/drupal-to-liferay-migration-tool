"""
migrator/cli.py
---------------
Command-line interface entry point for the Drupal → Liferay migration tool.

Commands
--------
run
    Execute the full migration (or a subset of entity types) using the
    connectors and mapper wired in ``_build_pipeline()``.  All business
    logic, HTTP calls, and mapping decisions stay in the injected components
    — this module only parses arguments, builds the pipeline, and calls it.

status
    Print the current migration state from the SQLite database as a
    human-readable table.  No network calls are made.

report
    Re-generate the HTML report from the state database without re-running
    the migration.  Useful after manual corrections or partial re-runs.

Usage
-----
Run directly::

    python -m migrator.cli run --config config.yaml
    python -m migrator.cli run --config config.yaml --only users,taxonomy_term
    python -m migrator.cli run --config config.yaml --dry-run
    python -m migrator.cli status --config config.yaml
    python -m migrator.cli report --config config.yaml --output report.html

Or after installing the package::

    drupal-migrate run --config config.yaml
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Any, Optional

from .config import MigrationConfig, load_config
from .report import generate_csv_report, generate_report
from .state import MigrationState

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Logging setup (CLI-level)
# ---------------------------------------------------------------------------

def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        format="%(asctime)s  %(levelname)-8s  %(name)s — %(message)s",
        datefmt="%H:%M:%S",
        level=level,
        stream=sys.stderr,
    )


# ---------------------------------------------------------------------------
# Pipeline factory
# ---------------------------------------------------------------------------

def _build_pipeline(config: MigrationConfig, state: MigrationState):
    """Instantiate and return a wired :class:`~migrator.pipeline.MigrationPipeline`.

    This is the single place where concrete connector and mapper classes are
    imported and injected.  To swap out the Drupal source for a different CMS,
    or to change the field mapper strategy, edit only this function.

    Parameters
    ----------
    config:
        Loaded :class:`~migrator.config.MigrationConfig`.
    state:
        Open :class:`~migrator.state.MigrationState` instance.

    Returns
    -------
    MigrationPipeline
        A fully wired pipeline ready to call ``.run()``.

    Notes
    -----
    Concrete connector and mapper modules are imported lazily inside this
    function to keep import overhead low for ``status`` and ``report``
    commands that do not need them.
    """
    # Lazy imports — concrete implementations live in sibling packages and are
    # not part of this scaffold.  Replace these imports with real classes once
    # the connectors/mappers are implemented.
    try:
        from connectors.drupal import DrupalSourceConnector  # type: ignore[import]
        from connectors.liferay import LiferayTargetConnector  # type: ignore[import]
        from mappers.default import DefaultFieldMapper  # type: ignore[import]
    except ImportError as exc:
        print(
            f"\nERROR: Could not import connector/mapper classes: {exc}\n"
            "Make sure the 'connectors' and 'mappers' packages are installed "
            "or present on the Python path.\n",
            file=sys.stderr,
        )
        sys.exit(1)

    from .pipeline import MigrationPipeline

    # Build the target first so we can hand it to the mapper. The mapper
    # uses the target as a fallback to resolve ``contentStructureId`` for
    # DDM Structures provisioned by a Site Initializer (which the
    # pipeline never wrote to the state DB). Without this, every node
    # would need its DDM ID hand-pinned in ``content_structure_ids:``.
    target = LiferayTargetConnector(config)
    return MigrationPipeline(
        config=config,
        source=DrupalSourceConnector(config),
        mapper=DefaultFieldMapper(config, state, target=target),
        target=target,
        state_db=state,
    )


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

def _auto_deploy_si(
    config: MigrationConfig,
    state: MigrationState,
) -> Optional[dict[str, Any]]:
    """Regenerate, package and (if needed) deploy the Site Initializer.

    Pre-flight step for ``migrator run``: when ``config.liferay_bundles_path``
    is set and ``config.skip_si_deploy`` is False, this helper

    1. Regenerates the SI tree under ``<output_dir>/site-initializer``.
    2. Packages it as ``drupal-schema-<slug>.zip``.
    3. Computes the SHA-256 digest of the ZIP.
    4. If the digest is already recorded in
       :class:`~migrator.state.MigrationState` no copy is performed —
       the previously deployed CE is still in Liferay and serves the same
       schema.
    5. Otherwise calls :func:`~migrator.deployer.deploy_site_initializer`
       which copies the ZIP to ``<bundles>/osgi/client-extensions/`` and
       waits for ``STARTED <erc>`` in ``catalina.out``.
    6. On success records the digest so subsequent ``migrator run``
       invocations skip the deploy until the schema actually changes.

    Returns
    -------
    dict | None
        ``None`` if auto-deploy was skipped (no bundles path, dry-run,
        or ``skip_si_deploy``), otherwise a dict with keys ``erc``,
        ``digest``, ``deployed`` (True if a copy happened, False if the
        digest matched a previous deploy).
    """
    if config.dry_run:
        logger.info("dry-run: skipping Site Initializer auto-deploy")
        return None
    if config.skip_si_deploy:
        logger.info("--skip-si-deploy set: leaving SI deploy to the operator")
        return None
    if not config.liferay_bundles_path:
        logger.warning(
            "liferay_bundles_path not configured — skipping Site Initializer "
            "auto-deploy. Deploy 'blade gw deploy' manually before re-running."
        )
        return None

    # Lazy imports — generators and deployer are not needed by other commands.
    from .deployer import (
        DeployFailed,
        DeployTimeout,
        compute_si_digest,
        deploy_site_initializer,
    )
    from .generators import SiteInitializerGenerator

    try:
        from connectors.drupal import DrupalSourceConnector  # type: ignore[import]
        from mappers.default import DefaultFieldMapper  # type: ignore[import]
    except ImportError as exc:
        print(
            f"\nERROR: Could not import connector/mapper for SI generation: "
            f"{exc}\n",
            file=sys.stderr,
        )
        raise

    si_output_dir = Path(config.output_dir) / "site-initializer"
    si_output_dir.mkdir(parents=True, exist_ok=True)

    gen = SiteInitializerGenerator(
        config=config,
        source=DrupalSourceConnector(config),
        mapper=DefaultFieldMapper(config, state),
    )
    summary = gen.generate(output_dir=si_output_dir)
    ce_path = Path(summary["ce_path"])
    erc = ce_path.name  # CE folder name == externalReferenceCode
    zip_path = gen.package_zip(ce_path)
    digest = compute_si_digest(zip_path)

    if state.was_si_deployed(digest):
        logger.info(
            "Site Initializer %s already deployed (digest=%s) — skipping copy",
            erc,
            digest[:12],
        )
        print(
            f"Site Initializer:    up to date ({erc}, digest={digest[:12]}…)"
        )
        return {"erc": erc, "digest": digest, "deployed": False}

    bundles_path = Path(config.liferay_bundles_path)
    print(
        f"Site Initializer:    deploying {zip_path.name} → "
        f"{bundles_path}/osgi/client-extensions/"
    )
    try:
        result = deploy_site_initializer(
            zip_path=zip_path,
            erc=erc,
            bundles_path=bundles_path,
            timeout_s=config.liferay_si_deploy_timeout,
        )
    except DeployTimeout as exc:
        print(f"\nERROR: Site Initializer deploy timed out: {exc}\n", file=sys.stderr)
        raise
    except DeployFailed as exc:
        print(
            f"\nERROR: Liferay reported a failure for {exc.erc}: "
            f"{exc.log_excerpt}\n",
            file=sys.stderr,
        )
        raise

    state.record_si_deploy(digest, erc, str(result.target_zip))
    print(
        f"Site Initializer:    started in {result.elapsed_s:.1f}s "
        f"({erc}, digest={digest[:12]}…)"
    )
    return {"erc": erc, "digest": digest, "deployed": True}


def _cmd_run(args: argparse.Namespace) -> int:
    """Handle the ``run`` sub-command."""
    config = load_config(args.config)

    # CLI flags override config file values
    if args.dry_run:
        config.dry_run = True
    if args.resume:
        config.resume = True
    if args.no_progress:
        config.no_progress = True
    if getattr(args, "skip_si_deploy", False):
        config.skip_si_deploy = True

    config.ensure_output_dir()

    entity_types = None
    if args.only:
        entity_types = [et.strip() for et in args.only.split(",") if et.strip()]

    with MigrationState(config.state_db_path) as state:
        # Auto-deploy the SI before Phase 1 so the data import has the schema
        # it expects.  Errors here are fatal — the migration cannot proceed
        # against a Liferay without the matching Object Definitions / DDM
        # Structures / Picklists.
        _auto_deploy_si(config, state)

        pipeline = _build_pipeline(config, state)
        jobs = pipeline.run(entity_types=entity_types)

    # Generate reports
    report_path = args.output or config.report_path
    written_html = generate_report(
        jobs,
        report_path,
        dry_run=config.dry_run,
        config_path=str(args.config),
    )
    written_csv, written_failures = generate_csv_report(
        jobs,
        config.csv_report_path,
        config.failures_csv_path,
    )
    print(f"\nHTML report:     {written_html}")
    print(f"Summary CSV:     {written_csv}")
    print(f"Failures CSV:    {written_failures}")

    # Summary to stdout
    total_fail = sum(j.fail_count for j in jobs)
    total_ok = sum(j.success_count for j in jobs)
    total_skipped = sum(j.skipped_count for j in jobs)
    total_warn = sum(j.warn_count for j in jobs)
    print(
        f"Done — {total_ok} created, {total_fail} failed, "
        f"{total_warn} warned, {total_skipped} skipped."
    )

    return 1 if total_fail > 0 else 0


def _cmd_status(args: argparse.Namespace) -> int:
    """Handle the ``status`` sub-command."""
    config = load_config(args.config)

    if not Path(config.state_db_path).exists():
        print(f"No state database found at: {config.state_db_path}")
        print("Run 'migrator run' first.")
        return 1

    with MigrationState(config.state_db_path) as state:
        rows = state.summary()

    if not rows:
        print("State database exists but contains no migration records.")
        return 0

    # Pretty-print as a table
    col_widths = {
        "entity_type": max(len("Entity Type"), max(len(r["entity_type"]) for r in rows)),
        "success_count": 8,
        "failure_count": 7,
        "warning_count": 8,
        "checkpoint": 26,
    }

    header = (
        f"{'Entity Type':<{col_widths['entity_type']}}  "
        f"{'Success':>{col_widths['success_count']}}  "
        f"{'Failed':>{col_widths['failure_count']}}  "
        f"{'Warnings':>{col_widths['warning_count']}}  "
        f"{'Last Checkpoint':<{col_widths['checkpoint']}}"
    )
    separator = "-" * len(header)
    print(f"\n{header}")
    print(separator)
    for row in rows:
        checkpoint = row["checkpoint"] or "(none)"
        print(
            f"{row['entity_type']:<{col_widths['entity_type']}}  "
            f"{row['success_count']:>{col_widths['success_count']}}  "
            f"{row['failure_count']:>{col_widths['failure_count']}}  "
            f"{row.get('warning_count', 0):>{col_widths['warning_count']}}  "
            f"{checkpoint:<{col_widths['checkpoint']}}"
        )
    print()
    return 0


def _cmd_generate_site_initializer(args: argparse.Namespace) -> int:
    """Handle the ``generate-site-initializer`` sub-command.

    Emits a Liferay Client Extension of type ``siteInitializer`` under
    *args.output* (default ``client-extensions/``). After emission the
    caller typically runs ``blade gw deploy -p <output>/drupal-schema-<slug>``
    to deploy it to a running Liferay.

    See ``docs/site-initializer-architecture.md`` for the design contract.
    """
    from .generators import (
        SiteInitializerGenerator,
        SiteInitializerGeneratorConfig,
    )

    config = load_config(args.config)

    # Reuse the same lazy-import pattern as _build_pipeline so the generator
    # command does not pay the import cost when the user only wants status.
    try:
        from connectors.drupal import DrupalSourceConnector  # type: ignore[import]
        from mappers.default import DefaultFieldMapper  # type: ignore[import]
    except ImportError as exc:
        print(
            f"\nERROR: Could not import connector/mapper classes: {exc}\n",
            file=sys.stderr,
        )
        return 1

    options = SiteInitializerGeneratorConfig(
        site_slug=args.site_slug,
        site_name=args.site_name,
        home_page_url=args.home_page_url,
    )
    # The SI generator never writes to the state DB, but DefaultFieldMapper
    # requires an open MigrationState (UUID→ID lookups during entity mapping).
    # Schema emission goes through map_*_definition() paths that don't touch
    # state, so any open handle is fine — we use the configured state DB.
    with MigrationState(config.state_db_path) as state:
        gen = SiteInitializerGenerator(
            config=config,
            source=DrupalSourceConnector(config),
            mapper=DefaultFieldMapper(config, state),
            options=options,
        )
        summary = gen.generate(output_dir=args.output)

    print(f"\nSite Initializer CE:     {summary['ce_path']}")
    print(f"  site slug:             {summary['site_slug']}")
    print(f"  site name:             {summary['site_name']}")
    print(f"  object definitions:    {summary['emitted']['object_definitions']}")
    print(f"  DDM structures:        {summary['emitted']['ddm_structures']}")
    print(f"  picklists:             {summary['emitted']['picklists']}")

    ce_path = Path(summary["ce_path"])
    rel_ce = (
        ce_path.relative_to(Path.cwd())
        if ce_path.is_relative_to(Path.cwd())
        else ce_path
    )

    if getattr(args, "zip", False):
        zip_path = gen.package_zip(ce_path)
        rel_zip = (
            zip_path.relative_to(Path.cwd())
            if zip_path.is_relative_to(Path.cwd())
            else zip_path
        )
        print(f"  ZIP package:           {rel_zip}")
        print(
            f"\nDrop into Liferay:  cp {rel_zip} "
            "<liferay_bundles>/osgi/client-extensions/\n"
        )
    else:
        print(f"\nDeploy with:  blade gw deploy -p {rel_ce}\n")
    return 0


def _cmd_verify_readiness(args: argparse.Namespace) -> int:
    """Handle the ``verify-readiness`` sub-command.

    Pre-flight check (IN-05) — confirms every ERC the Site Initializer is
    supposed to provision actually resolves in the live Liferay instance
    before Phase 1 (data import) starts.  Wraps the standalone
    :mod:`scripts.verify_readiness` module so users can invoke it via
    either ``python scripts/verify_readiness.py`` or ``migrator verify-readiness``.

    Exit codes match the script: ``0`` all-ok, ``1`` missing artifacts,
    ``2`` connection failure.
    """
    # Lazy import so users who never invoke this command don't pay the cost.
    from scripts.verify_readiness import verify_readiness, format_report

    config = load_config(args.config)
    si_path = Path(args.site_initializer)

    if not si_path.is_dir():
        print(
            f"\nERROR: site-initializer folder not found: {si_path}\n",
            file=sys.stderr,
        )
        return 1

    try:
        report = verify_readiness(config, si_path)
    except ConnectionError as exc:
        print(f"\nERROR: cannot reach Liferay: {exc}\n", file=sys.stderr)
        return 2

    if not getattr(args, "quiet", False):
        print(format_report(report))

    return 0 if report.ok else 1


def _cmd_report(args: argparse.Namespace) -> int:
    """Handle the ``report`` sub-command.

    Reconstructs MigrationJob objects from the state database so the report
    can be regenerated without a full re-run.
    """
    from .pipeline import MigrationJob
    import datetime

    config = load_config(args.config)

    if not Path(config.state_db_path).exists():
        print(f"No state database found at: {config.state_db_path}")
        return 1

    with MigrationState(config.state_db_path) as state:
        summary_rows = state.summary()
        jobs: list[MigrationJob] = []
        for row in summary_rows:
            et = row["entity_type"]
            failures = state.get_failures(et)
            warnings_list = state.get_warnings(et)
            job = MigrationJob(
                entity_type=et,
                source_count=row["success_count"] + row["failure_count"],
                success_count=row["success_count"],
                fail_count=row["failure_count"],
                warn_count=row.get("warning_count", 0),
                start_time=datetime.datetime.utcnow(),
                end_time=datetime.datetime.utcnow(),
                errors=[
                    {"source_id": f["source_id"], "error": f["error_msg"]}
                    for f in failures
                ],
                warnings=[
                    {"source_id": w["source_id"], "warning": w["warn_msg"]}
                    for w in warnings_list
                ],
            )
            jobs.append(job)

    report_path = args.output or config.report_path
    written_html = generate_report(
        jobs,
        report_path,
        dry_run=False,
        config_path=str(args.config),
    )
    written_csv, written_failures = generate_csv_report(
        jobs,
        config.csv_report_path,
        config.failures_csv_path,
    )
    print(f"HTML report:     {written_html}")
    print(f"Summary CSV:     {written_csv}")
    print(f"Failures CSV:    {written_failures}")
    return 0


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="migrator",
        description="Drupal → Liferay DXP migration tool",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  migrator run --config config.yaml
  migrator run --config config.yaml --only users,taxonomy_term --dry-run
  migrator run --config config.yaml --resume
  migrator status --config config.yaml
  migrator report --config config.yaml --output my_report.html
""",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable DEBUG-level logging.",
    )

    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    # ------------------------------------------------------------------
    # run
    # ------------------------------------------------------------------
    run_parser = sub.add_parser(
        "run",
        help="Execute the migration (full or partial).",
        description="Run the Drupal → Liferay ETL pipeline.",
    )
    run_parser.add_argument(
        "--config", "-c",
        required=True,
        metavar="PATH",
        help="Path to the YAML configuration file.",
    )
    run_parser.add_argument(
        "--only",
        metavar="TYPES",
        help=(
            "Comma-separated list of entity types to migrate, e.g. "
            "--only users,taxonomy_term.  Omit to migrate all types."
        ),
    )
    run_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Transform and validate without writing to Liferay.",
    )
    run_parser.add_argument(
        "--resume",
        action="store_true",
        help="Skip already-migrated entities and continue from the last checkpoint.",
    )
    run_parser.add_argument(
        "--output", "-o",
        metavar="PATH",
        help="Override the HTML report output path.",
    )
    run_parser.add_argument(
        "--no-progress",
        action="store_true",
        dest="no_progress",
        help="Disable the tqdm progress bar (useful for CI/log files).",
    )
    run_parser.add_argument(
        "--skip-si-deploy",
        action="store_true",
        dest="skip_si_deploy",
        help=(
            "Skip the auto-deploy of the Site Initializer Client Extension "
            "even if 'liferay_bundles_path' is set in the config. Use this "
            "after deploying the SI manually with 'blade gw deploy'."
        ),
    )

    # ------------------------------------------------------------------
    # status
    # ------------------------------------------------------------------
    status_parser = sub.add_parser(
        "status",
        help="Show current migration state from the SQLite database.",
        description="Print a per-entity-type progress summary.",
    )
    status_parser.add_argument(
        "--config", "-c",
        required=True,
        metavar="PATH",
        help="Path to the YAML configuration file (used to locate the state DB).",
    )

    # ------------------------------------------------------------------
    # generate-site-initializer
    # ------------------------------------------------------------------
    si_parser = sub.add_parser(
        "generate-site-initializer",
        help="Emit a Site Initializer Client Extension from the Drupal schema.",
        description=(
            "Generate a Liferay Client Extension of type siteInitializer that "
            "pre-creates DDM Structures, Object Definitions and Picklists from "
            "the source Drupal site. Deploy the resulting CE with "
            "'blade gw deploy' before running the data pipeline."
        ),
    )
    si_parser.add_argument(
        "--config", "-c",
        required=True,
        metavar="PATH",
        help="Path to the YAML configuration file.",
    )
    si_parser.add_argument(
        "--site-slug",
        metavar="SLUG",
        help=(
            "Stable slug used in the CE folder name and Liferay ERCs. "
            "Optional — defaults to the host of config.drupal_url with "
            "non-alphanumerics collapsed to '-'."
        ),
    )
    si_parser.add_argument(
        "--site-name",
        metavar="NAME",
        help=(
            "Human-readable site title. Optional — defaults to the Drupal "
            "site name if the source exposes it, otherwise a title-cased form "
            "of --site-slug."
        ),
    )
    si_parser.add_argument(
        "--home-page-url",
        metavar="URL",
        help=(
            "homePageURL written to the companion OAuth application. Must "
            "include an http/https scheme. Defaults to config.liferay_url."
        ),
    )
    si_parser.add_argument(
        "--output", "-o",
        metavar="DIR",
        default="client-extensions",
        help=(
            "Directory in which the CE folder is created. Default: "
            "'client-extensions' (relative to the current working dir)."
        ),
    )
    si_parser.add_argument(
        "--zip",
        action="store_true",
        help=(
            "Also package the emitted CE folder as 'drupal-schema-<slug>.zip' "
            "(ZIP_DEFLATED, no wrapping directory). Drop the resulting ZIP "
            "directly into '<liferay_bundles>/osgi/client-extensions/' "
            "instead of running 'blade gw deploy'."
        ),
    )

    # ------------------------------------------------------------------
    # verify-readiness
    # ------------------------------------------------------------------
    verify_parser = sub.add_parser(
        "verify-readiness",
        help="Pre-flight: confirm SI-provisioned schema resolves in Liferay.",
        description=(
            "Walks a generated Site Initializer folder, collects every ERC "
            "(object_definition, ddm_structure, picklist), and verifies that "
            "each one resolves to a numeric ID in the live Liferay instance. "
            "Run this AFTER 'blade gw deploy' but BEFORE 'migrator run' to "
            "catch SI deploy issues before the data import starts."
        ),
    )
    verify_parser.add_argument(
        "--config", "-c",
        required=True,
        metavar="PATH",
        help="Path to the YAML configuration file.",
    )
    verify_parser.add_argument(
        "--site-initializer",
        required=True,
        metavar="DIR",
        help=(
            "Path to the generated Site Initializer folder "
            "(must contain object-definitions/, ddm-structures/, "
            "list-type-definitions/)."
        ),
    )
    verify_parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress the human-readable report; rely on exit code only.",
    )

    # ------------------------------------------------------------------
    # report
    # ------------------------------------------------------------------
    report_parser = sub.add_parser(
        "report",
        help="Re-generate the HTML report from the state database.",
        description="Regenerate migration_report.html without re-running the migration.",
    )
    report_parser.add_argument(
        "--config", "-c",
        required=True,
        metavar="PATH",
        help="Path to the YAML configuration file (used to locate the state DB).",
    )
    report_parser.add_argument(
        "--output", "-o",
        metavar="PATH",
        help="Override the report output path.",
    )

    return parser


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    """CLI entry point — called by the ``migrator`` console script."""
    parser = _build_parser()
    args = parser.parse_args()
    _configure_logging(args.verbose)

    handlers = {
        "run": _cmd_run,
        "status": _cmd_status,
        "report": _cmd_report,
        "generate-site-initializer": _cmd_generate_site_initializer,
        "verify-readiness": _cmd_verify_readiness,
    }

    handler = handlers.get(args.command)
    if handler is None:
        parser.print_help()
        sys.exit(1)

    try:
        exit_code = handler(args)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).exception("Unhandled error: %s", exc)
        sys.exit(1)

    sys.exit(exit_code)


if __name__ == "__main__":
    main()
