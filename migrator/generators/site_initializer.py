"""
migrator.generators.site_initializer
------------------------------------
Emit a Liferay Client Extension of type ``siteInitializer`` that
pre-creates the Drupal schema (DDM Structures, Object Definitions,
Picklists) before the data pipeline runs.

Why
---
On Liferay DXP 2026.Q1.1 LTS the Headless APIs cannot reliably create
DDM Structures (``POST /o/data-engine/v2.0/data-definitions/...`` persists
field definitions as transient values; the Batch Engine path is a stub).
Liferay's Site Initializer SPI bypasses those entry points and uses the
same internal code path as the product's own sample sites.

This generator walks the Drupal source, delegates field mapping to the
existing :class:`mappers.default.DefaultFieldMapper`, and writes a CE
tree that can be deployed with ``blade gw deploy``.

Contract
--------
See ``docs/site-initializer-architecture.md`` for the authoritative
design. Key invariants enforced here:

1. Layout is **flat** -- ``list-type-definitions/*.json`` and
   ``object-definitions/*.json`` live directly under their type folder,
   never inside a ``group/`` subfolder (empirically validated -- see
   section 3 of the architecture doc).
2. ``client-extension.yaml`` emits **two** entries: the siteInitializer
   and a companion ``oAuthApplicationHeadlessServer`` with a valid
   ``homePageURL``; the Gradle validator rejects the build otherwise.
3. External Reference Codes follow the patterns declared in section 5 of
   the architecture doc (``drupal-object-{bundle}``,
   ``drupal-ddm-{bundle}``, ``drupal-picklist-{bundle}-{field}``).

Usage
-----
From Python::

    from migrator.config import load_config
    from migrator.generators import SiteInitializerGenerator
    from connectors.drupal import DrupalSourceConnector
    from mappers.default import DefaultFieldMapper

    cfg = load_config("config.yaml")
    source = DrupalSourceConnector(cfg)
    mapper = DefaultFieldMapper(cfg)
    gen = SiteInitializerGenerator(cfg, source, mapper)
    gen.generate(output_dir="client-extensions")

From the CLI::

    python -m migrator.cli generate-site-initializer --config config.yaml
    python -m migrator.cli generate-site-initializer --config config.yaml \\
        --site-slug acme --site-name "Acme Corporation"
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable
from urllib.parse import urlparse

from mappers.default import _drupal_to_liferay_locale

if TYPE_CHECKING:  # pragma: no cover
    from migrator.config import MigrationConfig

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@dataclass
class SiteInitializerGeneratorConfig:
    """Runtime options for :class:`SiteInitializerGenerator`.

    Attributes
    ----------
    site_slug:
        Stable slug used in the CE directory name, the site ERC, the OAuth
        companion ID, and Liferay's friendly URL. If ``None``, derived from
        the host of ``MigrationConfig.drupal_url`` (lowercased, non-alphanumerics
        collapsed to ``-``).
    site_name:
        Human-readable site title. If ``None``, derived from the Drupal site
        name exposed by ``/system/site`` (if the source supports it) or from
        a title-cased form of ``site_slug``.
    home_page_url:
        Value written to the companion OAuth application's ``homePageURL``
        property. Must carry an explicit ``http://`` or ``https://`` scheme
        or Liferay rejects the OAuth app with
        ``OAuth2ApplicationHomePageURLSchemeException``. Defaults to the
        Liferay base URL.
    include_object_definitions:
        When ``False`` the generator skips data-centric bundles. Only useful
        for debugging the editorial half of the pipeline.
    include_ddm_structures:
        When ``False`` the generator skips editorial bundles. Useful while
        the DDM Structure JSON shape for SI is still being validated (see
        section 8 of the architecture doc).
    include_picklists:
        When ``False`` the generator skips ``list_string``/``list_integer``
        extraction.
    """

    site_slug: str | None = None
    site_name: str | None = None
    home_page_url: str | None = None
    include_object_definitions: bool = True
    include_ddm_structures: bool = True
    include_picklists: bool = True


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------

# Canonical OAuth scopes that every Drupal SI needs. Keep in sync with the
# architecture doc (section 3 client-extension.yaml block) -- the set is the
# union of scopes needed to create Objects, Picklists, DDM structures and
# to publish Object Definitions after creation.
_OAUTH_ACTIONS: tuple[str, ...] = (
    "Liferay.Headless.Admin.Content.everything",
    "Liferay.Headless.Admin.List.Type.everything",
    "Liferay.Headless.Admin.Taxonomy.everything",
    "Liferay.Headless.Admin.User.everything",
    "Liferay.Headless.Batch.Engine.everything",
    "Liferay.Headless.Delivery.everything",
    "Liferay.Object.Admin.REST.everything",
)

# Folder names under site-initializer/. Centralised so the emitter stubs
# and the packaging step agree on the layout.
_DIR_OBJECT_DEFINITIONS = "object-definitions"
_DIR_LIST_TYPE_DEFINITIONS = "list-type-definitions"
# DDM Structures: BundleSiteInitializer.addOrUpdateDDMStructures scans
# ``ddm-structures/`` (NOT ``journal/structures/`` and NOT
# ``content-structures/``).  The expected on-disk format is the legacy DDM
# XML — see ``_emit_ddm_structures`` for the schema.  The previous
# ``journal/structures/*.json`` layout produced silently-skipped files
# (the Liferay engineering blog post by Priyank Gajera at
# liferay.dev/blogs/-/blogs/site-initializer-using-bundlesiteinitializer
# documents the contract).
_DIR_DDM_STRUCTURES = "ddm-structures"


# Drupal field_type → (DDM ``type`` (input control), DDM ``dataType``,
# DDM ``indexType``).  The legacy DDM XML format requires all three on every
# field; modern Data Engine ``contentStructureFields`` only exposes a subset
# so we cannot reuse it.
#
# ``indexType`` controls how the value is indexed for search:
#   * ``keyword``  — exact match (short strings, IDs, dates, integers).
#   * ``text``     — tokenised, stemmed (long-form rich-text content).
#   * ``none``     — not indexed (binaries, control flags).
#
# NOTE on ``text_area``: in 7.4+ / 2026.Q1, ``text_area`` is *not* registered as
# a DDMFormFieldType service in vanilla DXP. Sending fields with ``type=text_area``
# trips DDMFormValidationException.MustSetValidType during BundleSiteInitializer
# ingestion. We therefore emit ``text`` for all multi-line strings; the data is
# stored identically (``dataType=string``) and the only loss is the multiline
# render hint in the form UI, which can be re-introduced later via a
# ``displayStyle`` setting if needed. See G3.
_DRUPAL_TO_DDM_LEGACY: dict[str, tuple[str, str, str]] = {
    "string":                     ("text",             "string",            "keyword"),
    "string_long":                ("text",             "string",            "text"),
    "text":                       ("text",             "string",            "keyword"),
    "text_long":                  ("text",             "string",            "text"),
    "text_with_summary":          ("text",             "string",            "text"),
    "integer":                    ("text",             "integer",           "keyword"),
    "decimal":                    ("text",             "double",            "keyword"),
    "float":                      ("text",             "double",            "keyword"),
    "boolean":                    ("checkbox",         "boolean",           "none"),
    "datetime":                   ("ddm-date",         "date",              "keyword"),
    "link":                       ("text",             "string",            "text"),
    "email":                      ("text",             "string",            "keyword"),
    "telephone":                  ("text",             "string",            "keyword"),
    "image":                      ("ddm-image",        "image",             "none"),
    "file":                       ("ddm-documentlibrary", "document-library", "none"),
    "entity_reference":           ("text",             "string",            "keyword"),
    "entity_reference_revisions": ("text",             "string",            "keyword"),
    "list_string":                ("select",           "string",            "keyword"),
    "list_integer":               ("select",           "integer",           "keyword"),
}


# Drupal field types that have no useful representation as a DDM field and
# should be skipped entirely from the generated structure. The canonical
# example is ``comment``: Drupal injects a pseudo-field of this type on
# every bundle that has comments enabled, but the JSON:API does not expose
# the comments themselves and Liferay has no equivalent ``commentable``
# DDM field — emitting it produces a useless empty text field that just
# clutters the form. Add other "phantom" Drupal types here as we discover
# them; keep the set lowercase to mirror Drupal's machine names.
_DRUPAL_TYPES_TO_SKIP_IN_DDM: frozenset[str] = frozenset({
    "comment",
})


class SiteInitializerGenerator:
    """Emit a ``siteInitializer`` Client Extension from a Drupal schema.

    The generator orchestrates four phases:

    1. **Resolve identity** -- derive ``site_slug`` and ``site_name`` from the
       configuration and/or Drupal site metadata when the operator has not
       provided them.
    2. **Fetch bundles** -- pull Drupal content types (and their field defs)
       through the injected source connector.
    3. **Emit files** -- write ``client-extension.yaml``, ``site-configuration.json``,
       one JSON per Object / DDM / Picklist via the mapper.
    4. **Finalise** -- log what was produced and return a summary dict for the
       caller (used by the CLI to print a report).

    Parameters
    ----------
    config:
        Loaded :class:`migrator.config.MigrationConfig` (for Drupal/Liferay URLs).
    source:
        A configured :class:`connectors.drupal.DrupalSourceConnector`
        (or compatible). Must expose ``connect()``, ``fetch_entity_types()``,
        and ``fetch_entities(entity_type)``.
    mapper:
        A :class:`mappers.default.DefaultFieldMapper` (or compatible). Must
        expose ``_map_object_definition``.  DDM Structures are emitted as
        legacy XML directly from the bundle (see
        :meth:`_build_ddm_structure_xml`), bypassing the mapper because the
        legacy SI XML format requires fields the modern mapper output does
        not preserve (``indexType``, predefined values per locale, options
        for ``select`` types, etc.).
    options:
        :class:`SiteInitializerGeneratorConfig` with overrides. If omitted,
        defaults are used (everything derived automatically).
    """

    def __init__(
        self,
        config: "MigrationConfig",
        source: Any,
        mapper: Any,
        options: SiteInitializerGeneratorConfig | None = None,
    ) -> None:
        self.config = config
        self.source = source
        self.mapper = mapper
        self.options = options or SiteInitializerGeneratorConfig()

        # Resolved at generate() time, cached for the emitter helpers.
        self._site_slug: str = ""
        self._site_name: str = ""
        self._home_page_url: str = ""

        # Populated by ``_emit_picklists`` and consumed by
        # ``_emit_object_definitions`` to wire
        # ``listTypeDefinitionExternalReferenceCode`` references on Picklist
        # objectFields to the *canonical* (deduped) ERC.
        # Keyed by ``(bundle_machine_name, drupal_field_name)``.
        # See the SI-picklist-dedup section of the architecture doc.
        self._picklist_refs: dict[tuple[str, str], str] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def generate(self, output_dir: str | Path) -> dict[str, Any]:
        """Produce the Client Extension tree under *output_dir*.

        Parameters
        ----------
        output_dir:
            Parent directory under which the CE folder is created. The CE
            folder itself is always named
            ``drupal-schema-{site_slug}``. If a CE with the same name
            already exists its files are overwritten.

        Returns
        -------
        dict
            Summary::

                {
                    "ce_path": "<absolute path to the CE directory>",
                    "site_slug": "...",
                    "site_name": "...",
                    "emitted": {
                        "object_definitions": N,
                        "ddm_structures": N,
                        "picklists": N,
                    },
                }

        Notes
        -----
        This method is re-entrant: calling ``generate()`` twice overwrites
        the files, it does not append. The output is deterministic -- given
        the same Drupal source and config the same bytes are produced,
        so diffs between runs reveal schema drift.
        """
        self._site_slug = self._resolve_site_slug()
        self._site_name = self._resolve_site_name()
        self._home_page_url = self._resolve_home_page_url()

        ce_path = Path(output_dir) / f"drupal-schema-{self._site_slug}"
        si_path = ce_path / "site-initializer"
        si_path.mkdir(parents=True, exist_ok=True)
        (si_path / _DIR_OBJECT_DEFINITIONS).mkdir(exist_ok=True)
        (si_path / _DIR_LIST_TYPE_DEFINITIONS).mkdir(exist_ok=True)
        # DDM dir is only created if there is at least one editorial bundle.

        # Root-level and always-present files
        self._emit_client_extension_yaml(ce_path)
        self._emit_site_configuration(si_path)

        # Source walk -> emit per-entity files
        summary: dict[str, int] = {
            "object_definitions": 0,
            "ddm_structures": 0,
            "picklists": 0,
        }

        self.source.connect()
        try:
            bundles = self._collect_bundles()
            # Picklists must be emitted *before* Object Definitions so that
            # ``self._picklist_refs`` is populated when the Object emitter
            # injects ``listTypeDefinitionExternalReferenceCode`` for Picklist
            # fields. Editorial DDM Structures don't reference picklists, so
            # their order is unconstrained.
            if self.options.include_picklists:
                summary["picklists"] = self._emit_picklists(
                    si_path / _DIR_LIST_TYPE_DEFINITIONS,
                    bundles["object"] + bundles["ddm"],
                )
            if self.options.include_object_definitions:
                summary["object_definitions"] = self._emit_object_definitions(
                    si_path / _DIR_OBJECT_DEFINITIONS,
                    bundles["object"],
                )
            if self.options.include_ddm_structures:
                if bundles["ddm"]:
                    (si_path / _DIR_DDM_STRUCTURES).mkdir(
                        parents=True, exist_ok=True
                    )
                summary["ddm_structures"] = self._emit_ddm_structures(
                    si_path / _DIR_DDM_STRUCTURES,
                    bundles["ddm"],
                )
        finally:
            close = getattr(self.source, "close", None)
            if callable(close):
                close()

        logger.info(
            "Site Initializer emitted at %s -- %d objects, %d DDM, %d picklists",
            ce_path,
            summary["object_definitions"],
            summary["ddm_structures"],
            summary["picklists"],
        )

        return {
            "ce_path": str(ce_path.resolve()),
            "site_slug": self._site_slug,
            "site_name": self._site_name,
            "emitted": summary,
        }

    def package_zip(self, ce_path: str | Path) -> Path:
        """Package an emitted CE folder into a deployable ``.zip``.

        Produces ``drupal-schema-{slug}.zip`` *next to* ``ce_path`` so the
        operator can drop it directly into
        ``bundles/osgi/client-extensions/`` without further unpacking.

        Layout invariants -- these mirror what ``blade gw deploy`` produces
        from the same folder, and what Liferay's siteInitializer SPI
        expects to read::

            drupal-schema-{slug}.zip
              client-extension.yaml
              site-initializer/
                site-configuration.json
                ddm-structures/*.xml
                object-definitions/*.json
                list-type-definitions/*.json

        - ``client-extension.yaml`` is at the **ZIP root**, not nested.
        - The ``site-initializer/`` subtree is preserved.
        - No wrapping ``drupal-schema-{slug}/`` directory inside the ZIP.
        - ``__pycache__``, ``.DS_Store`` and ``*.pyc`` are excluded so
          accidental dev artefacts do not ship to the portal.

        Parameters
        ----------
        ce_path:
            Path returned by :meth:`generate` (or any equivalent CE folder).
            Must contain a ``client-extension.yaml`` at its root.

        Returns
        -------
        Path
            Absolute path of the created ``.zip``.

        Raises
        ------
        FileNotFoundError
            If *ce_path* does not exist or is not a directory.
        ValueError
            If *ce_path* does not contain ``client-extension.yaml``.
        """
        ce_dir = Path(ce_path)
        if not ce_dir.is_dir():
            raise FileNotFoundError(
                f"Cannot package: {ce_dir} is not an existing directory."
            )
        if not (ce_dir / "client-extension.yaml").is_file():
            raise ValueError(
                f"Cannot package: {ce_dir}/client-extension.yaml is missing. "
                "Run generate() before package_zip()."
            )

        zip_path = ce_dir.parent / f"{ce_dir.name}.zip"
        with zipfile.ZipFile(
            zip_path, "w", compression=zipfile.ZIP_DEFLATED
        ) as zf:
            for entry in sorted(ce_dir.rglob("*")):
                # Skip directories (zipfile creates entries from files only)
                # and any noise that would not survive a `blade gw deploy`.
                if entry.is_dir():
                    continue
                if any(part == "__pycache__" for part in entry.parts):
                    continue
                if entry.name == ".DS_Store":
                    continue
                if entry.suffix == ".pyc":
                    continue
                # arcname is relative to ce_dir -> no wrapping folder.
                arcname = entry.relative_to(ce_dir).as_posix()
                zf.write(entry, arcname=arcname)

        logger.info(
            "Site Initializer packaged at %s (%d bytes)",
            zip_path,
            zip_path.stat().st_size,
        )
        return zip_path.resolve()

    # ------------------------------------------------------------------
    # Identity resolution (site_slug / site_name / home_page_url)
    # ------------------------------------------------------------------

    def _resolve_site_slug(self) -> str:
        """Return the explicit slug or derive one from ``drupal_url``."""
        if self.options.site_slug:
            slug = self.options.site_slug
        else:
            host = urlparse(self.config.drupal_base_url).hostname or "drupal"
            slug = host.lower()
            # Strip common www. prefix for readability.
            if slug.startswith("www."):
                slug = slug[4:]
            slug = re.sub(r"[^a-z0-9]+", "-", slug).strip("-")

        if not slug:
            raise ValueError(
                "Could not resolve a site_slug from config.drupal_url="
                f"{self.config.drupal_url!r}; pass --site-slug explicitly."
            )
        return slug

    def _resolve_site_name(self) -> str:
        """Return the explicit name or best-effort derive one.

        Derivation order:

        1. ``options.site_name`` if set.
        2. Ask the source connector via ``fetch_site_name()`` if it exposes
           that method (optional -- not all source connectors will).
        3. Fallback: title-case of ``site_slug`` with dashes turned into spaces.
        """
        if self.options.site_name:
            return self.options.site_name

        fetch_name = getattr(self.source, "fetch_site_name", None)
        if callable(fetch_name):
            try:
                name = fetch_name()
                if name:
                    return str(name)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "fetch_site_name() failed (%s) -- falling back to slug.",
                    exc,
                )

        return self._site_slug.replace("-", " ").title()

    def _resolve_home_page_url(self) -> str:
        """Return a URL with http/https scheme for the OAuth companion."""
        if self.options.home_page_url:
            url = self.options.home_page_url
        else:
            url = self.config.liferay_base_url
        # Defensive: the OAuth validator on Liferay rejects scheme-less URLs.
        if not url.startswith(("http://", "https://")):
            raise ValueError(
                f"home_page_url must include an http/https scheme, got {url!r}."
            )
        return url

    # ------------------------------------------------------------------
    # Source walking
    # ------------------------------------------------------------------

    def _collect_bundles(self) -> dict[str, list[dict[str, Any]]]:
        """Pull Drupal content types and split them by target kind.

        Returns a dict with two lists::

            {
                "object": [<node_type entity>, ...],   # becomes Object Definitions
                "ddm":    [<node_type entity>, ...],   # becomes DDM Structures
            }

        Routing is delegated to the source connector: ``fetch_entities`` uses
        :attr:`MigrationConfig.object_content_types` internally to partition
        node_type resources into the object vs. ddm buckets, so this helper
        simply calls both sides. Each yielded entity is enriched with
        ``attributes._fields`` -- that field list drives both the Object /
        DDM emitters and the picklist extraction (for ``list_*`` fields).
        """
        object_bundles: list[dict[str, Any]] = []
        ddm_bundles: list[dict[str, Any]] = []

        try:
            object_bundles = list(self.source.fetch_entities("object_definition"))
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not fetch Object content types from source (%s) -- "
                "skipping object_definitions.",
                exc,
            )

        try:
            ddm_bundles = list(self.source.fetch_entities("ddm_structure"))
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not fetch editorial content types from source (%s) -- "
                "skipping ddm_structures.",
                exc,
            )

        logger.info(
            "Collected %d Object bundles, %d DDM bundles from Drupal.",
            len(object_bundles),
            len(ddm_bundles),
        )
        return {"object": object_bundles, "ddm": ddm_bundles}

    # ------------------------------------------------------------------
    # File emitters
    # ------------------------------------------------------------------

    def _emit_client_extension_yaml(self, ce_path: Path) -> None:
        """Write the CE descriptor with both siteInitializer and OAuth entries.

        The YAML is rendered by hand (no ``yaml.dump``) so the output is
        stable, human-friendly, and keeps the exact key order declared in
        the architecture doc. This matches the canary validated on
        2026-04-24.
        """
        ce_id = f"drupal-schema-{self._site_slug}"
        oauth_id = f"{ce_id}-oauth-headless-server"
        site_erc = f"{ce_id}-site"
        friendly_url = f"/drupal-schema-{self._site_slug}"

        actions_block = "\n".join(f'    - "{a}"' for a in _OAUTH_ACTIONS)
        content = f"""assemble:
  - from: site-initializer
    into: site-initializer

{ce_id}:
  name: "Drupal Schema -- {self._site_name}"
  description: "Provisions Object Definitions, Picklists and DDM Structures migrated from Drupal."
  oAuthApplicationHeadlessServer: {oauth_id}
  siteExternalReferenceCode: {site_erc}
  siteFriendlyURL: {friendly_url}
  siteName: "{self._site_name}"
  type: siteInitializer

{oauth_id}:
  description: "OAuth application used by the Drupal Schema Site Initializer to call headless APIs."
  homePageURL: {self._home_page_url}
  name: "Drupal Schema OAuth Headless Server -- {self._site_name}"
  oAuthActions:
{actions_block}
  type: oAuthApplicationHeadlessServer
"""
        (ce_path / "client-extension.yaml").write_text(content, encoding="utf-8")
        logger.debug("Wrote %s/client-extension.yaml", ce_path)

    def _emit_site_configuration(self, si_path: Path) -> None:
        """Write ``site-initializer/site-configuration.json``.

        Emits the minimal site config that the canary validated:
        private site, manual membership, no membership restriction.
        """
        payload = {
            "manualMembership": "true",
            "membershipRestriction": "0",
            "typeSite": "1",
        }
        (si_path / "site-configuration.json").write_text(
            json.dumps(payload, indent=2) + "\n",
            encoding="utf-8",
        )
        logger.debug("Wrote %s/site-configuration.json", si_path)

    def _emit_object_definitions(
        self,
        target_dir: Path,
        bundles: list[dict[str, Any]],
    ) -> int:
        """Write one JSON file per Object Definition into *target_dir*.

        Each file is named ``{externalReferenceCode}.json`` (ERC pattern:
        ``drupal-object-{bundle}`` -- enforced by the mapper) and contains
        the DTO produced by ``mapper._map_object_definition``. That DTO is
        the exact shape Liferay's Object Admin REST API consumes -- the
        canary proved it is accepted unchanged by the SI extender.

        Picklist wiring (B4 / SI-picklist-dedup)
        ----------------------------------------
        After mapping, this emitter walks the Drupal bundle's ``_fields`` and
        for every ``list_string`` / ``list_integer`` field looks up the
        canonical picklist ERC in ``self._picklist_refs`` (populated by
        :meth:`_emit_picklists`). The matching entry in the payload's
        ``objectFields`` array is enriched with
        ``listTypeDefinitionExternalReferenceCode`` so the SI extender
        creates the picklist reference at activation time. The mapper does
        not do this itself because the canonical ERC depends on cross-bundle
        deduplication that only the generator can compute.

        Returns the number of files written.
        """
        written = 0
        for bundle in bundles:
            try:
                payload = self.mapper._map_object_definition(bundle)
            except Exception as exc:  # noqa: BLE001
                machine_name = (
                    bundle.get("attributes", {}).get("drupal_internal__type", "?")
                )
                logger.error(
                    "Failed to map Object Definition for bundle %r: %s -- skipping.",
                    machine_name,
                    exc,
                )
                continue

            erc = payload.get("externalReferenceCode")
            if not erc:
                logger.warning(
                    "Mapper returned an Object Definition without "
                    "externalReferenceCode (%r) -- skipping.",
                    payload.get("name"),
                )
                continue

            # Inject listTypeDefinitionExternalReferenceCode for Picklist fields.
            self._wire_picklist_refs(bundle, payload)

            out_path = target_dir / f"{erc}.json"
            out_path.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            written += 1
            logger.debug("Wrote %s", out_path)

        return written

    def _wire_picklist_refs(
        self,
        bundle: dict[str, Any],
        payload: dict[str, Any],
    ) -> None:
        """Inject ``listTypeDefinitionExternalReferenceCode`` into Picklist fields.

        Walks the bundle's Drupal ``_fields`` looking for ``list_*`` types,
        translates each Drupal field_name to the camelCase Liferay objectField
        name (matching what the mapper produced), and writes the canonical
        picklist ERC stored in :attr:`_picklist_refs` onto the matching
        ``objectFields`` entry.

        Silently no-ops when ``_picklist_refs`` is empty (e.g. if picklist
        emission was disabled via ``include_picklists=False``) -- the
        resulting Object Definition simply has Picklist fields without a list
        reference, which Liferay rejects at SI activation but is the same
        behaviour as before B4.
        """
        from mappers.default import _field_name_to_camel  # local import: heavy module

        if not self._picklist_refs:
            return

        attrs = bundle.get("attributes", {}) or {}
        machine_name = attrs.get("drupal_internal__type", "")
        if not machine_name:
            return

        # Build {camelCaseFieldName: canonical_erc} for this bundle's list fields.
        list_field_refs: dict[str, str] = {}
        for f in attrs.get("_fields", []) or []:
            ftype = f.get("field_type", "")
            if ftype not in ("list_string", "list_integer"):
                continue
            drupal_name = f.get("field_name", "")
            if not drupal_name:
                continue
            erc = self._picklist_refs.get((machine_name, drupal_name))
            if not erc:
                continue
            list_field_refs[_field_name_to_camel(drupal_name)] = erc

        if not list_field_refs:
            return

        for obj_field in payload.get("objectFields", []) or []:
            if obj_field.get("businessType") != "Picklist":
                continue
            erc = list_field_refs.get(obj_field.get("name", ""))
            if erc:
                obj_field["listTypeDefinitionExternalReferenceCode"] = erc

    def _emit_ddm_structures(
        self,
        target_dir: Path,
        bundles: list[dict[str, Any]],
    ) -> int:
        """Write one legacy DDM XML file per editorial bundle into *target_dir*.

        Format
        ------
        ``BundleSiteInitializer.addOrUpdateDDMStructures`` (Liferay DXP 2026.Q1
        LTS) consumes the legacy DDM XML format -- not the modern Data Engine
        ``contentStructureFields`` JSON.  Each file is named
        ``{machine_name}.xml`` and has the shape::

            <?xml version="1.0"?>
            <root>
              <structure>
                <name language-id="en_US">Article</name>
                <name language-id="es_ES">Artículo</name>
                <description language-id="en_US"></description>
                <definition><![CDATA[
                  {
                    "availableLanguageIds": ["en_US", "es_ES"],
                    "defaultLanguageId": "en_US",
                    "fields": [{
                      "dataType": "string",
                      "fieldReference": "title",
                      "indexType": "keyword",
                      "label": {"en_US": "Title", "es_ES": "Título"},
                      "localizable": true,
                      "name": "title",
                      "predefinedValue": {"en_US": "", "es_ES": ""},
                      "readOnly": false,
                      "repeatable": false,
                      "required": false,
                      "showLabel": true,
                      "type": "text"
                    }]
                  }
                ]]></definition>
              </structure>
            </root>

        The XML has no ``externalReferenceCode`` field -- the SI uses the
        ``<name>`` element (and the file name) to derive the structure key.
        ``connectors.liferay.LiferayTargetConnector._get_ddm_structure_id_by_erc``
        knows about this asymmetry and resolves DDM Structures by structure
        key/name rather than by ERC.

        Returns the number of files written.
        """
        written = 0
        for bundle in bundles:
            attrs = bundle.get("attributes", {}) or {}
            machine_name = attrs.get("drupal_internal__type", "")
            if not machine_name:
                logger.warning(
                    "DDM bundle has no drupal_internal__type -- skipping: %s",
                    bundle.get("id", "?"),
                )
                continue

            try:
                xml_bytes = self._build_ddm_structure_xml(bundle)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Failed to build DDM XML for bundle %r: %s -- skipping.",
                    machine_name,
                    exc,
                )
                continue

            out_path = target_dir / f"{machine_name}.xml"
            out_path.write_bytes(xml_bytes)
            written += 1
            logger.debug("Wrote %s", out_path)

        return written

    # ------------------------------------------------------------------
    # Legacy DDM XML emission helpers
    # ------------------------------------------------------------------

    def _build_ddm_structure_xml(self, bundle: dict[str, Any]) -> bytes:
        """Render a single bundle as legacy DDM Structure XML (UTF-8 bytes).

        See :meth:`_emit_ddm_structures` for the format contract.  Splitting
        this out of the emitter loop makes unit testing trivial (no temp dir
        needed) and keeps the emitter focused on I/O.
        """
        attrs: dict[str, Any] = bundle.get("attributes", {}) or {}
        machine_name: str = attrs.get("drupal_internal__type", "")
        # Drupal's ``name`` is the human-readable label (e.g. "Basic page").
        # We keep it as ``description`` so it's still visible in the UI, but
        # the ``name`` of the DDM Structure must be the *machine_name*
        # capitalised (e.g. "Page", "Article"). Reason: Liferay does not
        # expose the structure's ``ddmStructureKey`` via the Headless content
        # delivery REST endpoint; the connector resolves DDM ERCs by
        # normalising the ``name`` field (lowercase + non-alphanumeric → ``_``)
        # and matching against the ERC suffix. If we used Drupal's display
        # label, "Basic page" would normalise to ``basic_page`` and never
        # match the ``drupal-ddm-page`` ERC. Capitalising the machine_name
        # keeps the match deterministic. See G2.
        display_label: str = attrs.get("name", machine_name) or machine_name
        canonical_label: str = (
            machine_name.replace("_", " ").title() if machine_name else display_label
        )
        ct_translations: dict[str, dict[str, Any]] = (
            bundle.get("_translations", {}) or {}
        )

        # Build the per-locale name map. Default locale (en_US) always wins
        # for en_US even when Drupal exposes an en translation. Translations
        # still come from Drupal so non-default locales render the user's
        # localised label.
        name_i18n: dict[str, str] = {"en_US": canonical_label}
        for langcode, t_attrs in ct_translations.items():
            if not isinstance(t_attrs, dict):
                continue
            t_name = t_attrs.get("name")
            if not t_name or not isinstance(t_name, str):
                continue
            locale = _drupal_to_liferay_locale(langcode)
            if locale and locale != "en_US":
                name_i18n[locale] = t_name

        # Build the legacy DDM JSON definition (the CDATA payload).
        definition = self._build_ddm_definition(bundle, name_i18n)
        definition_json = json.dumps(definition, indent=2, ensure_ascii=False)

        # Assemble the XML.  We keep this as a hand-built string rather than
        # using xml.etree because (a) we need a CDATA section verbatim and
        # (b) the file is read by Liferay's legacy Java parser, which is
        # forgiving about whitespace but strict about the CDATA marker.
        lines: list[str] = ['<?xml version="1.0"?>', "<root>", "\t<structure>"]
        for locale in sorted(name_i18n):
            value = _xml_escape(name_i18n[locale])
            lines.append(
                f'\t\t<name language-id="{locale}">{value}</name>'
            )
        # Description carries the original Drupal label so users still see it
        # in the UI when the canonical name diverges from the friendly one.
        description_text = _xml_escape(display_label) if display_label != canonical_label else ""
        lines.append(
            f'\t\t<description language-id="en_US">{description_text}</description>'
        )
        lines.append("\t\t<definition><![CDATA[")
        lines.append(definition_json)
        lines.append("\t\t]]></definition>")
        lines.append("\t</structure>")
        lines.append("</root>")
        lines.append("")  # trailing newline
        return "\n".join(lines).encode("utf-8")

    def _build_ddm_definition(
        self,
        bundle: dict[str, Any],
        name_i18n: dict[str, str],
    ) -> dict[str, Any]:
        """Build the legacy DDM JSON definition for a bundle.

        The returned dict matches the shape Liferay expects inside the
        ``<definition>`` CDATA block.  It is the model the SI uses to
        materialise field rows in the ``DDMStructure`` table.
        """
        attrs: dict[str, Any] = bundle.get("attributes", {}) or {}
        fields: list[dict[str, Any]] = attrs.get("_fields", []) or []
        machine_name: str = attrs.get("drupal_internal__type", "")

        # The set of locales we offer translations for -- union of the
        # structure-level names and every field's translation set.
        locales: set[str] = set(name_i18n.keys())
        for f in fields:
            for langcode in (f.get("_translations") or {}).keys():
                locale = _drupal_to_liferay_locale(langcode)
                if locale:
                    locales.add(locale)
        if not locales:
            locales.add("en_US")
        sorted_locales = sorted(locales)

        ddm_fields: list[dict[str, Any]] = []
        for f in fields:
            drupal_type = f.get("field_type", "string")
            # Skip Drupal pseudo-fields that have no DDM analogue (see
            # ``_DRUPAL_TYPES_TO_SKIP_IN_DDM`` for the rationale).
            if drupal_type in _DRUPAL_TYPES_TO_SKIP_IN_DDM:
                logger.debug(
                    "ddm_structure %s: skipping field %r of phantom Drupal type %r.",
                    machine_name,
                    f.get("field_name"),
                    drupal_type,
                )
                continue
            mapping = _DRUPAL_TO_DDM_LEGACY.get(drupal_type)
            if mapping is None:
                logger.warning(
                    "ddm_structure %s: unknown Drupal field type %r for field "
                    "%r -- defaulting to text/string/keyword.",
                    machine_name,
                    drupal_type,
                    f.get("field_name"),
                )
                ddm_type, ddm_data_type, ddm_index_type = (
                    "text", "string", "keyword",
                )
            else:
                ddm_type, ddm_data_type, ddm_index_type = mapping

            field_name = f.get("field_name", "")
            if not field_name:
                continue
            field_label = f.get("label") or field_name
            field_translations: dict[str, dict[str, Any]] = (
                f.get("_translations", {}) or {}
            )

            label_i18n: dict[str, str] = {"en_US": field_label}
            for langcode, t_attrs in field_translations.items():
                if not isinstance(t_attrs, dict):
                    continue
                t_label = t_attrs.get("label")
                if not t_label or not isinstance(t_label, str):
                    continue
                locale = _drupal_to_liferay_locale(langcode)
                if locale and locale != "en_US":
                    label_i18n[locale] = t_label

            # Predefined values are empty strings -- one per locale so the
            # DDMStructure parser does not complain about missing entries.
            predefined: dict[str, str] = {loc: "" for loc in sorted_locales}

            ddm_field: dict[str, Any] = {
                "dataType": ddm_data_type,
                "fieldReference": field_name,
                "indexType": ddm_index_type,
                "label": {
                    loc: label_i18n.get(loc, label_i18n.get("en_US", field_label))
                    for loc in sorted_locales
                },
                "localizable": ddm_data_type == "string",
                "name": field_name,
                "predefinedValue": predefined,
                "readOnly": False,
                "repeatable": bool(f.get("repeatable", False)),
                "required": bool(f.get("required", False)),
                "showLabel": True,
                "type": ddm_type,
            }

            # Picklist fields need an ``options`` block (legacy DDM cannot
            # reference list-type-definitions cross-cutting; the picklist
            # values live inline in the structure).
            if ddm_type == "select":
                options: list[dict[str, Any]] = []
                for av in (f.get("allowed_values") or []):
                    if not isinstance(av, dict):
                        continue
                    value = av.get("value")
                    label = av.get("label", value)
                    if value is None:
                        continue
                    options.append({
                        "label": {loc: str(label) for loc in sorted_locales},
                        "value": str(value),
                    })
                ddm_field["options"] = options
                # ``select`` defaults to a dropdown UI; multi-select needs
                # an explicit hint that legacy DDM honours.
                if drupal_type == "list_string":
                    ddm_field["multiple"] = bool(
                        f.get("cardinality", 1) not in (1, "1")
                    )

            ddm_fields.append(ddm_field)

        return {
            "availableLanguageIds": sorted_locales,
            "defaultLanguageId": "en_US",
            "fields": ddm_fields,
        }

    def _emit_picklists(
        self,
        target_dir: Path,
        bundles: list[dict[str, Any]],
    ) -> int:
        """Write one JSON file per *unique* Picklist into *target_dir*.

        Picklists come from Drupal ``list_string`` / ``list_integer`` field
        config entries; a single bundle can contribute multiple picklists
        (one per field). The :class:`connectors.drupal.DrupalSourceConnector`
        enriches every list field with an ``allowed_values`` list of
        ``{"value": ..., "label": ...}`` dicts -- this emitter consumes that
        list directly.

        Deduplication (B4 / SI-picklist-dedup)
        --------------------------------------
        When two bundles use the same ``allowed_values`` set (and the same
        per-locale translations), the generator emits a **single** picklist
        and records every member in ``self._picklist_refs`` so that
        :meth:`_emit_object_definitions` can wire all consumers to the same
        canonical ERC. The picklist's display ``name`` and ``name_i18n`` are
        taken from the alphabetically-first ``(bundle, field)`` member --
        deterministic and human-readable.

        Picklists with an empty ``allowed_values`` list never share -- each
        bundle gets its own per-bundle ERC, on the assumption that an empty
        list signals "field_storage_config was unreachable" rather than a
        genuine empty enum, and merging unrelated unreachable lists would
        be misleading.

        ERC patterns (canonical member only):
          * list definition -> ``drupal-picklist-{canonical_bundle}-{canonical_field}``
          * list entry      -> ``drupal-picklist-{canonical_bundle}-{canonical_field}-{value}``

        Returns the number of files written (i.e. the number of unique
        picklists, not the number of fields that reference them).
        """
        # Reset cross-emitter state -- generator instances may be reused.
        self._picklist_refs = {}

        # ---- Pass 1: collect every list_* field across all bundles ----
        # Each item carries everything the emitter needs in pass 2.
        items: list[dict[str, Any]] = []

        for bundle in bundles:
            attrs = bundle.get("attributes", {})
            machine_name = attrs.get("drupal_internal__type", "")
            if not machine_name:
                continue
            fields = attrs.get("_fields", []) or []

            seen_in_bundle: set[str] = set()
            for f in fields:
                ftype = f.get("field_type", "")
                if ftype not in ("list_string", "list_integer"):
                    continue
                field_name = f.get("field_name", "")
                if not field_name:
                    continue
                # Same (bundle, field) can appear twice if the source enriches
                # the field list redundantly -- keep the first occurrence.
                if field_name in seen_in_bundle:
                    continue
                seen_in_bundle.add(field_name)

                label = f.get("label") or field_name
                allowed = list(f.get("allowed_values") or [])

                # i18n label for the picklist itself comes from the field's
                # ``_translations`` (Drupal field_config translation).
                field_translations: dict[str, dict[str, Any]] = (
                    f.get("_translations", {}) or {}
                )
                list_name_i18n: dict[str, str] = {"en_US": label}
                for langcode, t_attrs in field_translations.items():
                    if not isinstance(t_attrs, dict):
                        continue
                    t_label = t_attrs.get("label")
                    if not t_label or not isinstance(t_label, str):
                        continue
                    locale = _drupal_to_liferay_locale(langcode)
                    if locale and locale != "en_US":
                        list_name_i18n[locale] = t_label

                # Per-entry translated labels: keyed by langcode -> {value: label}.
                # Drupal's Configuration Translation surfaces these via the
                # field_storage_config endpoint when Accept-Language is set.
                av_translations: dict[str, dict[str, str]] = (
                    f.get("_allowed_values_translations", {}) or {}
                )

                items.append({
                    "bundle": machine_name,
                    "field_name": field_name,
                    "label": label,
                    "allowed": allowed,
                    "av_translations": av_translations,
                    "list_name_i18n": list_name_i18n,
                })

        # ---- Pass 2: group by content fingerprint, pick canonical, emit ----
        # Sort first so the alphabetically-first (bundle, field) consistently
        # wins as the canonical ERC across runs and across Python dict orderings.
        items.sort(key=lambda it: (it["bundle"], it["field_name"]))

        groups: dict[str, list[dict[str, Any]]] = {}
        for it in items:
            if not it["allowed"]:
                # Empty allowed_values -> never share. Use a unique fingerprint
                # so each empty-list picklist stays separate.
                fp = f"empty::{it['bundle']}::{it['field_name']}"
            else:
                fp = _picklist_fingerprint(it["allowed"], it["av_translations"])
            groups.setdefault(fp, []).append(it)

        written = 0
        for fp, members in groups.items():
            canonical = members[0]  # alphabetically first thanks to the sort above
            erc_base = _picklist_erc(canonical["bundle"], canonical["field_name"])

            # Record refs for *all* members so Object Definitions resolve
            # to the same canonical ERC regardless of which bundle they
            # belong to.
            for m in members:
                self._picklist_refs[(m["bundle"], m["field_name"])] = erc_base

            allowed = canonical["allowed"]
            label = canonical["label"]
            list_name_i18n = canonical["list_name_i18n"]
            av_translations = canonical["av_translations"]

            if not allowed:
                logger.warning(
                    "Picklist %s has no allowed_values (field_storage_config "
                    "unavailable?) - emitting with empty listTypeEntries.",
                    erc_base,
                )

            entries: list[dict[str, Any]] = []
            for av in allowed:
                value = str(av.get("value", "")).strip()
                if not value:
                    continue
                entry_label = str(av.get("label", value))
                entry_name_i18n: dict[str, str] = {"en_US": entry_label}
                for langcode, value_to_label in av_translations.items():
                    translated = value_to_label.get(value)
                    if not translated:
                        continue
                    locale = _drupal_to_liferay_locale(langcode)
                    if locale and locale != "en_US":
                        entry_name_i18n[locale] = translated
                entries.append({
                    "externalReferenceCode": f"{erc_base}-{_slugify(value)}",
                    "key": value,
                    "name": entry_label,
                    "name_i18n": entry_name_i18n,
                })

            payload = {
                "externalReferenceCode": erc_base,
                "name": label,
                "name_i18n": list_name_i18n,
                "listTypeEntries": entries,
            }
            out_path = target_dir / f"{erc_base}.json"
            out_path.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            written += 1
            logger.debug(
                "Wrote %s (shared by %d field(s))",
                out_path,
                len(members),
            )
            if len(members) > 1:
                logger.info(
                    "Picklist %s deduplicated across %d field(s): %s",
                    erc_base,
                    len(members),
                    ", ".join(f"{m['bundle']}.{m['field_name']}" for m in members),
                )

        return written


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

def _picklist_erc(bundle: str, field_name: str) -> str:
    """Build the canonical picklist ERC: ``drupal-picklist-{bundle}-{field}``.

    Both segments are slugified so exotic Drupal machine names (uppercase,
    underscores) produce stable, filesystem-safe ERCs.
    """
    return f"drupal-picklist-{_slugify(bundle)}-{_slugify(field_name)}"


def _picklist_fingerprint(
    allowed: list[dict[str, Any]],
    av_translations: dict[str, dict[str, str]],
) -> str:
    """Stable content fingerprint for picklist deduplication.

    Two list_* fields produce the *same* fingerprint iff they expose the
    same set of (value, label) pairs **and** the same per-locale translation
    overrides for those values. The picklist's display name and per-bundle
    label are deliberately *not* included -- they are presentational
    metadata that varies between fields without changing the underlying
    enum, and excluding them is what lets the dedup actually fire on
    realistic schemas (e.g. ``status`` reused across Article, Event, Job).

    The implementation builds a deterministic JSON string and hashes it
    with SHA-1; the truncated hex digest is purely a cache key (no
    cryptographic claim is intended).
    """
    # Canonicalise allowed_values: sort by value, keep label.
    norm_allowed = sorted(
        (
            (str(av.get("value", "")), str(av.get("label", "")))
            for av in (allowed or [])
            if str(av.get("value", "")).strip()
        ),
        key=lambda pair: pair[0],
    )
    # Canonicalise translations: sort outer dict by langcode, inner by value.
    norm_translations = {
        lang: dict(sorted((v_to_l or {}).items()))
        for lang, v_to_l in sorted((av_translations or {}).items())
    }
    blob = json.dumps(
        {"allowed": norm_allowed, "translations": norm_translations},
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]


def _slugify(s: str) -> str:
    """Lowercase + non-alphanumerics -> dashes, trimmed."""
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def _xml_escape(value: str) -> str:
    """Escape XML metacharacters (``&``, ``<``, ``>``, ``"``, ``'``).

    Liferay's legacy DDM XML parser is forgiving but does not tolerate raw
    angle brackets in element text.  ``xml.sax.saxutils.escape`` only
    handles three of the five entities so we hand-roll the lookup; this
    also keeps the escape behaviour predictable for golden-file tests.
    """
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )
