"""
connectors/drupal.py
--------------------
Concrete SourceConnector implementation for Drupal 9/10 using JSON:API.

Design notes
------------
* All I/O is synchronous (requests library only — no frameworks).
* Pagination follows ``links.next.href`` from each response, so the connector
  handles both offset-based and cursor-based pagination transparently.
* The ``_paginate`` generator is the single choke-point for all list fetches;
  filtering, sorting, and the ``since`` checkpoint are applied there.
* ``fetch_entities`` is a dispatcher: each entity type has its own private
  fetching strategy, keeping the public API surface minimal.
* Media entities resolve the two-hop media→file chain inline so that callers
  receive a fully-resolved resource dict (the side-loaded ``file--file`` entity
  is attached under the ``_resolved_file`` key).

Dependencies: requests (stdlib + requests only).
"""

from __future__ import annotations

import logging
from typing import Any, Iterator, Optional
from urllib.parse import urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from migrator.config import MigrationConfig
from migrator.pipeline import SourceConnector

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Ordered migration sequence informed by drupal-liferay-mapping-guide.md §7.
_MIGRATION_ORDER: list[str] = [
    # Phase 0 — Schema / Structure (must run before any content)
    "object_definition",   # data-centric content types → Liferay Objects
    "ddm_structure",       # editorial content types    → Web Content Structures
    # Phase 1 — Reference / Supporting Data
    "taxonomy_vocabulary",
    "taxonomy_term",
    "user",
    "file",
    "media__image",
    "media__document",
    # Phase 2 — Primary Content
    "node__article",
    "node__page",
    # Phase 4 — Navigation
    "menu_link_content__menu_link_content",
]

# Maximum page size — Drupal core JSON:API default max is 50.
_PAGE_LIMIT: int = 50

# Retry policy for transient HTTP errors and rate limiting.
_RETRY_TOTAL: int = 5
_RETRY_BACKOFF: float = 2.0
_RETRY_STATUS_FORCELIST: tuple[int, ...] = (429, 500, 502, 503, 504)


# ---------------------------------------------------------------------------
# Helper: normalise a JSON:API resource type string to the connector's
# internal "entity_type" key format (double-underscore separator).
#
# JSON:API uses   "node--article"   →  connector uses  "node__article"
# Manifest keys come from the entrypoint in the form "node--article".
# ---------------------------------------------------------------------------

def _api_type_to_key(api_type: str) -> str:
    """``node--article`` → ``node__article``."""
    return api_type.replace("--", "__")


def _key_to_api_type(key: str) -> str:
    """``node__article`` → ``node--article``."""
    return key.replace("__", "--")


def _menu_link_parent_uuid(link: dict) -> Optional[str]:
    """Extract the parent menu link UUID from a menu_link_content entity.

    Returns ``None`` for root items.  Handles both the relationship-data format
    and the ``attributes.parent`` string format (``menu_link_content:{uuid}``).
    """
    # relationships.parent.data
    parent_rel = link.get("relationships", {}).get("parent", {})
    parent_data = parent_rel.get("data") if isinstance(parent_rel, dict) else None
    if isinstance(parent_data, dict):
        pid = parent_data.get("id", "")
    elif isinstance(parent_data, list) and parent_data:
        pid = parent_data[0].get("id", "") if isinstance(parent_data[0], dict) else ""
    else:
        pid = ""

    if pid and pid not in ("", "virtual"):
        if ":" in pid:
            pid = pid.split(":", 1)[1]
        return pid or None

    # attributes.parent fallback
    attr_parent: str = link.get("attributes", {}).get("parent", "") or ""
    if attr_parent and attr_parent not in ("", "0"):
        if attr_parent.startswith("menu_link_content:"):
            return attr_parent.split(":", 1)[1]
        return attr_parent

    return None


def _sort_menu_links_by_hierarchy(links: list[dict]) -> list[dict]:
    """Return menu link items in parent-before-child (BFS) order.

    Items whose parent UUID is not present in the batch (orphans) are appended
    at the end so they are not silently dropped.
    """
    from collections import deque

    by_uuid: dict[str, dict] = {lnk.get("id", ""): lnk for lnk in links}
    children: dict[str, list[str]] = {uid: [] for uid in by_uuid}
    roots: list[str] = []
    orphans: list[str] = []

    for uid in by_uuid:
        parent_uuid = _menu_link_parent_uuid(by_uuid[uid])
        if parent_uuid is None:
            roots.append(uid)
        elif parent_uuid in by_uuid:
            children[parent_uuid].append(uid)
        else:
            orphans.append(uid)

    ordered: list[dict] = []
    queue: deque[str] = deque(roots)
    while queue:
        uid = queue.popleft()
        ordered.append(by_uuid[uid])
        queue.extend(children.get(uid, []))

    for uid in orphans:
        ordered.append(by_uuid[uid])

    return ordered


def _sort_terms_by_hierarchy(terms: list[dict]) -> list[dict]:
    """Return *terms* in parent-before-child (BFS) order.

    Terms that reference a parent UUID that is not present in the current
    batch (orphans) are appended at the end so they are not silently dropped.
    """
    from collections import deque

    by_uuid: dict[str, dict] = {t.get("id", ""): t for t in terms}
    children: dict[str, list[str]] = {uid: [] for uid in by_uuid}

    roots: list[str] = []
    orphans: list[str] = []

    for uid, term in by_uuid.items():
        parent_data = term.get("relationships", {}).get("parent", {}).get("data")
        if isinstance(parent_data, list) and parent_data:
            ref = parent_data[0]
        elif isinstance(parent_data, dict):
            ref = parent_data
        else:
            roots.append(uid)
            continue

        parent_uuid = ref.get("id", "")
        if not parent_uuid or parent_uuid == "virtual":
            roots.append(uid)
        elif parent_uuid in by_uuid:
            children[parent_uuid].append(uid)
        else:
            orphans.append(uid)

    ordered: list[dict] = []
    queue: deque[str] = deque(roots)
    while queue:
        uid = queue.popleft()
        ordered.append(by_uuid[uid])
        queue.extend(children.get(uid, []))

    for uid in orphans:
        ordered.append(by_uuid[uid])

    return ordered


# ---------------------------------------------------------------------------
# DrupalSourceConnector
# ---------------------------------------------------------------------------

class DrupalSourceConnector(SourceConnector):
    """Reads entities from a Drupal 9/10 site via the JSON:API.

    Parameters
    ----------
    config:
        Populated :class:`~migrator.config.MigrationConfig` instance.
        The connector uses ``drupal_base_url``, ``drupal_user``, and
        ``drupal_password``.

    Attributes
    ----------
    _session:
        Authenticated :class:`requests.Session` created by :meth:`connect`.
    _manifest:
        Dict mapping entity-type keys (``node__article`` style) to their
        ``href`` from the JSON:API entrypoint.  Populated by
        :meth:`connect`.
    """

    def __init__(self, config: MigrationConfig) -> None:
        self._config = config
        self._session: Optional[requests.Session] = None
        self._manifest: dict[str, str] = {}

    # ------------------------------------------------------------------
    # SourceConnector interface
    # ------------------------------------------------------------------

    def connect(self) -> None:
        """Create an authenticated session and verify the JSON:API entrypoint.

        Sets up:
        - Basic Auth with ``drupal_user`` / ``drupal_password``.
        - ``Accept: application/vnd.api+json`` header required by JSON:API.
        - Retry adapter: 5 retries, exponential backoff, status codes
          429 / 500 / 502 / 503 / 504 trigger a retry.

        After the session is ready the entrypoint at ``/jsonapi/`` is
        fetched to discover all available resource types.  The resulting
        ``links`` dict is stored as ``self._manifest`` (type-key → href).

        Raises
        ------
        ConnectionError
            If the entrypoint cannot be reached or returns a non-2xx status.
        """
        session = requests.Session()
        session.auth = (self._config.drupal_user, self._config.drupal_password)
        session.headers.update({"Accept": "application/vnd.api+json"})

        retry = Retry(
            total=_RETRY_TOTAL,
            backoff_factor=_RETRY_BACKOFF,
            status_forcelist=list(_RETRY_STATUS_FORCELIST),
            allowed_methods=["GET"],
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("http://", adapter)
        session.mount("https://", adapter)

        self._session = session

        # Verify connectivity by fetching the JSON:API entrypoint.
        entrypoint_url = f"{self._config.drupal_base_url}/jsonapi/"
        try:
            data = self._get(entrypoint_url)
        except Exception as exc:
            raise ConnectionError(
                f"Cannot reach Drupal JSON:API at {entrypoint_url}: {exc}"
            ) from exc

        # Build manifest: type-key → href
        # The entrypoint ``links`` object has keys like "node--article" with
        # values that are either a plain href string or {"href": "..."}.
        raw_links: dict[str, Any] = data.get("links", {})
        manifest: dict[str, str] = {}
        for api_type, link_val in raw_links.items():
            if api_type in ("self",):
                continue
            if isinstance(link_val, str):
                href = link_val
            elif isinstance(link_val, dict):
                href = link_val.get("href", "")
            else:
                continue
            if not href:
                continue
            key = _api_type_to_key(api_type)
            manifest[key] = href
            # For entity types where entity_type == bundle
            # (e.g. "taxonomy_vocabulary--taxonomy_vocabulary" → key "taxonomy_vocabulary__taxonomy_vocabulary"),
            # also register a short-form alias ("taxonomy_vocabulary") so that
            # migration-order lookups in fetch_entity_types() succeed.
            parts = key.split("__", 1)
            if len(parts) == 2 and parts[0] == parts[1]:
                manifest[parts[0]] = href

        self._manifest = manifest
        logger.info(
            "Connected to Drupal JSON:API at %s — %d resource types discovered.",
            self._config.drupal_base_url,
            len(self._manifest),
        )

    def count_entities(
        self,
        entity_type: str,
        since: Optional[str] = None,
    ) -> Optional[int]:
        """Return the total entity count for *entity_type* when cheaply available.

        For content types (schema entities) we do a lightweight GET that reads
        only the first page to obtain the JSON:API ``meta.count`` value returned
        by Drupal.  For all other entity types we return ``None`` (tqdm spinner).
        """
        self._require_connected()
        base = self._config.drupal_base_url

        if entity_type in ("object_definition", "ddm_structure"):
            try:
                url = f"{base}/jsonapi/node_type/node_type"
                resp = self._get(url, params={"page[limit]": "1"})
                total = resp.get("meta", {}).get("count")
                if total is not None:
                    # Filter by whether the type is an object vs DDM bundle
                    object_types = set(
                        getattr(self._config, "object_content_types", None) or []
                    )
                    all_types = [
                        item.get("attributes", {}).get("drupal_internal__type", "")
                        for item in resp.get("data", [])
                    ]
                    if entity_type == "object_definition":
                        return len([t for t in all_types if t in object_types]) or None
                    else:
                        return len([t for t in all_types if t not in object_types]) or None
            except Exception:
                pass

        if entity_type == "taxonomy_vocabulary":
            try:
                url = f"{base}/jsonapi/taxonomy_vocabulary/taxonomy_vocabulary"
                resp = self._get(url, params={"page[limit]": "1"})
                total = resp.get("meta", {}).get("count")
                if total is not None:
                    return int(total)
            except Exception:
                pass

        if entity_type == "taxonomy_term":
            # Sum term counts across all vocabularies found in the manifest.
            vocab_names: list[str] = [
                key[len("taxonomy_term__"):]
                for key in self._manifest
                if key.startswith("taxonomy_term__")
            ]
            if vocab_names:
                total_terms = 0
                try:
                    for vocab_name in vocab_names:
                        url = f"{base}/jsonapi/taxonomy_term/{vocab_name}"
                        resp = self._get(url, params={"page[limit]": "1"})
                        count = resp.get("meta", {}).get("count")
                        if count is not None:
                            total_terms += int(count)
                    return total_terms or None
                except Exception:
                    pass

        if entity_type == "file":
            try:
                url = f"{base}/jsonapi/file/file"
                resp = self._get(url, params={"page[limit]": "1", "filter[status]": "1"})
                total = resp.get("meta", {}).get("count")
                if total is not None:
                    return int(total)
            except Exception:
                pass

        if entity_type in ("media__image", "media__document"):
            try:
                bundle = entity_type[len("media__"):]
                url = f"{base}/jsonapi/media/{bundle}"
                resp = self._get(url, params={"page[limit]": "1"})
                total = resp.get("meta", {}).get("count")
                if total is not None:
                    return int(total)
            except Exception:
                pass

        if entity_type.startswith("node__"):
            try:
                node_bundle = entity_type[len("node__"):]
                url = f"{base}/jsonapi/node/{node_bundle}"
                resp = self._get(url, params={"page[limit]": "1"})
                total = resp.get("meta", {}).get("count")
                if total is not None:
                    return int(total)
            except Exception:
                pass

        if entity_type == "user":
            try:
                url = f"{base}/jsonapi/user/user"
                resp = self._get(url, params={
                    "page[limit]": "1",
                    "filter[drupal_internal__uid][operator]": ">",
                    "filter[drupal_internal__uid][value]": "0",
                })
                total = resp.get("meta", {}).get("count")
                if total is not None:
                    return int(total)
            except Exception:
                pass

        if entity_type == "menu_link_content__menu_link_content":
            try:
                url = f"{base}/jsonapi/menu_link_content/menu_link_content"
                resp = self._get(url, params={"page[limit]": "1"})
                total = resp.get("meta", {}).get("count")
                if total is not None:
                    return int(total)
            except Exception:
                pass

        return None

    def fetch_entity_types(self) -> list[str]:
        """Return entity types present in the manifest, in migration order.

        Only types that exist in ``self._manifest`` are included.  Types in
        the canonical migration order that are absent from the manifest are
        logged as warnings so the operator is aware of missing data.

        Returns
        -------
        list[str]
            Ordered list of entity-type keys (e.g. ``"taxonomy_vocabulary"``,
            ``"node__article"``).

        Raises
        ------
        RuntimeError
            If :meth:`connect` has not been called yet.
        """
        self._require_connected()
        available: list[str] = []
        for et in _MIGRATION_ORDER:
            if et in self._manifest:
                available.append(et)
            elif "__" not in et and any(
                k.startswith(f"{et}__") for k in self._manifest
            ):
                # Handles "taxonomy_term" when manifest has "taxonomy_term__tags", etc.
                available.append(et)
            else:
                logger.warning(
                    "Entity type '%s' is in the migration order but was not "
                    "found in the JSON:API manifest — skipping.",
                    et,
                )
        return available

    def fetch_entities(
        self,
        entity_type: str,
        since: Optional[str] = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield raw JSON:API resource objects for *entity_type*.

        Dispatches to a type-specific private method.  Each yielded dict is
        a single JSON:API resource object (the items that appear in the
        top-level ``data[]`` array of a collection response).

        Parameters
        ----------
        entity_type:
            One of the values returned by :meth:`fetch_entity_types`.
        since:
            Optional ISO 8601 timestamp.  When supplied, only entities whose
            ``changed`` timestamp is >= *since* are yielded.

        Yields
        ------
        dict[str, Any]
            Raw JSON:API resource object dict.
        """
        self._require_connected()

        base = self._config.drupal_base_url

        if entity_type == "object_definition":
            yield from self._fetch_content_types(base, since, is_object=True)

        elif entity_type == "ddm_structure":
            yield from self._fetch_content_types(base, since, is_object=False)

        elif entity_type == "taxonomy_vocabulary":
            yield from self._fetch_taxonomy_vocabularies(base, since)

        elif entity_type == "taxonomy_term":
            yield from self._fetch_taxonomy_terms(base, since)

        elif entity_type == "user":
            yield from self._fetch_users(base, since)

        elif entity_type == "file":
            yield from self._fetch_files(base, since)

        elif entity_type in ("media__image", "media__document"):
            yield from self._fetch_media(base, entity_type, since)

        elif entity_type.startswith("node__"):
            bundle = entity_type[len("node__"):]
            yield from self._fetch_nodes(base, bundle, since)

        elif entity_type == "menu_link_content__menu_link_content":
            yield from self._fetch_menu_links(base, since)

        else:
            logger.warning(
                "fetch_entities: no handler for entity type '%s' — skipping.",
                entity_type,
            )

    # ------------------------------------------------------------------
    # Public helper: download a file's binary content
    # ------------------------------------------------------------------

    def download_file(self, uri_url: str) -> bytes:
        """Download a file from Drupal and return its raw bytes.

        Parameters
        ----------
        uri_url:
            The ``attributes.uri.url`` value from a ``file--file`` entity
            (e.g. ``/sites/default/files/2024-01/photo.jpg``).  Relative
            paths (starting with ``/``) are prefixed with ``drupal_base_url``.

        Returns
        -------
        bytes
            Raw file content.

        Raises
        ------
        RuntimeError
            If the HTTP request fails or returns a non-2xx status code.
        """
        self._require_connected()

        url = uri_url
        if uri_url.startswith("/"):
            url = f"{self._config.drupal_base_url}{uri_url}"

        assert self._session is not None  # narrowing for type checker
        try:
            resp = self._session.get(url, timeout=120)
            resp.raise_for_status()
        except requests.HTTPError as exc:
            raise RuntimeError(
                f"Failed to download file from {url}: HTTP {exc.response.status_code}"
            ) from exc
        except requests.RequestException as exc:
            raise RuntimeError(
                f"Failed to download file from {url}: {exc}"
            ) from exc

        return resp.content

    # ------------------------------------------------------------------
    # Private: type-specific fetchers
    # ------------------------------------------------------------------

    def _fetch_content_types(
        self,
        base: str,
        since: Optional[str],
        is_object: bool,
    ) -> Iterator[dict[str, Any]]:
        """Fetch Drupal content type definitions enriched with field configs.

        Yields one enriched entity dict per qualifying content type.  Each dict
        mirrors a standard JSON:API resource but adds a synthetic
        ``attributes._fields`` list containing the field definitions for that
        bundle (fetched from ``/jsonapi/field_config/field_config``).

        Parameters
        ----------
        base:
            Drupal base URL (no trailing slash).
        since:
            Ignored for content types — schema entities change rarely and the
            ``node_type`` resource type does not expose a ``changed`` timestamp.
        is_object:
            When ``True`` only types listed in ``config.object_content_types``
            are yielded.  When ``False`` the complementary set is yielded.
        """
        object_types: set[str] = set(
            getattr(self._config, "object_content_types", None) or []
        )
        url = f"{base}/jsonapi/node_type/node_type"

        for node_type in self._paginate(url, since=None):
            attrs = node_type.get("attributes", {})
            machine_name: str = attrs.get("drupal_internal__type", "")
            if not machine_name:
                continue

            # Route to the correct phase based on config
            in_object_list = machine_name in object_types
            if is_object and not in_object_list:
                continue
            if not is_object and in_object_list:
                continue

            # Enrich with field definitions (separate API call per bundle)
            fields = list(self._fetch_field_configs(base, machine_name))

            enriched = dict(node_type)
            enriched["attributes"] = dict(attrs)
            enriched["attributes"]["_fields"] = fields
            # Attach translated content type attributes (e.g. ``name``) at the
            # entity root so the mapper can localise label/pluralLabel.
            self._attach_translations(enriched, "node_type", "node_type", base)
            yield enriched

    def _fetch_field_configs(
        self,
        base: str,
        bundle: str,
    ) -> Iterator[dict[str, Any]]:
        """Yield field config entries for a specific node bundle.

        Calls ``/jsonapi/field_config/field_config`` filtered by
        ``entity_type=node`` and ``bundle={bundle}``.

        Each yielded dict has keys:
        ``field_name``, ``field_type``, ``label``, ``required``, ``description``,
        and — **only when the field is a ``list_string`` or ``list_integer``** —
        ``allowed_values``: a list of ``{"value": ..., "label": ...}`` dicts
        extracted from the field_storage_config's ``settings.allowed_values``.
        Picklist emission in the Site Initializer generator depends on this.

        When ``config.translation_languages`` is non-empty, two additional
        keys are populated:

        * ``_translations`` — ``{langcode: translated_attrs}`` capturing
          translated ``label``/``description`` for the field via the
          field_config JSON:API endpoint with ``Accept-Language``.
        * ``_allowed_values_translations`` (list fields only) —
          ``{langcode: {value: translated_label}}`` capturing translated
          allowed_values labels for picklist entries.

        On API failure the method logs a warning and returns without yielding,
        so the content type is still migrated (with empty ``_fields``).
        """
        url = f"{base}/jsonapi/field_config/field_config"
        params: dict[str, Any] = {
            "filter[entity_type]": "node",
            "filter[bundle]": bundle,
            "fields[field_config--field_config]": (
                "field_name,field_type,label,required,description"
            ),
            "page[limit]": "200",  # Content types rarely have more than 200 fields
        }
        try:
            response = self._get(url, params=params)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not fetch field_config for node/%s: %s — "
                "migrating content type without field definitions.",
                bundle,
                exc,
            )
            return

        for item in response.get("data", []):
            item_attrs = item.get("attributes", {})
            field_name: str = item_attrs.get("field_name", "")
            if not field_name:
                continue
            field_type: str = item_attrs.get("field_type", "string")
            result: dict[str, Any] = {
                "field_name": field_name,
                "field_type": field_type,
                "label": item_attrs.get("label", field_name),
                "required": bool(item_attrs.get("required", False)),
                "description": item_attrs.get("description", "") or "",
            }
            # Capture translated label/description for SI i18n. Field configs
            # are translated via Drupal's Configuration Translation system; the
            # canonical JSON:API endpoint accepts ``Accept-Language`` and
            # returns the translated ``label``/``description`` attributes.
            field_uuid = item.get("id", "")
            if field_uuid:
                t = self._fetch_translated_attrs(
                    "field_config", "field_config", field_uuid, base,
                )
                if t:
                    result["_translations"] = t
            # For list_* fields, fetch the allowed_values from field_storage_config.
            # Required by the Site Initializer generator to emit picklist entries.
            if field_type in ("list_string", "list_integer"):
                result["allowed_values"] = self._fetch_field_allowed_values(
                    base, field_name
                )
                # Best-effort translated allowed_values labels — keyed by
                # langcode -> {value: translated_label}. Picklist generator
                # consumes this to populate per-entry ``name_i18n``.
                translated_av = self._fetch_field_allowed_values_translations(
                    base, field_name,
                )
                if translated_av:
                    result["_allowed_values_translations"] = translated_av
            yield result

    def _fetch_field_allowed_values(
        self,
        base: str,
        field_name: str,
    ) -> list[dict[str, Any]]:
        """Return the ``allowed_values`` of a ``list_*`` node field.

        In Drupal, a ``list_string`` or ``list_integer`` field stores its
        option set on the ``field_storage_config`` (not on the per-bundle
        ``field_config``). The JSON:API exposes it at::

            GET /jsonapi/field_storage_config/field_storage_config
                ?filter[entity_type]=node
                &filter[field_name]={field_name}

        The ``attributes.settings.allowed_values`` array contains objects
        shaped like ``{"value": "<key>", "label": "<display>"}``.

        On failure (missing endpoint, auth error, absent field) returns an
        empty list so the caller can decide whether to emit an empty picklist
        or skip emission. This is deliberately non-fatal — a Drupal instance
        without this endpoint (rare but possible) should still migrate the
        content types themselves.
        """
        url = f"{base}/jsonapi/field_storage_config/field_storage_config"
        params: dict[str, Any] = {
            "filter[entity_type]": "node",
            "filter[field_name]": field_name,
            "fields[field_storage_config--field_storage_config]": "settings",
            "page[limit]": "1",
        }
        try:
            response = self._get(url, params=params)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not fetch field_storage_config for node/%s: %s — "
                "picklist will be emitted with no entries.",
                field_name,
                exc,
            )
            return []

        data = response.get("data", [])
        if not data:
            return []

        settings = data[0].get("attributes", {}).get("settings", {}) or {}
        allowed = settings.get("allowed_values", []) or []
        # Normalise: some Drupal builds return {"value":..., "label":...},
        # others return a flat dict {key: label}. Accept both.
        if isinstance(allowed, dict):
            return [{"value": k, "label": v} for k, v in allowed.items()]
        if isinstance(allowed, list):
            return [
                {
                    "value": str(item.get("value", "")),
                    "label": str(item.get("label", item.get("value", ""))),
                }
                for item in allowed
                if isinstance(item, dict) and item.get("value") is not None
            ]
        return []

    def _fetch_field_allowed_values_translations(
        self,
        base: str,
        field_name: str,
    ) -> dict[str, dict[str, str]]:
        """Return translated ``allowed_values`` labels keyed by langcode.

        Drupal's Configuration Translation module stores per-language overrides
        for ``settings.allowed_values.<n>.label`` keys. The JSON:API
        ``field_storage_config`` endpoint reflects those overrides when the
        request carries an ``Accept-Language`` header and content language
        negotiation is wired (the default in modern Drupal sites).

        Result shape::

            {
                "es": {"madrid": "Madrid", "paris": "París"},
                "fr": {"madrid": "Madrid", "paris": "Paris"},
            }

        Best-effort: any language whose endpoint returns non-2xx, an empty
        payload, or an unrecognised allowed_values shape is silently skipped.
        Only ``config.translation_languages`` are queried — the default langcode
        is already covered by :meth:`_fetch_field_allowed_values`.
        """
        langs: list[str] = list(
            getattr(self._config, "translation_languages", None) or []
        )
        if not langs:
            return {}

        url = f"{base}/jsonapi/field_storage_config/field_storage_config"
        params: dict[str, Any] = {
            "filter[entity_type]": "node",
            "filter[field_name]": field_name,
            "fields[field_storage_config--field_storage_config]": "settings",
            "page[limit]": "1",
        }

        out: dict[str, dict[str, str]] = {}
        for lang in langs:
            try:
                assert self._session is not None
                resp = self._session.get(
                    url,
                    params=params,
                    headers={"Accept-Language": lang},
                    timeout=30,
                )
                if resp.status_code != 200:
                    continue
                data = resp.json().get("data", [])
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "Translated allowed_values fetch failed for %s/%s: %s",
                    field_name, lang, exc,
                )
                continue

            if not data:
                continue
            settings = data[0].get("attributes", {}).get("settings", {}) or {}
            allowed = settings.get("allowed_values", []) or []

            value_to_label: dict[str, str] = {}
            if isinstance(allowed, dict):
                for k, v in allowed.items():
                    value_to_label[str(k)] = str(v)
            elif isinstance(allowed, list):
                for item in allowed:
                    if not isinstance(item, dict):
                        continue
                    value = item.get("value")
                    if value is None:
                        continue
                    value_to_label[str(value)] = str(
                        item.get("label", item.get("value", ""))
                    )
            if value_to_label:
                out[lang] = value_to_label
        return out

    def _fetch_taxonomy_vocabularies(
        self,
        base: str,
        since: Optional[str],
    ) -> Iterator[dict[str, Any]]:
        """Fetch all taxonomy vocabularies.

        Endpoint: ``GET /jsonapi/taxonomy_vocabulary/taxonomy_vocabulary``

        Each yielded dict is a vocabulary resource with at minimum:
        ``id``, ``attributes.name``, ``attributes.drupal_internal__vid``,
        ``attributes.description``.

        Translations are attached under ``_translations`` as a dict keyed by
        language code when ``config.translation_languages`` is non-empty.
        """
        url = f"{base}/jsonapi/taxonomy_vocabulary/taxonomy_vocabulary"
        for vocab in self._paginate(url, since=since):
            self._attach_translations(vocab, "taxonomy_vocabulary", "taxonomy_vocabulary", base)
            yield vocab

    def _fetch_taxonomy_terms(
        self,
        base: str,
        since: Optional[str],
    ) -> Iterator[dict[str, Any]]:
        """Fetch all taxonomy terms across every vocabulary in parent-before-child order.

        The vocabulary machine names are discovered from the manifest: every
        key matching ``taxonomy_term__*`` pattern corresponds to one
        vocabulary.  If no vocabulary keys are found in the manifest, the
        vocabulary list is bootstrapped by fetching vocabularies first.

        Terms are fetched with ``?include=parent`` so that parent references
        (including the ``"virtual"`` sentinel for root terms) are available
        inline.  Within each vocabulary, terms are sorted so that parent terms
        are always yielded before their children (BFS order).

        Translations are attached under ``_translations`` as a dict keyed by
        language code when ``config.translation_languages`` is non-empty.
        """
        # Gather vocabulary machine names from the manifest keys.
        vocab_names: list[str] = [
            key[len("taxonomy_term__"):]
            for key in self._manifest
            if key.startswith("taxonomy_term__")
        ]

        if not vocab_names:
            # Fallback: fetch vocabulary list to discover bundles.
            logger.debug(
                "No taxonomy_term__* keys in manifest — "
                "fetching vocabulary list to discover bundles."
            )
            vocab_url = f"{base}/jsonapi/taxonomy_vocabulary/taxonomy_vocabulary"
            for vocab in self._paginate(vocab_url):
                vid: Optional[str] = (
                    vocab.get("attributes", {}).get("drupal_internal__vid")
                )
                if vid:
                    vocab_names.append(str(vid))

        for vocab_name in vocab_names:
            url = f"{base}/jsonapi/taxonomy_term/{vocab_name}"
            params: dict[str, Any] = {"include": "parent"}
            logger.debug("Fetching taxonomy terms for vocabulary '%s'.", vocab_name)
            # Buffer all terms so we can sort by hierarchy before yielding.
            terms: list[dict[str, Any]] = list(
                self._paginate(url, params=params, since=since)
            )
            for term in _sort_terms_by_hierarchy(terms):
                self._attach_translations(
                    term, "taxonomy_term", vocab_name, base
                )
                yield term

    @staticmethod
    def _get_parent_uuid(term: dict[str, Any]) -> Optional[str]:
        """Extract the parent term UUID, or ``None`` for root terms."""
        parent_data = term.get("relationships", {}).get("parent", {}).get("data")
        if isinstance(parent_data, list) and parent_data:
            ref = parent_data[0]
        elif isinstance(parent_data, dict):
            ref = parent_data
        else:
            return None
        parent_uuid = ref.get("id", "")
        return None if parent_uuid == "virtual" else (parent_uuid or None)

    def _fetch_translated_attrs(
        self,
        entity_type: str,
        bundle: str,
        uuid: str,
        base: str,
    ) -> dict[str, dict[str, Any]]:
        """Fetch translated attribute dicts for a single resource UUID.

        Returns a ``{langcode: attributes}`` map covering every language listed
        in ``config.translation_languages``. Languages whose endpoint returns
        non-2xx or an empty payload are silently omitted, so the result may be
        smaller than the configured list (or empty) — never raises.

        Used both for full JSON:API resources via :meth:`_attach_translations`
        and for synthetic/normalised dicts (field configs, picklist allowed
        values) that don't carry the original resource shape.
        """
        langs: list[str] = list(
            getattr(self._config, "translation_languages", None) or []
        )
        if not langs or not uuid:
            return {}

        translations: dict[str, dict[str, Any]] = {}
        for lang in langs:
            # Drupal JSON:API serves translations via Accept-Language header.
            # Many Drupal setups also support path prefix (/{lang}/jsonapi/...)
            # but the header approach is more portable.
            endpoint = f"{base}/jsonapi/{entity_type}/{bundle}/{uuid}"
            try:
                assert self._session is not None
                resp = self._session.get(
                    endpoint,
                    headers={"Accept-Language": lang},
                    timeout=30,
                )
                if resp.status_code == 200:
                    data = resp.json().get("data", {})
                    translated_attrs = data.get("attributes", {})
                    if translated_attrs:
                        translations[lang] = translated_attrs
                else:
                    logger.debug(
                        "Translation %s for %s/%s/%s returned HTTP %s — skipping.",
                        lang, entity_type, bundle, uuid, resp.status_code,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "Translation fetch failed for lang=%s %s/%s/%s: %s",
                    lang, entity_type, bundle, uuid, exc,
                )
        return translations

    def _attach_translations(
        self,
        entity: dict[str, Any],
        entity_type: str,
        bundle: str,
        base: str,
    ) -> None:
        """Fetch translated variants and attach under ``entity['_translations']``.

        ``_translations`` maps language code → translated attributes dict, e.g.::

            {
                "es": {"name": "Etiquetas", "description": "..."},
                "fr": {"name": "Étiquettes", "description": "..."},
            }

        Silently skips any language where the Drupal translation endpoint
        returns a non-2xx response or an unexpected payload.
        """
        translations = self._fetch_translated_attrs(
            entity_type, bundle, entity.get("id", ""), base,
        )
        if translations:
            entity["_translations"] = translations

    def _fetch_users(
        self,
        base: str,
        since: Optional[str],
    ) -> Iterator[dict[str, Any]]:
        """Fetch all non-anonymous Drupal user accounts.

        Endpoint: ``GET /jsonapi/user/user?include=roles``

        The anonymous user (``drupal_internal__uid = 0``) is excluded via a
        JSON:API filter.  This also implicitly excludes uid=1 (superadmin)
        unless it passes the filter — the caller's mapper decides how to
        handle superadmin.  Extraction requires an authenticated session so
        that ``attributes.mail`` and ``relationships.roles`` are populated.

        Role entities are side-loaded via ``?include=roles`` so the mapper
        can map Drupal role machine names to Liferay role names without a
        second HTTP call per user.
        """
        url = f"{base}/jsonapi/user/user"
        # Exclude anonymous user (uid=0) using a > 0 filter.
        # Include role entities so their machine names are available inline.
        params: dict[str, Any] = {
            "filter[drupal_internal__uid][operator]": ">",
            "filter[drupal_internal__uid][value]": "0",
            "include": "roles",
        }

        # Use the full-response loop to access ``included`` side-loads.
        next_url: Optional[str] = url
        page_params: dict[str, Any] = dict(params)
        page_params["page[limit]"] = str(_PAGE_LIMIT)

        if since:
            page_params["filter[changed][operator]"] = ">="
            page_params["filter[changed][value]"] = since

        while next_url:
            response = self._get(next_url, params=page_params if next_url == url else None)
            # Build a lookup of included role entities by UUID.
            included_roles: dict[str, str] = {}
            for item in response.get("included", []):
                if item.get("type", "").startswith("user_role"):
                    role_id = item.get("id", "")
                    role_name = item.get("attributes", {}).get("drupal_internal__id", "")
                    if role_id and role_name:
                        included_roles[role_id] = role_name

            for user in response.get("data", []):
                # Attach resolved role machine names under ``_role_names``.
                roles_rel = user.get("relationships", {}).get("roles", {})
                roles_data = roles_rel.get("data", []) if isinstance(roles_rel, dict) else []
                role_names: list[str] = []
                for role_ref in (roles_data if isinstance(roles_data, list) else [roles_data]):
                    if isinstance(role_ref, dict):
                        ref_id = role_ref.get("id", "")
                        if ref_id in included_roles:
                            role_names.append(included_roles[ref_id])
                if role_names:
                    user["_role_names"] = role_names
                yield user

            next_link = response.get("links", {}).get("next")
            if next_link:
                next_url = next_link.get("href") if isinstance(next_link, dict) else next_link
                page_params = {}
            else:
                next_url = None

    def _fetch_files(
        self,
        base: str,
        since: Optional[str],
    ) -> Iterator[dict[str, Any]]:
        """Fetch all permanent managed file entities.

        Endpoint: ``GET /jsonapi/file/file``

        Temporary files (``status = false``) are filtered out — they are
        orphaned uploads scheduled for cleanup and should not be migrated.
        """
        url = f"{base}/jsonapi/file/file"
        # Only permanent files (status = true / 1).
        params: dict[str, Any] = {
            "filter[status]": "1",
        }
        yield from self._paginate(url, params=params, since=since)

    def _fetch_media(
        self,
        base: str,
        entity_type: str,
        since: Optional[str],
    ) -> Iterator[dict[str, Any]]:
        """Fetch media entities (image or document) with their source files.

        Resolves the two-hop ``media → file`` chain by using ``?include=``
        and attaching the matching ``file--file`` side-loaded entity to each
        media resource dict under the ``_resolved_file`` key.

        Endpoints:
        - ``GET /jsonapi/media/image?include=field_media_image,field_media_document``
        - ``GET /jsonapi/media/document?include=field_media_image,field_media_document``
        """
        # Derive the media bundle from the entity type key.
        # "media__image" → "image", "media__document" → "document"
        bundle = entity_type[len("media__"):]
        url = f"{base}/jsonapi/media/{bundle}"
        params: dict[str, Any] = {
            "include": "field_media_image,field_media_document",
        }

        # We need access to the full response (including ``included``) to
        # resolve the two-hop chain, so we call _get directly in pages here
        # rather than using _paginate.
        next_url: Optional[str] = url
        page_params: dict[str, Any] = dict(params)
        page_params["page[limit]"] = str(_PAGE_LIMIT)

        if since:
            page_params["filter[changed][operator]"] = ">="
            page_params["filter[changed][value]"] = since
            page_params["sort"] = "changed"

        while next_url:
            response = self._get(next_url, params=page_params if next_url == url else None)
            included_by_id: dict[str, dict[str, Any]] = {
                item["id"]: item
                for item in response.get("included", [])
                if isinstance(item, dict) and "id" in item
            }

            for item in response.get("data", []):
                # Resolve source file entity for this media item.
                resolved_file = self._resolve_media_file(item, included_by_id)
                if resolved_file is not None:
                    item = dict(item)  # shallow copy — do not mutate original
                    item["_resolved_file"] = resolved_file
                yield item

            # Advance to next page.
            links = response.get("links", {})
            next_link = links.get("next")
            if next_link:
                next_url = (
                    next_link["href"]
                    if isinstance(next_link, dict)
                    else next_link
                )
                page_params = {}  # next URL already encodes params
            else:
                next_url = None

    def _fetch_nodes(
        self,
        base: str,
        bundle: str,
        since: Optional[str],
    ) -> Iterator[dict[str, Any]]:
        """Fetch all nodes of a given content type bundle.

        Endpoint: ``GET /jsonapi/node/{bundle}``

        The ``include`` parameter side-loads the authoring user, taxonomy term
        references (``field_tags``), and common image / media fields.
        Sorting by ``changed`` allows incremental extraction via the
        ``since`` checkpoint.

        Side-loaded ``user--user`` entities are attached to each node under the
        ``_author`` key so the mapper can resolve the author without a second
        HTTP call.

        Translations are attached under ``_translations`` when
        ``config.translation_languages`` is non-empty.
        """
        url = f"{base}/jsonapi/node/{bundle}"
        # Include the authoring user and the most common media/image fields.
        # Field names for media vary by content type; the most common are
        # field_image, field_media, and field_media_image.
        # We try a broad include first and fall back to a minimal set when
        # Drupal returns 400 (unknown relationship field name).
        _INCLUDE_FULL = "uid,field_tags,field_image,field_media,field_media_image"
        _INCLUDE_MIN = "uid,field_tags,field_image"
        _INCLUDE_BARE = "uid,field_tags"

        params: dict[str, Any] = {
            "include": _INCLUDE_FULL,
            "sort": "changed",
        }

        # We need the full response (with ``included``) to attach the author.
        next_url: Optional[str] = url
        page_params: dict[str, Any] = dict(params)
        page_params["page[limit]"] = str(_PAGE_LIMIT)

        if since:
            page_params["filter[changed][operator]"] = ">="
            page_params["filter[changed][value]"] = since

        while next_url:
            current_params = page_params if next_url == url else None
            try:
                response = self._get(next_url, params=current_params)
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code == 400 and current_params:
                    # Some include fields don't exist on this bundle; fall back
                    # progressively until the request succeeds.
                    for fallback_include in (_INCLUDE_MIN, _INCLUDE_BARE, "uid"):
                        try:
                            current_params = dict(current_params)
                            current_params["include"] = fallback_include
                            response = self._get(next_url, params=current_params)
                            logger.debug(
                                "node/%s: fell back to include=%s", bundle, fallback_include
                            )
                            break
                        except requests.HTTPError:
                            continue
                    else:
                        raise
                else:
                    raise
            included_by_id: dict[str, dict] = {
                item["id"]: item for item in response.get("included", [])
            }

            for node in response.get("data", []):
                # Attach the resolved author entity under ``_author``.
                uid_rel = node.get("relationships", {}).get("uid", {})
                uid_data = uid_rel.get("data") if isinstance(uid_rel, dict) else None
                if isinstance(uid_data, dict):
                    author_uuid = uid_data.get("id", "")
                    if author_uuid and author_uuid in included_by_id:
                        node["_author"] = included_by_id[author_uuid]
                elif isinstance(uid_data, list) and uid_data:
                    author_uuid = uid_data[0].get("id", "") if isinstance(uid_data[0], dict) else ""
                    if author_uuid and author_uuid in included_by_id:
                        node["_author"] = included_by_id[author_uuid]

                # Attach translations if configured.
                self._attach_translations(node, "node", bundle, base)
                yield node

            next_link = response.get("links", {}).get("next")
            if next_link:
                next_url = next_link.get("href") if isinstance(next_link, dict) else next_link
                page_params = {}
            else:
                next_url = None

    def _fetch_menu_links(
        self,
        base: str,
        since: Optional[str],
    ) -> Iterator[dict[str, Any]]:
        """Fetch all user-created menu link content entities in parent-before-child order.

        Endpoint: ``GET /jsonapi/menu_link_content/menu_link_content``

        System-provided menu links (from modules / Views) are config-based
        and are NOT exposed by this endpoint — only content-managed links
        created via the Menu UI are returned.

        All links are buffered per menu so they can be sorted hierarchically
        (BFS order) before yielding.  This guarantees parent items are always
        created in Liferay before their children.
        """
        url = f"{base}/jsonapi/menu_link_content/menu_link_content"
        links: list[dict] = list(self._paginate(url, since=since))
        yield from _sort_menu_links_by_hierarchy(links)

    # ------------------------------------------------------------------
    # Private: pagination loop
    # ------------------------------------------------------------------

    def _paginate(
        self,
        url: str,
        params: Optional[dict[str, Any]] = None,
        since: Optional[str] = None,
    ) -> Iterator[dict[str, Any]]:
        """Paginate a JSON:API collection endpoint and yield each resource.

        Behaviour
        ---------
        * Sets ``page[limit]=50`` on the first request.
        * Follows ``links.next.href`` (or ``links.next`` if a plain string)
          until no ``next`` link is present.
        * When *since* is provided, adds a ``changed >= since`` filter and
          sorts by ``changed`` ascending so the pipeline checkpoint advances
          monotonically.
        * On HTTP errors, logs the failure and re-raises so the pipeline can
          record the failure correctly.

        Parameters
        ----------
        url:
            Absolute URL of the first page.
        params:
            Optional extra query parameters merged into the first request.
            Subsequent pages use the pre-built ``links.next`` URL directly
            (Drupal encodes all params into the next-page URL).
        since:
            Optional ISO 8601 timestamp for incremental extraction.

        Yields
        ------
        dict[str, Any]
            Individual resource objects from the ``data[]`` array.
        """
        # Build initial parameters.
        page_params: dict[str, Any] = {}
        if params:
            page_params.update(params)
        page_params["page[limit]"] = str(_PAGE_LIMIT)

        if since:
            page_params["filter[changed][operator]"] = ">="
            page_params["filter[changed][value]"] = since
            # Only add sort=changed if no sort already specified.
            if "sort" not in page_params:
                page_params["sort"] = "changed"

        next_url: Optional[str] = url
        use_params = True  # Only attach params on the first request;
                           # subsequent pages use the self-contained next URL.

        while next_url:
            try:
                response = self._get(
                    next_url,
                    params=page_params if use_params else None,
                )
            except requests.HTTPError as exc:
                logger.error(
                    "HTTP error paginating %s: %s", next_url, exc
                )
                raise
            except requests.RequestException as exc:
                logger.error(
                    "Request error paginating %s: %s", next_url, exc
                )
                raise

            data = response.get("data", [])
            if isinstance(data, list):
                yield from data
            elif isinstance(data, dict):
                # Single-resource response (e.g. fetching by UUID) — wrap it.
                yield data

            # Advance to next page via the links.next href.
            links = response.get("links", {})
            next_link = links.get("next")
            if next_link:
                next_url = (
                    next_link["href"]
                    if isinstance(next_link, dict)
                    else next_link
                )
                use_params = False  # next URL is self-contained
            else:
                next_url = None

    # ------------------------------------------------------------------
    # Private: low-level GET
    # ------------------------------------------------------------------

    def _get(
        self,
        url: str,
        params: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Perform a GET request and return the parsed JSON body.

        Parameters
        ----------
        url:
            Absolute URL to request.
        params:
            Optional query parameters dict.

        Returns
        -------
        dict[str, Any]
            Parsed JSON response body.

        Raises
        ------
        requests.HTTPError
            For non-2xx HTTP responses.
        requests.RequestException
            For connection-level errors.
        """
        assert self._session is not None, "call connect() before _get()"
        resp = self._session.get(url, params=params, timeout=60)
        resp.raise_for_status()
        return resp.json()  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # Private: helpers
    # ------------------------------------------------------------------

    def _resolve_media_file(
        self,
        media_item: dict[str, Any],
        included_by_id: dict[str, dict[str, Any]],
    ) -> Optional[dict[str, Any]]:
        """Find the ``file--file`` entity for a media resource.

        Checks the standard source field relationships in priority order:
        ``field_media_image`` then ``field_media_document``.

        Parameters
        ----------
        media_item:
            A single media resource dict from the ``data[]`` array.
        included_by_id:
            Map of ``id`` → resource dict built from the ``included[]`` array
            of the same JSON:API response page.

        Returns
        -------
        dict[str, Any] | None
            The matched ``file--file`` resource dict, or ``None`` if the
            file could not be resolved from the included side-loads.
        """
        relationships = media_item.get("relationships", {})
        for field_name in ("field_media_image", "field_media_document"):
            rel = relationships.get(field_name, {})
            rel_data = rel.get("data")
            if not rel_data:
                continue
            # data may be a list or a single object
            if isinstance(rel_data, list):
                if not rel_data:
                    continue
                file_ref = rel_data[0]
            else:
                file_ref = rel_data

            file_id: Optional[str] = file_ref.get("id") if isinstance(file_ref, dict) else None
            if file_id and file_id in included_by_id:
                return included_by_id[file_id]

        return None

    def _require_connected(self) -> None:
        """Raise RuntimeError if connect() has not been called.

        Raises
        ------
        RuntimeError
            If ``_session`` is None (i.e. ``connect()`` was never called).
        """
        if self._session is None:
            raise RuntimeError(
                "DrupalSourceConnector.connect() must be called before "
                "fetching data via DrupalSourceConnector."
            )
