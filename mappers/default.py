"""
mappers/default.py
------------------
DefaultFieldMapper — transforms raw Drupal JSON:API entities into Liferay
Headless API request payloads.

Design notes
------------
* Dispatches on ``entity_type`` (the connector's double-underscore key format,
  e.g. ``"node__article"``).
* Never raises on a missing *optional* field — logs a warning and skips/defaults.
* Always includes ``externalReferenceCode`` in every output dict.
* Keys prefixed with ``_`` are internal control fields (stripped by the target
  connector before POSTing to Liferay).
* File bytes are fetched inline via ``_fetch_file_bytes`` so the target connector
  can upload immediately with ``_file_bytes`` already populated.

ERC conventions (from drupal-liferay-mapping-guide.md §4)
---------------------------------------------------------
  taxonomy_vocabulary  → drupal-vocab-{uuid}
  taxonomy_term        → drupal-term-{uuid}
  user                 → drupal-user-{uuid}
  file                 → drupal-file-{uuid}
  media                → drupal-media-{uuid}
  node                 → drupal-node-{uuid}   (nid is less stable than uuid)
  menu_link_content    → drupal-menu-{uuid}

State id_map keys
-----------------
``state.get_id_map(entity_type)`` returns ``{source_id: target_id}`` where
``source_id`` is the Drupal UUID as stored by the pipeline (``entity["id"]``).
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import requests

from migrator.config import MigrationConfig
from migrator.pipeline import FieldMapper
from migrator.state import MigrationState

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Field-type mapping tables (drupal-liferay-mapping-guide.md §2)
# ---------------------------------------------------------------------------

# Maps Drupal field type → (businessType, DBType, needs_timeStorage, lang_indexed)
# lang_indexed=True → add indexedLanguageId (only valid for String/Clob DBTypes)
# needs_timeStorage=True → add objectFieldSettings with timeStorage=convertToUTC
_DRUPAL_TO_OBJECT_FIELD: dict[str, tuple[str, str, bool, bool]] = {
    "string":              ("Text",        "String",  False, True),
    "string_long":         ("LongText",    "Clob",    False, True),
    "text":                ("RichText",    "Clob",    False, True),
    "text_long":           ("RichText",    "Clob",    False, True),
    "text_with_summary":   ("RichText",    "Clob",    False, True),
    "integer":             ("Integer",     "Integer", False, False),
    "decimal":             ("Decimal",     "Double",  False, False),
    "float":               ("Decimal",     "Double",  False, False),
    "boolean":             ("Boolean",     "Boolean", False, False),
    "datetime":            ("DateTime",    "DateTime",True,  False),
    "link":                ("Text",        "String",  False, True),
    "email":               ("Text",        "String",  False, True),
    "telephone":           ("Text",        "String",  False, True),
    # File/image refs → store D&M document ID
    "image":               ("LongInteger", "Long",    False, False),
    "file":                ("LongInteger", "Long",    False, False),
    # Entity references → store Liferay ID; taxonomy handled via categorization
    "entity_reference":    ("LongInteger", "Long",    False, False),
    "entity_reference_revisions": ("LongInteger", "Long", False, False),
    # List fields → Picklist (requires listTypeDefinitionId post-migration)
    "list_string":         ("Picklist",    "String",  False, True),
    "list_integer":        ("Picklist",    "String",  False, True),
}

# DDM field type identifier (used in the Batch Engine structure definition)
_DRUPAL_TO_DDM_FIELD: dict[str, str] = {
    "string":              "text",
    "string_long":         "text",
    "text":                "text",
    "text_long":           "text",
    "text_with_summary":   "text",
    "integer":             "integer",
    "decimal":             "decimal",
    "float":               "decimal",
    "boolean":             "checkbox",
    "datetime":            "date",
    "link":                "link",
    "email":               "text",
    "telephone":           "text",
    "image":               "image",
    "file":                "document_library",
    "entity_reference":    "text",
    "entity_reference_revisions": "text",
    "list_string":         "select",
    "list_integer":        "select",
}

# Default Drupal role machine name → Liferay role name mapping.
# Liferay built-in roles: Administrator, Power User, Site Member, User.
# Can be overridden per-deployment via config.user_role_map.
_DRUPAL_ROLE_MAP: dict[str, str] = {
    "administrator":  "Administrator",
    "editor":         "Content Reviewer",
    "content_editor": "Content Reviewer",
    "reviewer":       "Content Reviewer",
    "author":         "Power User",
    "content_author": "Power User",
    "publisher":      "Power User",
    "webmaster":      "Power User",
    # "authenticated" and "anonymous" are not migrated — they are Liferay defaults.
}


# ---------------------------------------------------------------------------
# Locale mapping (Drupal langcode → Liferay locale)
# ---------------------------------------------------------------------------

# Drupal uses short language codes (``en``, ``es``, ``pt-br``); Liferay locale
# keys are full ``language_COUNTRY`` tokens (``en_US``, ``es_ES``, ``pt_BR``).
# This table covers the locales Liferay DXP ships out of the box; unknown
# codes fall through to a best-effort heuristic in ``_drupal_to_liferay_locale``.
_DRUPAL_TO_LIFERAY_LOCALE: dict[str, str] = {
    "en":      "en_US",
    "en-gb":   "en_GB",
    "en-us":   "en_US",
    "es":      "es_ES",
    "es-es":   "es_ES",
    "es-mx":   "es_ES",
    "ca":      "ca_ES",
    "eu":      "eu_ES",
    "gl":      "gl_ES",
    "fr":      "fr_FR",
    "fr-ca":   "fr_FR",
    "de":      "de_DE",
    "it":      "it_IT",
    "pt":      "pt_BR",
    "pt-br":   "pt_BR",
    "pt-pt":   "pt_PT",
    "nl":      "nl_NL",
    "pl":      "pl_PL",
    "ru":      "ru_RU",
    "ja":      "ja_JP",
    "ko":      "ko_KR",
    "zh-hans": "zh_CN",
    "zh-hant": "zh_TW",
    "ar":      "ar_SA",
    "hi":      "hi_IN",
    "fi":      "fi_FI",
    "sv":      "sv_SE",
    "nb":      "nb_NO",
    "da":      "da_DK",
    "cs":      "cs_CZ",
    "hu":      "hu_HU",
    "tr":      "tr_TR",
    "uk":      "uk_UA",
}


def _drupal_to_liferay_locale(langcode: str) -> str:
    """Translate a Drupal langcode (``"es"``, ``"pt-br"``) to a Liferay locale.

    Lookups are case-insensitive and tolerate either ``-`` or ``_`` as
    separator. Unknown codes are echoed back as ``ll_CC`` (lowercase language,
    uppercase country) so callers always receive a syntactically valid Liferay
    locale token. A bare unknown ``"xx"`` is returned as ``"xx_XX"`` — Liferay
    will reject it later, but we never silently drop translation data.
    """
    if not langcode:
        return ""
    norm = langcode.strip().lower().replace("_", "-")
    mapped = _DRUPAL_TO_LIFERAY_LOCALE.get(norm)
    if mapped:
        return mapped
    parts = norm.split("-", 1)
    if len(parts) == 2:
        lang, country = parts
        return f"{lang}_{country.upper()}"
    return f"{norm}_{norm.upper()}"


def _build_label_i18n(
    default_value: str,
    translations: dict[str, dict[str, "Any"]] | None,
    attr_key: str,
    default_locale: str = "en_US",
) -> dict[str, str]:
    """Assemble a Liferay locale map for a single label-bearing attribute.

    The default locale always wins for ``default_locale`` — even when a
    translation exists for the source's default langcode, the upstream
    extractor is the source of truth for the canonical value.

    Parameters
    ----------
    default_value:
        The label as extracted from the source's primary attributes.
    translations:
        ``entity["_translations"]`` as attached by the connector — a dict of
        ``{drupal_langcode: translated_attrs}``. ``None`` or empty maps yield
        a single-locale result.
    attr_key:
        The key inside each ``translated_attrs`` dict that holds this label
        (e.g. ``"name"`` for content types, ``"label"`` for fields).
    default_locale:
        Liferay locale used for ``default_value``. Defaults to ``"en_US"``.
    """
    out: dict[str, str] = {default_locale: default_value}
    if not translations:
        return out
    for langcode, t_attrs in translations.items():
        if not isinstance(t_attrs, dict):
            continue
        translated = t_attrs.get(attr_key)
        if not translated or not isinstance(translated, str):
            continue
        liferay_locale = _drupal_to_liferay_locale(langcode)
        if not liferay_locale or liferay_locale == default_locale:
            continue
        out[liferay_locale] = translated
    return out


class DefaultFieldMapper(FieldMapper):
    """Concrete field mapper for all standard Drupal entity types.

    Parameters
    ----------
    config:
        Runtime settings — used to resolve relative file URLs
        (``drupal_base_url``) and to authenticate file downloads
        (``drupal_user`` / ``drupal_password``).
    state:
        Open migration state database — used to resolve Drupal UUIDs to
        previously-migrated Liferay IDs (taxonomy categories, documents, users).

    Configuration extras (read from ``config`` YAML extras when present)
    --------------------------------------------------------------------
    object_types:
        List of entity_type keys (e.g. ``["node__event"]``) that should be
        mapped as Liferay Object Entries rather than Structured Content.
        Defaults to an empty list (everything maps as Structured Content).
    content_structure_ids:
        Dict mapping bundle names to their Liferay ``contentStructureId``
        (e.g. ``{"article": 12345}``).  The mapper will warn and omit the
        field when the bundle is not found — the target connector should
        discover the ID separately.
    """

    def __init__(
        self,
        config: MigrationConfig,
        state: MigrationState,
        target: Any | None = None,
    ) -> None:
        self._config = config
        self._state = state
        # Optional target connector. When present (typical for ``run``),
        # the mapper falls back to ``target.resolve_id_by_erc`` for
        # references that aren't pinned in config and aren't in the
        # state DB — most importantly, DDM Structure IDs created
        # out-of-band by a Site Initializer. In tests and code paths
        # where no live target is available the connector is left as
        # ``None`` and the mapper degrades gracefully (the legacy
        # behaviour: emit a warning and omit the field).
        self._target = target

        # Pull optional extras from config attributes if they exist, so callers
        # can subclass MigrationConfig or just monkey-patch these attributes.
        self._object_types: set[str] = set(
            getattr(config, "object_types", None) or []
        )
        # Use dict() to copy: we mutate this map at runtime when we
        # resolve DDM IDs via the target connector and we don't want
        # to leak that into the shared config object.
        self._content_structure_ids: dict[str, int] = dict(
            getattr(config, "content_structure_ids", None) or {}
        )

    # ------------------------------------------------------------------
    # FieldMapper interface
    # ------------------------------------------------------------------

    def map(
        self,
        source_entity: dict[str, Any],
        entity_type: str,
    ) -> dict[str, Any]:
        """Dispatch to the appropriate private mapper based on *entity_type*.

        Parameters
        ----------
        source_entity:
            Raw JSON:API resource dict as yielded by ``DrupalSourceConnector``.
        entity_type:
            Connector-format entity type key (double-underscore, e.g.
            ``"node__article"``, ``"taxonomy_term"``, ``"user"``).

        Returns
        -------
        dict[str, Any]
            Liferay API-ready payload.  Always contains
            ``externalReferenceCode``.

        Raises
        ------
        ValueError
            When *entity_type* is completely unrecognised.
        """
        if entity_type == "object_definition":
            return self._map_object_definition(source_entity)

        if entity_type == "ddm_structure":
            return self._map_ddm_structure(source_entity)

        if entity_type == "taxonomy_vocabulary":
            return self._map_taxonomy_vocabulary(source_entity)

        if entity_type == "taxonomy_term" or entity_type.startswith("taxonomy_term__"):
            return self._map_taxonomy_term(source_entity)

        if entity_type == "user":
            return self._map_user(source_entity)

        if entity_type == "file":
            return self._map_file(source_entity)

        if entity_type in ("media__image", "media__document"):
            return self._map_media(source_entity)

        if entity_type.startswith("node__"):
            bundle = entity_type[len("node__"):]
            return self._map_node(source_entity, entity_type, bundle)

        if entity_type == "menu_link_content__menu_link_content":
            return self._map_menu_link(source_entity)

        raise ValueError(
            f"DefaultFieldMapper: unrecognised entity_type '{entity_type}'"
        )

    # ------------------------------------------------------------------
    # Object Definition  (data-centric content types → Liferay Objects)
    # ------------------------------------------------------------------

    def _map_object_definition(self, entity: dict[str, Any]) -> dict[str, Any]:
        """Map a Drupal content type to a Liferay Object Definition payload.

        Targets the Object Admin REST API::

            POST /o/object-admin/v1.0/object-definitions

        Drupal field types are translated using ``_DRUPAL_TO_OBJECT_FIELD``.
        The resulting Object Definition must be published before entries can be
        created (see :class:`~connectors.liferay.LiferayTargetConnector`).

        Output shape::

            {
                "externalReferenceCode": "drupal-object-{bundle}",
                "label": {"en_US": "..."},
                "name": "...",           # PascalCase, no spaces
                "pluralLabel": {"en_US": "..."},
                "panelCategoryKey": "control_panel.objects",
                "scope": "site",
                "portlet": false,
                "objectFields": [...]
            }
        """
        attrs: dict[str, Any] = entity.get("attributes", {})
        machine_name: str = attrs.get("drupal_internal__type", "")
        label: str = attrs.get("name", machine_name)
        fields: list[dict[str, Any]] = attrs.get("_fields", [])
        ct_translations: dict[str, dict[str, Any]] = entity.get("_translations", {})

        # Derive plural label heuristically. Liferay does not require
        # translated plural forms — pluralisation rules vary per locale and
        # there is no Drupal source for a translated plural — so we only
        # localise the singular and reuse the translated singular for
        # non-default plural locales.
        plural_label = _pluralise(label)
        label_i18n = _build_label_i18n(label, ct_translations, "name")
        plural_label_i18n: dict[str, str] = {"en_US": plural_label}
        for locale, translated_singular in label_i18n.items():
            if locale == "en_US":
                continue
            plural_label_i18n[locale] = translated_singular

        # Build objectFields list
        object_fields: list[dict[str, Any]] = []
        for f in fields:
            drupal_type = f.get("field_type", "string")
            business_type, db_type, needs_time_storage, lang_eligible = (
                _DRUPAL_TO_OBJECT_FIELD.get(drupal_type, ("Text", "String", False, True))
            )
            if drupal_type not in _DRUPAL_TO_OBJECT_FIELD:
                logger.warning(
                    "object_definition %s: unknown field type %r for field %r — "
                    "defaulting to Text/String",
                    machine_name,
                    drupal_type,
                    f.get("field_name"),
                )

            field_name = _field_name_to_camel(f["field_name"])
            field_label = f.get("label", field_name)
            field_translations: dict[str, dict[str, Any]] = f.get("_translations", {})
            obj_field: dict[str, Any] = {
                "businessType": business_type,
                "DBType": db_type,
                "indexed": True,
                "indexedAsKeyword": False,
                "label": _build_label_i18n(field_label, field_translations, "label"),
                "name": field_name,
                "required": f.get("required", False),
                "system": False,
            }

            # indexedLanguageId is only valid for String/Clob DBTypes
            if lang_eligible:
                obj_field["indexedLanguageId"] = "en_US"

            # DateTime/Date fields require the timeStorage setting
            if needs_time_storage:
                obj_field["objectFieldSettings"] = [
                    {"name": "timeStorage", "value": "convertToUTC"}
                ]

            object_fields.append(obj_field)

        # Object name must be PascalCase with no spaces or special chars
        safe_name = re.sub(r"[^A-Za-z0-9]", " ", label).title().replace(" ", "")
        if not safe_name:
            safe_name = machine_name.replace("_", " ").title().replace(" ", "")

        return {
            "externalReferenceCode": f"drupal-object-{machine_name}",
            "label": label_i18n,
            "name": safe_name,
            "pluralLabel": plural_label_i18n,
            "panelCategoryKey": "control_panel.objects",
            "portlet": False,
            "scope": "site",
            "objectFields": object_fields,
        }

    # ------------------------------------------------------------------
    # DDM Structure  (editorial content types → Web Content Structures)
    # ------------------------------------------------------------------

    def _map_ddm_structure(self, entity: dict[str, Any]) -> dict[str, Any]:
        """Map a Drupal content type to a Liferay DDM Structure payload.

        Targets the Batch Engine::

            POST /o/headless-batch-engine/v1.0/import-task/
                 com.liferay.dynamic.data.mapping.model.DDMStructure

        Drupal field types are translated using ``_DRUPAL_TO_DDM_FIELD``.

        Output shape::

            {
                "externalReferenceCode": "drupal-ddm-{bundle}",
                "_target_type": "ddm_structure",
                "_machine_name": "{bundle}",
                "name": {"en_US": "..."},
                "definition": "<JSON string of DDM field defs>"
            }
        """
        attrs: dict[str, Any] = entity.get("attributes", {})
        machine_name: str = attrs.get("drupal_internal__type", "")
        label: str = attrs.get("name", machine_name)
        fields: list[dict[str, Any]] = attrs.get("_fields", [])
        ct_translations: dict[str, dict[str, Any]] = entity.get("_translations", {})

        # Build the contentStructureFields array (Liferay 2026.Q1 ContentStructure API).
        # Each entry maps to a ContentStructureField with dataType, name, label,
        # and inputControl hint.
        _DDM_TYPE_TO_INPUT_CONTROL: dict[str, str] = {
            "text":             "text",
            "text_long":        "text_area",
            "text_with_summary": "text_area",
            "string":           "text",
            "string_long":      "text_area",
            "integer":          "text",
            "decimal":          "text",
            "float":            "text",
            "boolean":          "checkbox",
            "datetime":         "text",
            "image":            "text",
            "file":             "text",
            "entity_reference": "text",
        }
        content_fields: list[dict[str, Any]] = []
        for f in fields:
            drupal_type = f.get("field_type", "string")
            if drupal_type not in _DDM_TYPE_TO_INPUT_CONTROL:
                logger.warning(
                    "ddm_structure %s: unknown field type %r for field %r — "
                    "defaulting to 'text'",
                    machine_name,
                    drupal_type,
                    f.get("field_name"),
                )
            field_label = f.get("label", f["field_name"])
            field_translations: dict[str, dict[str, Any]] = f.get("_translations", {})
            content_field: dict[str, Any] = {
                "dataType": "string",
                "name": f["field_name"],
                "label": _build_label_i18n(field_label, field_translations, "label"),
                "inputControl": _DDM_TYPE_TO_INPUT_CONTROL.get(drupal_type, "text"),
            }
            content_fields.append(content_field)

        return {
            "externalReferenceCode": f"drupal-ddm-{machine_name}",
            "_target_type": "ddm_structure",
            "_machine_name": machine_name,
            "name": _build_label_i18n(label, ct_translations, "name"),
            "contentStructureFields": content_fields,
        }

    # ------------------------------------------------------------------
    # Taxonomy Vocabulary
    # ------------------------------------------------------------------

    def _map_taxonomy_vocabulary(self, entity: dict[str, Any]) -> dict[str, Any]:
        """Map a ``taxonomy_vocabulary--taxonomy_vocabulary`` resource.

        Output shape::

            {
                "externalReferenceCode": "drupal-vocab-{uuid}",
                "name": "...",
                "description": "...",
                "name_i18n": {"es": "...", "fr": "..."},        # optional
                "description_i18n": {"es": "...", "fr": "..."}  # optional
            }
        """
        uuid: str = entity.get("id", "")
        attrs: dict[str, Any] = entity.get("attributes", {})

        name: str = attrs.get("name", "") or ""
        if not name:
            logger.warning(
                "taxonomy_vocabulary %s: missing attributes.name", uuid
            )

        # description may be a rich-text object or a plain string.
        raw_desc = attrs.get("description")
        description: str = _extract_text_value(raw_desc) if raw_desc is not None else ""

        result: dict[str, Any] = {
            "externalReferenceCode": f"drupal-vocab-{uuid}",
            "name": name,
            "description": description,
        }

        translations: dict[str, dict[str, Any]] = entity.get("_translations", {})
        if translations:
            name_i18n: dict[str, str] = {}
            desc_i18n: dict[str, str] = {}
            for lang, t_attrs in translations.items():
                t_name = t_attrs.get("name", "") or ""
                if t_name:
                    name_i18n[lang] = t_name
                raw_t_desc = t_attrs.get("description")
                t_desc = _extract_text_value(raw_t_desc) if raw_t_desc is not None else ""
                if t_desc:
                    desc_i18n[lang] = t_desc
            if name_i18n:
                result["name_i18n"] = name_i18n
            if desc_i18n:
                result["description_i18n"] = desc_i18n

        return result

    # ------------------------------------------------------------------
    # Taxonomy Term
    # ------------------------------------------------------------------

    def _map_taxonomy_term(self, entity: dict[str, Any]) -> dict[str, Any]:
        """Map a ``taxonomy_term--{vocab}`` resource.

        Resolves:
        * ``vocabularyId``  — looked up from the state id_map via the vocab UUID
          stored in ``relationships.vid.data.id``.
        * ``parentId``      — looked up from the state id_map when parent is not
          the ``"virtual"`` sentinel.

        Output shape::

            {
                "externalReferenceCode": "drupal-term-{uuid}",
                "name": "...",
                "description": "...",
                "vocabularyId": <int or absent>,
                "parentId": <int or absent>
            }
        """
        uuid: str = entity.get("id", "")
        attrs: dict[str, Any] = entity.get("attributes", {})
        relationships: dict[str, Any] = entity.get("relationships", {})

        name: str = attrs.get("name", "") or ""
        if not name:
            logger.warning("taxonomy_term %s: missing attributes.name", uuid)

        raw_desc = attrs.get("description")
        description: str = ""
        if isinstance(raw_desc, dict):
            description = raw_desc.get("processed") or raw_desc.get("value") or ""
        elif isinstance(raw_desc, str):
            description = raw_desc

        result: dict[str, Any] = {
            "externalReferenceCode": f"drupal-term-{uuid}",
            "name": name,
            "description": description,
        }

        # i18n fields from translated variants attached by the source connector.
        translations: dict[str, dict[str, Any]] = entity.get("_translations", {})
        if translations:
            name_i18n: dict[str, str] = {}
            desc_i18n: dict[str, str] = {}
            for lang, t_attrs in translations.items():
                t_name = t_attrs.get("name", "") or ""
                if t_name:
                    name_i18n[lang] = t_name
                raw_t_desc = t_attrs.get("description")
                if isinstance(raw_t_desc, dict):
                    t_desc = raw_t_desc.get("processed") or raw_t_desc.get("value") or ""
                elif isinstance(raw_t_desc, str):
                    t_desc = raw_t_desc
                else:
                    t_desc = ""
                if t_desc:
                    desc_i18n[lang] = t_desc
            if name_i18n:
                result["name_i18n"] = name_i18n
            if desc_i18n:
                result["description_i18n"] = desc_i18n

        # vocabularyId: resolve from the "vid" relationship.
        vid_rel = relationships.get("vid", {})
        vid_data = vid_rel.get("data")
        vocab_uuid: str | None = None
        if isinstance(vid_data, dict):
            vocab_uuid = vid_data.get("id")
        elif isinstance(vid_data, list) and vid_data:
            vocab_uuid = vid_data[0].get("id") if isinstance(vid_data[0], dict) else None

        if vocab_uuid:
            vocab_id = self._resolve_id("taxonomy_vocabulary", vocab_uuid)
            if vocab_id is not None:
                result["vocabularyId"] = int(vocab_id)
            else:
                logger.warning(
                    "taxonomy_term %s: cannot resolve vocabularyId for vocab UUID %s "
                    "(vocabulary may not have been migrated yet)",
                    uuid,
                    vocab_uuid,
                )
        else:
            logger.warning(
                "taxonomy_term %s: no vid relationship found — vocabularyId omitted",
                uuid,
            )

        # parentId: check relationships.parent.data[0].id.
        parent_rel = relationships.get("parent", {})
        parent_data = parent_rel.get("data")
        parent_ref: dict[str, Any] | None = None
        if isinstance(parent_data, list) and parent_data:
            parent_ref = parent_data[0] if isinstance(parent_data[0], dict) else None
        elif isinstance(parent_data, dict):
            parent_ref = parent_data

        if parent_ref:
            parent_uuid = parent_ref.get("id", "")
            if parent_uuid and parent_uuid != "virtual":
                parent_id = self._resolve_id("taxonomy_term", parent_uuid)
                if parent_id is not None:
                    result["parentId"] = int(parent_id)
                else:
                    logger.warning(
                        "taxonomy_term %s: cannot resolve parentId for parent UUID %s "
                        "(parent term may not have been migrated yet)",
                        uuid,
                        parent_uuid,
                    )

        return result

    # ------------------------------------------------------------------
    # User
    # ------------------------------------------------------------------

    def _map_user(self, entity: dict[str, Any]) -> dict[str, Any]:
        """Map a ``user--user`` resource.

        A temporary password ``Migrated@{uuid[:8]}`` is set — Liferay will
        require the user to reset it on first login if the portal is configured
        with the "Password Reset on First Login" policy.

        Role machine names resolved by the source connector (``_role_names``)
        are translated to Liferay role names via ``_DRUPAL_ROLE_MAP`` (or the
        ``config.user_role_map`` override) and stored under ``_roles``.

        Output shape::

            {
                "externalReferenceCode": "drupal-user-{uuid}",
                "givenName": "...",
                "familyName": "...",
                "emailAddress": "...",
                "alternateName": "...",
                "password": "Migrated@{uuid[:8]}",
                "_roles": ["Administrator", "Power User"]  # optional
            }
        """
        uuid: str = entity.get("id", "")
        attrs: dict[str, Any] = entity.get("attributes", {})

        email: str = attrs.get("mail", "") or ""
        if not email:
            logger.warning("user %s: missing attributes.mail", uuid)

        username: str = attrs.get("name", "") or ""

        # Prefer explicit field_first_name / field_last_name if present;
        # fall back to splitting display_name.
        given_name: str = attrs.get("field_first_name", "") or ""
        family_name: str = attrs.get("field_last_name", "") or ""

        if not given_name:
            # Try display_name split as fallback.
            display_name: str = attrs.get("display_name", "") or username
            parts = display_name.strip().split(" ", 1)
            given_name = parts[0] if parts else ""
            family_name = parts[1] if len(parts) > 1 else family_name

        # Liferay requires a non-empty familyName.  When the source has only a
        # single-word name (common for machine-generated sandbox users), copy
        # the given name so the API call succeeds.
        if not family_name:
            family_name = given_name

        result: dict[str, Any] = {
            "externalReferenceCode": f"drupal-user-{uuid}",
            "givenName": given_name,
            "familyName": family_name,
            "emailAddress": email,
            "alternateName": username,
            "password": f"Migrated@{uuid[:8]}",
        }

        # Map Drupal role machine names to Liferay role names.
        # The source connector attaches resolved machine names under _role_names.
        drupal_role_names: list[str] = entity.get("_role_names", [])
        if drupal_role_names:
            # Merge built-in map with per-deployment config overrides.
            config_role_map: dict[str, str] = (
                getattr(self._config, "user_role_map", None) or {}
            )
            combined_map = {**_DRUPAL_ROLE_MAP, **config_role_map}
            liferay_roles: list[str] = []
            for drupal_role in drupal_role_names:
                # Skip Drupal built-in pseudo-roles that have no Liferay equivalent.
                if drupal_role in ("authenticated", "anonymous"):
                    continue
                liferay_role = combined_map.get(drupal_role)
                if liferay_role:
                    liferay_roles.append(liferay_role)
                else:
                    logger.warning(
                        "user %s: Drupal role %r has no Liferay mapping "
                        "— add it to config.user_role_map to suppress this warning",
                        uuid,
                        drupal_role,
                    )
            if liferay_roles:
                result["_roles"] = liferay_roles

        return result

    # ------------------------------------------------------------------
    # File
    # ------------------------------------------------------------------

    def _map_file(self, entity: dict[str, Any]) -> dict[str, Any]:
        """Map a ``file--file`` resource.

        Fetches file bytes inline so the target connector has everything it
        needs to issue a multipart upload without a second HTTP call.

        Output shape::

            {
                "externalReferenceCode": "drupal-file-{uuid}",
                "title": "filename.jpg",
                "description": "...",          # optional
                "_filename": "filename.jpg",
                "_file_url": "https://drupal.example.com/sites/default/...",
                "_file_bytes": b"...",         # None on download failure
                "_folder_path": "images/2024"  # optional, derived from URI
            }
        """
        uuid: str = entity.get("id", "")
        attrs: dict[str, Any] = entity.get("attributes", {})

        filename: str = attrs.get("filename", "") or f"file-{uuid}"
        uri_obj = attrs.get("uri") or {}
        uri_url: str = ""
        uri_value: str = ""
        if isinstance(uri_obj, dict):
            uri_url = uri_obj.get("url", "") or ""
            uri_value = uri_obj.get("value", "") or ""
        elif isinstance(uri_obj, str):
            uri_url = uri_obj

        # Build absolute URL.
        file_url: str = _make_absolute_url(uri_url, self._config.drupal_base_url)

        # Extract subfolder path from the Drupal URI (public://subdir/file.jpg).
        folder_path: str = _extract_folder_path(uri_value)

        # Fetch bytes inline.
        file_bytes: bytes | None = None
        if file_url:
            try:
                file_bytes = self._fetch_file_bytes(file_url)
            except RuntimeError as exc:
                logger.warning(
                    "file %s: could not download binary (%s) — _file_bytes will be None",
                    uuid,
                    exc,
                )
        else:
            logger.warning(
                "file %s: no uri.url found — cannot download binary", uuid
            )

        result: dict[str, Any] = {
            "externalReferenceCode": f"drupal-file-{uuid}",
            "title": filename,
            "_filename": filename,
            "_file_url": file_url,
            "_file_bytes": file_bytes,
        }
        if folder_path:
            result["_folder_path"] = folder_path

        # Description (less common on bare file entities, but possible).
        description: str = attrs.get("description", "") or ""
        if description:
            result["description"] = description

        return result

    # ------------------------------------------------------------------
    # Media
    # ------------------------------------------------------------------

    def _map_media(self, entity: dict[str, Any]) -> dict[str, Any]:
        """Map a ``media--image`` or ``media--document`` resource.

        The connector attaches the resolved ``file--file`` entity under
        ``_resolved_file``.  This method mirrors ``_map_file`` but sources
        filename / URI from that resolved sub-entity when available.

        Alt text and description are extracted from ``field_media_image`` (for
        images) and ``attributes.name`` / ``attributes.field_media_description``
        (for documents).

        Output shape::

            {
                "externalReferenceCode": "drupal-media-{uuid}",
                "title": "...",
                "description": "...",         # optional — alt text or field value
                "_filename": "...",
                "_file_url": "...",
                "_file_bytes": b"...",
                "_folder_path": "images/2024" # optional, derived from URI
            }
        """
        uuid: str = entity.get("id", "")

        # Prefer attributes from the resolved file entity.
        resolved_file: dict[str, Any] = entity.get("_resolved_file") or {}
        file_attrs: dict[str, Any] = resolved_file.get("attributes", {}) or {}

        # Fall back to top-level entity attributes if resolved file is absent.
        entity_attrs: dict[str, Any] = entity.get("attributes", {})

        filename: str = (
            file_attrs.get("filename")
            or entity_attrs.get("filename")
            or entity_attrs.get("name")
            or f"media-{uuid}"
        )

        uri_obj = file_attrs.get("uri") or entity_attrs.get("uri") or {}
        uri_url: str = ""
        uri_value: str = ""
        if isinstance(uri_obj, dict):
            uri_url = uri_obj.get("url", "") or ""
            uri_value = uri_obj.get("value", "") or ""
        elif isinstance(uri_obj, str):
            uri_url = uri_obj

        file_url: str = _make_absolute_url(uri_url, self._config.drupal_base_url)

        # Extract subfolder from URI (public://subdir/…).
        folder_path: str = _extract_folder_path(uri_value)

        # Alt text: stored on the field_media_image relationship value in Drupal.
        # The source connector side-loads it; if present it lives in
        # entity_attrs["field_media_image"]["alt"] or similar.
        alt_text: str = ""
        fmi = entity_attrs.get("field_media_image") or {}
        if isinstance(fmi, dict):
            alt_text = fmi.get("alt", "") or fmi.get("title", "") or ""

        # Description: explicit field or fall back to alt text.
        description: str = (
            entity_attrs.get("field_media_description", "")
            or entity_attrs.get("description", "")
            or alt_text
            or ""
        )
        if isinstance(description, dict):
            description = description.get("processed") or description.get("value") or ""

        file_bytes: bytes | None = None
        if file_url:
            try:
                file_bytes = self._fetch_file_bytes(file_url)
            except RuntimeError as exc:
                logger.warning(
                    "media %s: could not download binary (%s) — _file_bytes will be None",
                    uuid,
                    exc,
                )
        else:
            logger.warning(
                "media %s: no uri.url found — cannot download binary", uuid
            )

        result: dict[str, Any] = {
            "externalReferenceCode": f"drupal-media-{uuid}",
            "title": entity_attrs.get("name", "") or filename,
            "_filename": filename,
            "_file_url": file_url,
            "_file_bytes": file_bytes,
        }
        if folder_path:
            result["_folder_path"] = folder_path
        if description:
            result["description"] = description

        return result

    # ------------------------------------------------------------------
    # Node (dispatcher)
    # ------------------------------------------------------------------

    def _map_node(
        self,
        entity: dict[str, Any],
        entity_type: str,
        bundle: str,
    ) -> dict[str, Any]:
        """Route a node to either Structured Content or Object mapper."""
        if entity_type in self._object_types:
            return self._map_node_as_object(entity, bundle)
        return self._map_node_as_structured_content(entity, bundle)

    # ------------------------------------------------------------------
    # Node → Structured Content (Web Content Article)
    # ------------------------------------------------------------------

    def _map_node_as_structured_content(
        self,
        entity: dict[str, Any],
        bundle: str,
    ) -> dict[str, Any]:
        """Map a node to a Liferay Structured Content (Web Content Article).

        Output shape::

            {
                "externalReferenceCode": "drupal-node-{uuid}",
                "title": "...",
                "contentStructureId": <int, if known>,
                "contentFields": [...],
                "taxonomyCategoryIds": [...],
                "keywords": [...],
                "datePublished": "...",
                "friendlyUrlPath": "..."
            }

        ``contentFields`` is built from every ``field_*`` attribute on the node
        (plus the ``body`` field).  Taxonomy entity-reference relationships are
        resolved into ``taxonomyCategoryIds`` rather than content fields.
        """
        uuid: str = entity.get("id", "")
        attrs: dict[str, Any] = entity.get("attributes", {})
        relationships: dict[str, Any] = entity.get("relationships", {})

        title: str = attrs.get("title", "") or f"node-{uuid}"

        result: dict[str, Any] = {
            "externalReferenceCode": f"drupal-node-{uuid}",
            "title": title,
        }

        # contentStructureId — look up by bundle name.
        # Resolution order:
        #   1. Explicit ``content_structure_ids`` in config.yaml — wins
        #      always, lets the operator pin a specific DDM ID.
        #   2. State DB — populated when this pipeline migrated the
        #      structure itself (rare on 2026.Q1.1 LTS where DDMs come
        #      from a Site Initializer).
        #   3. Target connector ``resolve_id_by_erc`` — the SI path.
        #      The connector hits Liferay's headless API to look the
        #      structure up by ERC ``drupal-ddm-{bundle}``. We cache
        #      hits in ``_content_structure_ids`` so subsequent nodes
        #      of the same bundle don't re-query.
        structure_id: int | None = self._content_structure_ids.get(bundle)
        erc = f"drupal-ddm-{bundle}"
        if structure_id is None:
            state_id = self._state.get_target_id_by_erc("ddm_structure", erc)
            if state_id is not None:
                try:
                    structure_id = int(state_id)
                    self._content_structure_ids[bundle] = structure_id
                except (ValueError, TypeError):
                    pass
        if structure_id is None and self._target is not None:
            try:
                target_id = self._target.resolve_id_by_erc(
                    "ddm_structure", erc
                )
            except Exception as exc:  # noqa: BLE001
                # The connector may have its own retry / fallback logic
                # that ultimately raises; treat the lookup as a miss
                # rather than failing the whole map() call.
                logger.debug(
                    "Target connector failed to resolve DDM ERC %r: %s",
                    erc,
                    exc,
                )
                target_id = None
            if target_id is not None:
                try:
                    structure_id = int(target_id)
                    self._content_structure_ids[bundle] = structure_id
                except (ValueError, TypeError):
                    pass
        if structure_id is not None:
            result["contentStructureId"] = structure_id
        else:
            logger.warning(
                "node %s (bundle=%s): contentStructureId not found in config, "
                "state DB or target Liferay — field omitted (the load step will "
                "reject this node). Pin it under ``content_structure_ids:`` in "
                "config.yaml or ensure the Site Initializer has registered "
                "ERC %r before re-running.",
                uuid,
                bundle,
                erc,
            )

        # datePublished — use created timestamp.
        created: str = attrs.get("created", "") or ""
        if created:
            result["datePublished"] = created

        # friendlyUrlPath — strip leading /.
        path_obj = attrs.get("path") or {}
        alias: str = ""
        if isinstance(path_obj, dict):
            alias = path_obj.get("alias", "") or ""
        if alias.startswith("/"):
            alias = alias[1:]
        if alias:
            result["friendlyUrlPath"] = alias

        # Author: the _author key is attached by the source connector when the
        # uid relationship is side-loaded.  Resolve to a Liferay user ID.
        author_entity: dict[str, Any] = entity.get("_author") or {}
        if author_entity:
            author_uuid = author_entity.get("id", "")
            if author_uuid:
                author_id = self._resolve_id("user", author_uuid)
                if author_id is not None:
                    result["_author_liferay_id"] = int(author_id)
                else:
                    logger.debug(
                        "node %s: author UUID %s not yet in user id_map — skipping",
                        uuid, author_uuid,
                    )

        # i18n title (and body/description) from translated variants.
        translations: dict[str, dict[str, Any]] = entity.get("_translations", {})
        if translations:
            title_i18n: dict[str, str] = {}
            for lang, t_attrs in translations.items():
                t_title = t_attrs.get("title", "") or ""
                if t_title:
                    title_i18n[lang] = t_title
            if title_i18n:
                result["title_i18n"] = title_i18n

        # --- Build contentFields and taxonomyCategoryIds ---
        content_fields: list[dict[str, Any]] = []
        taxonomy_category_ids: list[int] = []
        keywords: list[str] = []

        # Handle the body field explicitly (text_with_summary).
        body = attrs.get("body")
        if body is not None:
            body_html = _extract_html_value(body)
            if body_html:
                content_fields.append(
                    _make_content_field("body", {"data": body_html})
                )
            # Summary as a separate field if present.
            if isinstance(body, dict) and body.get("summary"):
                content_fields.append(
                    _make_content_field("summary", {"data": body.get("summary", "")})
                )

        # All field_* attributes.
        for field_name, field_value in attrs.items():
            if not field_name.startswith("field_"):
                continue
            if field_value is None:
                continue

            cf_value = self._map_attribute_to_content_field_value(
                field_name, field_value
            )
            if cf_value is not None:
                content_fields.append(_make_content_field(field_name, cf_value))

        # Relationships → taxonomyCategoryIds or content-field image references.
        for rel_name, rel_obj in relationships.items():
            if not rel_name.startswith("field_") and rel_name not in ("uid",):
                continue
            if rel_name == "uid":
                continue  # already handled as author above
            rel_data = rel_obj.get("data") if isinstance(rel_obj, dict) else None
            if rel_data is None:
                continue

            items = rel_data if isinstance(rel_data, list) else [rel_data]
            for item in items:
                if not isinstance(item, dict):
                    continue
                # item["type"] is in JSON:API format: "taxonomy_term--tags",
                # "media--image", "file--file", etc.
                item_type: str = item.get("type", "")
                item_uuid: str = item.get("id", "")

                if item_type.startswith("taxonomy_term"):
                    # Resolve vocabulary-specific type: try generic key first,
                    # then the vocab-specific variant.
                    cat_id = self._resolve_id("taxonomy_term", item_uuid)
                    if cat_id is None:
                        # Try vocab-specific key: taxonomy_term--{vocab}
                        vocab_bundle = item_type.replace("--", "__")
                        cat_id = self._resolve_id(vocab_bundle, item_uuid)
                    if cat_id is not None:
                        taxonomy_category_ids.append(int(cat_id))
                    else:
                        logger.warning(
                            "node %s: unresolved taxonomy_term UUID %s "
                            "for relationship '%s'",
                            uuid,
                            item_uuid,
                            rel_name,
                        )
                elif item_type.startswith("file") or item_type.startswith("media"):
                    # Resolve file/media reference. The id_map is keyed by
                    # connector format ("file", "media__image", "media__document").
                    connector_key = item_type.replace("--", "__")
                    doc_id = (
                        self._resolve_id(connector_key, item_uuid)
                        or self._resolve_id("file", item_uuid)
                        or self._resolve_id("media__image", item_uuid)
                        or self._resolve_id("media__document", item_uuid)
                    )
                    if doc_id is not None:
                        content_fields.append(
                            _make_content_field(
                                rel_name, {"image": {"id": int(doc_id)}}
                            )
                        )
                    else:
                        logger.warning(
                            "node %s: unresolved file/media UUID %s "
                            "for relationship '%s'",
                            uuid,
                            item_uuid,
                            rel_name,
                        )

        if content_fields:
            result["contentFields"] = content_fields
        if taxonomy_category_ids:
            result["taxonomyCategoryIds"] = taxonomy_category_ids
        if keywords:
            result["keywords"] = keywords

        return result

    def _map_attribute_to_content_field_value(
        self,
        field_name: str,
        value: Any,
    ) -> dict[str, Any] | None:
        """Convert a single Drupal attribute value to a ``contentFieldValue`` dict.

        Returns ``None`` when the field should be skipped (e.g. null, empty,
        or already handled elsewhere).
        """
        if value is None:
            return None

        # Rich text / body-style objects.
        if isinstance(value, dict):
            # text / text_long / text_with_summary → use processed HTML.
            if "processed" in value or "value" in value:
                html = _extract_html_value(value)
                return {"data": html} if html else None

            # Link field → { "uri": "...", "title": "...", "options": {} }
            if "uri" in value:
                uri = value.get("uri", "") or ""
                return {"data": uri} if uri else None

            # Date range → only map the start value.
            if "value" in value and "end_value" in value:
                return {"data": str(value["value"])} if value.get("value") else None

            # Unknown object — skip with warning.
            logger.warning(
                "field '%s': unrecognised dict shape %s — skipping",
                field_name,
                list(value.keys()),
            )
            return None

        # Boolean.
        if isinstance(value, bool):
            return {"data": "true" if value else "false"}

        # Numeric.
        if isinstance(value, (int, float)):
            return {"data": str(value)}

        # String — plain text, date, ISO datetime, email, telephone, picklist key.
        if isinstance(value, str):
            return {"data": value} if value else None

        # List of values (multi-value field) — join as comma-separated string.
        if isinstance(value, list):
            parts = [str(v) for v in value if v is not None]
            joined = ", ".join(parts)
            return {"data": joined} if joined else None

        # Unhandled type — skip.
        logger.warning(
            "field '%s': unhandled value type %s — skipping",
            field_name,
            type(value).__name__,
        )
        return None

    # ------------------------------------------------------------------
    # Node → Object Entry
    # ------------------------------------------------------------------

    def _map_node_as_object(
        self,
        entity: dict[str, Any],
        bundle: str,
    ) -> dict[str, Any]:
        """Map a node to a Liferay Object Entry.

        All ``field_*`` attributes are flattened into top-level key:value
        pairs.  The ``_target_type`` and ``_objectName`` control fields guide
        the target connector to the correct API endpoint.

        Output shape::

            {
                "externalReferenceCode": "drupal-node-{uuid}",
                "title": "...",
                "_target_type": "object",
                "_objectName": "{bundle}s",
                "<field_name>": <value>,
                ...
            }
        """
        uuid: str = entity.get("id", "")
        attrs: dict[str, Any] = entity.get("attributes", {})

        result: dict[str, Any] = {
            "externalReferenceCode": f"drupal-node-{uuid}",
            "title": attrs.get("title", "") or f"node-{uuid}",
            "_target_type": "object",
            "_objectName": f"{bundle}s",
        }

        # Author: resolve uid to a Liferay user ID if available.
        author_entity: dict[str, Any] = entity.get("_author") or {}
        if author_entity:
            author_uuid = author_entity.get("id", "")
            if author_uuid:
                author_id = self._resolve_id("user", author_uuid)
                if author_id is not None:
                    result["_author_liferay_id"] = int(author_id)

        # Flatten all field_* attributes.
        for field_name, field_value in attrs.items():
            if not field_name.startswith("field_"):
                continue
            if field_value is None:
                continue

            # Unwrap rich-text objects to their processed/value string.
            if isinstance(field_value, dict):
                if "processed" in field_value or "value" in field_value:
                    flat_val = _extract_html_value(field_value)
                elif "uri" in field_value:
                    flat_val = field_value.get("uri", "")
                elif "value" in field_value and "end_value" in field_value:
                    # Date range — use start value only.
                    flat_val = str(field_value.get("value", ""))
                else:
                    flat_val = str(field_value)
            elif isinstance(field_value, list):
                flat_val = ", ".join(str(v) for v in field_value if v is not None)
            else:
                flat_val = field_value

            result[field_name] = flat_val

        # Taxonomy relationships → r_taxonomy_category_ids for Object Entries.
        relationships: dict[str, Any] = entity.get("relationships", {})
        taxonomy_category_ids: list[int] = []
        for rel_name, rel_obj in relationships.items():
            if not rel_name.startswith("field_"):
                continue
            rel_data = rel_obj.get("data") if isinstance(rel_obj, dict) else None
            if rel_data is None:
                continue
            items = rel_data if isinstance(rel_data, list) else [rel_data]
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_type: str = item.get("type", "")
                item_uuid: str = item.get("id", "")
                if item_type.startswith("taxonomy_term"):
                    cat_id = self._resolve_id("taxonomy_term", item_uuid)
                    if cat_id is not None:
                        taxonomy_category_ids.append(int(cat_id))
        if taxonomy_category_ids:
            result["taxonomyCategoryIds"] = taxonomy_category_ids

        return result

    # ------------------------------------------------------------------
    # Menu Link
    # ------------------------------------------------------------------

    def _map_menu_link(self, entity: dict[str, Any]) -> dict[str, Any]:
        """Map a ``menu_link_content--menu_link_content`` resource.

        Internal URI schemes are normalised:
        * ``internal:/node/42``  → ``/web/guest/node/42``
        * ``entity:node/42``     → ``/web/guest/node/42``
        * External URLs are kept as-is.

        Output shape::

            {
                "externalReferenceCode": "drupal-menu-{uuid}",
                "name": "...",
                "url": "...",
                "_menu_name": "...",
                "_parent_id": "<parent uuid or None>"
            }
        """
        uuid: str = entity.get("id", "")
        attrs: dict[str, Any] = entity.get("attributes", {})
        relationships: dict[str, Any] = entity.get("relationships", {})

        name: str = attrs.get("title", "") or f"menu-link-{uuid}"

        link_obj = attrs.get("link") or {}
        raw_uri: str = ""
        if isinstance(link_obj, dict):
            raw_uri = link_obj.get("uri", "") or ""
        elif isinstance(link_obj, str):
            raw_uri = link_obj

        url = _normalise_menu_uri(raw_uri)

        menu_name: str = attrs.get("menu_name", "") or ""

        # Parent reference — check relationships.parent.data.id.
        parent_id: str | None = None
        parent_rel = relationships.get("parent", {})
        parent_data = parent_rel.get("data") if isinstance(parent_rel, dict) else None
        if isinstance(parent_data, dict):
            pid = parent_data.get("id", "")
            if pid and pid != "virtual" and not pid.startswith("menu_link_content:"):
                parent_id = pid
            elif pid.startswith("menu_link_content:"):
                # Drupal stores parent as "menu_link_content:{uuid}"
                parent_id = pid.split(":", 1)[1]
        elif isinstance(parent_data, list) and parent_data:
            first = parent_data[0]
            if isinstance(first, dict):
                pid = first.get("id", "")
                if pid and pid != "virtual":
                    parent_id = pid.split(":", 1)[-1] if ":" in pid else pid

        # Also check attributes.parent (some Drupal versions store it there).
        if parent_id is None:
            attr_parent: str = attrs.get("parent", "") or ""
            if attr_parent and attr_parent != "":
                if attr_parent.startswith("menu_link_content:"):
                    parent_id = attr_parent.split(":", 1)[1]
                elif attr_parent not in ("", "0"):
                    parent_id = attr_parent

        result: dict[str, Any] = {
            "externalReferenceCode": f"drupal-menu-{uuid}",
            "name": name,
            "url": url,
            "_menu_name": menu_name,
        }
        if parent_id is not None:
            result["_parent_id"] = parent_id

        return result

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _resolve_id(self, entity_type: str, drupal_uuid: str) -> str | None:
        """Look up the Liferay target ID for a Drupal UUID.

        Uses ``state.get_id_map(entity_type)`` which returns
        ``{source_id: target_id}``.  The pipeline stores the raw Drupal UUID
        (from ``entity["id"]``) as ``source_id``, so we match directly.

        Parameters
        ----------
        entity_type:
            Connector-format entity type, e.g. ``"taxonomy_term"``,
            ``"taxonomy_vocabulary"``, ``"file"``.
        drupal_uuid:
            The Drupal UUID to resolve.

        Returns
        -------
        str | None
            Liferay numeric ID as a string, or ``None`` if not yet migrated.
        """
        id_map = self._state.get_id_map(entity_type)
        return id_map.get(drupal_uuid)

    def _fetch_file_bytes(self, url: str) -> bytes:
        """Download a file from Drupal using Basic Auth and return raw bytes.

        Parameters
        ----------
        url:
            Absolute URL of the file to download.

        Returns
        -------
        bytes
            Raw file content.

        Raises
        ------
        RuntimeError
            If the HTTP request fails or returns a non-2xx status.
        """
        try:
            resp = requests.get(
                url,
                auth=(self._config.drupal_user, self._config.drupal_password),
                timeout=120,
            )
            resp.raise_for_status()
        except requests.HTTPError as exc:
            raise RuntimeError(
                f"Failed to download {url}: HTTP {exc.response.status_code}"
            ) from exc
        except requests.RequestException as exc:
            raise RuntimeError(f"Failed to download {url}: {exc}") from exc
        return resp.content


# ---------------------------------------------------------------------------
# Module-level helpers (pure functions — no I/O, no state)
# ---------------------------------------------------------------------------

def _extract_text_value(value: Any) -> str:
    """Extract a plain-text string from a Drupal field value.

    Handles the three common shapes:
    * Plain string → returned as-is.
    * ``{"value": "...", "processed": "..."}`` → returns ``value`` (unrendered).
    * Any other dict → ``str()`` fallback.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("value") or value.get("processed") or ""
    return str(value) if value is not None else ""


def _extract_html_value(value: Any) -> str:
    """Extract rendered HTML from a Drupal rich-text field value.

    Prefers ``processed`` (rendered by Drupal's text format pipeline) over
    the raw ``value`` key.  Falls back to plain string.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("processed") or value.get("value") or ""
    return ""


def _make_content_field(name: str, content_field_value: dict[str, Any]) -> dict[str, Any]:
    """Build a Liferay ``contentFields`` array element."""
    return {
        "name": name,
        "contentFieldValue": content_field_value,
    }


def _make_absolute_url(uri_url: str, drupal_base_url: str) -> str:
    """Return an absolute URL, prepending *drupal_base_url* for relative paths."""
    if not uri_url:
        return ""
    if uri_url.startswith("/"):
        return f"{drupal_base_url.rstrip('/')}{uri_url}"
    return uri_url


def _extract_folder_path(uri_value: str) -> str:
    """Derive the Drupal subdirectory path from a ``public://`` URI.

    Examples::

        "public://images/2024/photo.jpg"  → "images/2024"
        "public://photo.jpg"              → ""
        "private://docs/report.pdf"       → "docs"
        ""                                → ""

    The returned path has no leading or trailing slashes.  An empty string
    means the file lives in the stream root (no subfolder needed).
    """
    if not uri_value:
        return ""
    # Strip the stream wrapper prefix (public://, private://, etc.)
    if "://" in uri_value:
        uri_value = uri_value.split("://", 1)[1]
    # Split off the filename (last segment).
    parts = uri_value.replace("\\", "/").split("/")
    folder_parts = parts[:-1]
    return "/".join(p for p in folder_parts if p)


def _field_name_to_camel(name: str) -> str:
    """Convert a Drupal field name to a Liferay Object field camelCase name.

    Strips the ``field_`` prefix (Drupal convention) and converts
    snake_case to camelCase::

        field_event_date → eventDate
        field_hero_image → heroImage
        title            → title
    """
    if name.startswith("field_"):
        name = name[len("field_"):]
    parts = name.split("_")
    return parts[0] + "".join(p.capitalize() for p in parts[1:])


def _pluralise(label: str) -> str:
    """Simple English plural heuristic for Object plural labels."""
    if not label:
        return label
    lower = label.lower()
    if lower.endswith("s") or lower.endswith("x") or lower.endswith("z"):
        return label + "es"
    if lower.endswith("y") and len(label) > 1 and label[-2] not in "aeiouAEIOU":
        return label[:-1] + "ies"
    return label + "s"


def _normalise_menu_uri(uri: str) -> str:
    """Normalise a Drupal menu link URI to a Liferay-compatible path.

    Transformations applied
    -----------------------
    * ``internal:/node/42`` → ``/web/guest/node/42``
    * ``entity:node/42``    → ``/web/guest/node/42``
    * ``route:<front>``     → ``/web/guest``
    * External ``http(s)://`` → returned as-is.
    * Empty string          → ``#`` (safe no-op link).
    """
    if not uri:
        return "#"

    if uri.startswith("http://") or uri.startswith("https://"):
        return uri

    # internal:/node/42 or internal:/some-alias
    if uri.startswith("internal:"):
        path = uri[len("internal:"):]
        return f"/web/guest{path}"

    # entity:node/42
    if uri.startswith("entity:"):
        path = uri[len("entity:"):]
        return f"/web/guest/{path}"

    # route:<front>
    if uri == "route:<front>" or uri == "route:<nolink>":
        return "/web/guest"

    # Already a path like /about-us
    if uri.startswith("/"):
        return uri

    # Fallback: treat as a relative path, prefixing with the site root.
    return f"/{uri}"
