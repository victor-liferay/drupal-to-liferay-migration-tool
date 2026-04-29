"""
migrator/config.py
------------------
Configuration dataclass and YAML loader for the Drupal → Liferay migration tool.

Dependencies: PyYAML (yaml)
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List

try:
    import yaml
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "PyYAML is required: pip install pyyaml"
    ) from exc


@dataclass
class MigrationConfig:
    """All runtime settings for a single migration run.

    Attributes
    ----------
    drupal_url:
        Base URL of the source Drupal site, e.g. ``https://example.com``.
        Trailing slash is stripped on access.
    drupal_user:
        HTTP Basic Auth username for Drupal JSON:API requests.
    drupal_password:
        HTTP Basic Auth password for Drupal JSON:API requests.
    liferay_url:
        Base URL of the target Liferay DXP instance, e.g.
        ``http://localhost:8080``.
    liferay_user:
        Email address used for Liferay Basic Auth.
    liferay_password:
        Password used for Liferay Basic Auth.
    liferay_site_id:
        Numeric site ID in Liferay.  Discover via
        ``GET /o/headless-admin-user/v1.0/my-user-account/sites``.
    output_dir:
        Directory path for HTML reports, intermediate JSON dumps, and the
        SQLite state database.  Created if it does not exist.
    resume:
        When ``True`` the pipeline skips entity types that already have a
        checkpoint in the state database and continues from the last
        successful position within partially-processed types.
    dry_run:
        When ``True`` the pipeline reads from Drupal and transforms data but
        does not write anything to Liferay.  Useful for validating mappings.
    db_mode:
        When ``True`` the source connector should prefer a direct database
        connection over the JSON:API.  Concrete source connectors decide how
        to honour this flag; the base pipeline does not change behaviour.
    """

    # --- Source ---
    drupal_url: str
    drupal_user: str
    drupal_password: str

    # --- Target ---
    liferay_url: str
    liferay_user: str
    liferay_password: str
    liferay_site_id: int

    # --- Run options ---
    output_dir: str = "migration_output"
    resume: bool = False
    dry_run: bool = False
    db_mode: bool = False
    no_progress: bool = False

    # --- Site Initializer auto-deploy (B2) ---
    # Absolute path to the Liferay bundles folder (the ``bundles/`` directory
    # produced by ``blade server init``).  When set and ``run`` is invoked
    # without ``--skip-si-deploy``, the pipeline regenerates the Site
    # Initializer Client Extension as a ZIP, hashes its contents and copies it
    # to ``<liferay_bundles_path>/osgi/client-extensions/`` if the digest has
    # not been deployed before, then tails ``bundles/tomcat/logs/catalina.out``
    # waiting for the ``STARTED {erc}`` line.
    #
    # When ``None`` the auto-deploy step is skipped with a warning and the
    # user must deploy the SI manually before re-running ``migrator run``.
    liferay_bundles_path: str | None = None
    # Maximum number of seconds to wait for ``STARTED {erc}`` after copying
    # the ZIP. Defaults to 180 (three minutes), generous for a 2026.Q1.1 LTS
    # local bundle.
    liferay_si_deploy_timeout: int = 180
    # When True the ``run`` command does not auto-deploy the SI even if
    # ``liferay_bundles_path`` is set. Set via ``--skip-si-deploy`` on the CLI.
    skip_si_deploy: bool = False

    # --- Site Initializer integration ---
    # When True (default) the LiferayTargetConnector resolves DDM Structure /
    # Object Definition / Picklist IDs by externalReferenceCode and never tries
    # to create them via the Headless API.  Schema is expected to come from a
    # deployed Site Initializer Client Extension.
    #
    # When False, the connector falls back to legacy behaviour: DDM Structures
    # use the pre-installed "Basic Web Content" structure when an ERC is not
    # found, and Object Definitions still raise (no soft fallback exists).
    liferay_strict_si: bool = True

    # --- Content type routing ---
    # Bundle machine names that should become Liferay Objects (data-centric).
    # All other bundles become Web Content Structures (editorial / DDM).
    # Example: ["event", "product", "job_listing"]
    object_content_types: list = field(default_factory=list)

    # --- Internationalisation ---
    # Language codes to fetch from Drupal and push as i18n keys to Liferay.
    # Example: ["es", "fr", "de"]  (omit the default language)
    translation_languages: list = field(default_factory=list)

    # --- Role mapping ---
    # Maps Drupal role machine names to Liferay role names.
    # Keys that are absent fall back to the built-in _DRUPAL_ROLE_MAP table.
    # Example: {"editor": "Content Reviewer", "power_user": "Power User"}
    user_role_map: dict = field(default_factory=dict)

    # --- Content structure ID overrides ---
    # Pin DDM Structure IDs by Drupal bundle when the structures live in the
    # target site but were created by a Site Initializer (i.e. not migrated
    # by this pipeline, so they are absent from the state DB). The mapper
    # uses this map first, then falls back to the state DB lookup. Without
    # an entry here the node mappers omit ``contentStructureId`` and the
    # node fails the load step. Example:
    #   content_structure_ids:
    #     article: 35704
    #     page:    35700
    content_structure_ids: dict = field(default_factory=dict)

    # ---------------------------------------------------------------------------
    # Derived helpers
    # ---------------------------------------------------------------------------

    @property
    def drupal_base_url(self) -> str:
        """Drupal URL with trailing slash removed."""
        return self.drupal_url.rstrip("/")

    @property
    def liferay_base_url(self) -> str:
        """Liferay URL with trailing slash removed."""
        return self.liferay_url.rstrip("/")

    @property
    def state_db_path(self) -> str:
        """Absolute path to the SQLite state database file."""
        return str(Path(self.output_dir) / "migration_state.db")

    @property
    def report_path(self) -> str:
        """Default path for the generated HTML report."""
        return str(Path(self.output_dir) / "migration_report.html")

    @property
    def csv_report_path(self) -> str:
        """Default path for the generated CSV summary report."""
        return str(Path(self.output_dir) / "migration_report.csv")

    @property
    def failures_csv_path(self) -> str:
        """Default path for the per-record CSV failure log."""
        return str(Path(self.output_dir) / "migration_failures.csv")

    def ensure_output_dir(self) -> None:
        """Create *output_dir* (and any parents) if it does not exist."""
        os.makedirs(self.output_dir, exist_ok=True)


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------

def load_config(path: str | os.PathLike) -> MigrationConfig:
    """Load a :class:`MigrationConfig` from a YAML file.

    The YAML file is expected to have the same keys as the dataclass fields
    (snake_case).  Extra keys are silently ignored so that config files can
    include comments or tool-specific sections without breaking the loader.

    Parameters
    ----------
    path:
        Path to the YAML configuration file.

    Returns
    -------
    MigrationConfig
        Populated configuration object.

    Raises
    ------
    FileNotFoundError
        If *path* does not exist.
    KeyError
        If a required key is absent from the YAML file.
    ValueError
        If a field value cannot be coerced to the expected type.

    Example
    -------
    >>> cfg = load_config("config.yaml")
    >>> print(cfg.liferay_base_url)
    http://localhost:8080
    """
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    with path.open("r", encoding="utf-8") as fh:
        raw: dict[str, Any] = yaml.safe_load(fh) or {}

    # Required fields — raise descriptive KeyError if missing
    required = {
        "drupal_url",
        "drupal_user",
        "drupal_password",
        "liferay_url",
        "liferay_user",
        "liferay_password",
        "liferay_site_id",
    }
    missing = required - raw.keys()
    if missing:
        raise KeyError(
            f"Missing required config key(s): {', '.join(sorted(missing))}"
        )

    return MigrationConfig(
        drupal_url=str(raw["drupal_url"]),
        drupal_user=str(raw["drupal_user"]),
        drupal_password=str(raw["drupal_password"]),
        liferay_url=str(raw["liferay_url"]),
        liferay_user=str(raw["liferay_user"]),
        liferay_password=str(raw["liferay_password"]),
        liferay_site_id=int(raw["liferay_site_id"]),
        output_dir=str(raw.get("output_dir", "migration_output")),
        resume=bool(raw.get("resume", False)),
        dry_run=bool(raw.get("dry_run", False)),
        db_mode=bool(raw.get("db_mode", False)),
        no_progress=bool(raw.get("no_progress", False)),
        object_content_types=list(raw.get("object_content_types", [])),
        translation_languages=list(raw.get("translation_languages", [])),
        user_role_map=dict(raw.get("user_role_map", {})),
        liferay_strict_si=bool(raw.get("liferay_strict_si", True)),
        liferay_bundles_path=(
            str(raw["liferay_bundles_path"])
            if raw.get("liferay_bundles_path")
            else None
        ),
        liferay_si_deploy_timeout=int(raw.get("liferay_si_deploy_timeout", 180)),
        skip_si_deploy=bool(raw.get("skip_si_deploy", False)),
        content_structure_ids=dict(raw.get("content_structure_ids", {})),
    )
