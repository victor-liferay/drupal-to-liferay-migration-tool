"""
connectors/liferay.py
---------------------
Liferay DXP target connector for the Drupal → Liferay migration tool.

Implements :class:`migrator.pipeline.TargetConnector` for Liferay DXP 2026.Q1
(and compatible quarterly releases).  All Liferay Headless API interactions are
encapsulated here; the pipeline itself has no HTTP dependency.

Supported entity types
----------------------
* ``taxonomy_vocabulary``    → Taxonomy Vocabulary (headless-admin-taxonomy)
* ``taxonomy_term``          → Taxonomy Category  (headless-admin-taxonomy)
* ``user``                   → User Account       (headless-admin-user)
* ``file``                   → Document & Media   (headless-delivery, multipart)
* ``media__image``           → Document & Media   (headless-delivery, multipart)
* ``media__document``        → Document & Media   (headless-delivery, multipart)
* ``node__article``          → Structured Content or Object Entry
* ``node__page``             → Structured Content or Object Entry
* ``node__*``                → Structured Content or Object Entry
* ``menu_link_content__*``   → Navigation Menu / Menu Item (headless-delivery)

Dependencies
------------
* ``requests`` (stdlib + requests only — no third-party HTTP libraries)
"""

from __future__ import annotations

import io
import json
import logging
import mimetypes
import re
import time
from typing import Any, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from migrator.config import MigrationConfig
from migrator.pipeline import TargetConnector

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Entity-type → list-endpoint mapping (used by entity_exists)
# ---------------------------------------------------------------------------

#: Maps logical entity types to their Liferay OData-filterable list endpoints.
#: Endpoints that contain ``{site_id}`` are formatted at call time.
_LIST_ENDPOINTS: dict[str, str] = {
    "object_definition": "/o/object-admin/v1.0/object-definitions",
    "ddm_structure": "/o/headless-delivery/v1.0/sites/{site_id}/content-structures",
    "picklist": "/o/headless-admin-list-type/v1.0/list-type-definitions",
    "taxonomy_vocabulary": (
        "/o/headless-admin-taxonomy/v1.0/sites/{site_id}/taxonomy-vocabularies"
    ),
    "taxonomy_term": (
        "/o/headless-admin-taxonomy/v1.0/taxonomy-vocabularies/0/taxonomy-categories"
    ),
    "user": "/o/headless-admin-user/v1.0/user-accounts",
    "file": "/o/headless-delivery/v1.0/sites/{site_id}/documents",
    "media__image": "/o/headless-delivery/v1.0/sites/{site_id}/documents",
    "media__document": "/o/headless-delivery/v1.0/sites/{site_id}/documents",
    "node__article": "/o/headless-delivery/v1.0/sites/{site_id}/structured-contents",
    "node__page": "/o/headless-delivery/v1.0/sites/{site_id}/structured-contents",
    "menu_link_content__menu_link_content": (
        "/o/headless-delivery/v1.0/sites/{site_id}/navigation-menus"
    ),
}

#: Entity types that the Site Initializer is responsible for provisioning.
#: For these types the connector resolves IDs by externalReferenceCode and
#: never attempts to create them via the Headless API (which is unreliable
#: on 2026.Q1 LTS — the original motivation for the SI architecture).
_SI_MANAGED_TYPES: frozenset[str] = frozenset(
    {"object_definition", "ddm_structure", "picklist"}
)

# Batch Engine task poll settings
_BATCH_POLL_INTERVAL_SECS: float = 2.0
_BATCH_POLL_TIMEOUT_SECS: float = 120.0


class LiferayTargetConnector(TargetConnector):
    """Writes Drupal entities to Liferay DXP via its Headless REST APIs.

    Parameters
    ----------
    config:
        Populated :class:`~migrator.config.MigrationConfig`.  The connector
        reads ``liferay_url``, ``liferay_user``, ``liferay_password``, and
        ``liferay_site_id`` from this object.

    Attributes
    ----------
    _session:
        Active :class:`requests.Session` with auth and retry adapter mounted.
        ``None`` until :meth:`connect` is called.
    _menu_cache:
        In-memory mapping of ``externalReferenceCode → menu_id`` to avoid
        creating duplicate navigation menus within a single run.
    """

    def __init__(self, config: MigrationConfig) -> None:
        self._config = config
        self._session: Optional[requests.Session] = None
        # Cache: menu ERC → Liferay navigation-menu ID (int)
        self._menu_cache: dict[str, int] = {}
        # Cache: folder path → Liferay document-folder ID (int)
        # Key format: "images/2024" (forward-slash separated, no leading slash)
        self._folder_cache: dict[str, int] = {}
        # Cache: Liferay role name (lowercase) → role ID (int)
        self._role_cache: dict[str, int] = {}
        # Cache: menu item ERC → Liferay navigation-menu-item ID (int)
        # Used to resolve parentNavigationMenuItemId for child items.
        self._menu_item_cache: dict[str, int] = {}
        # Buffer: menu ERC → ordered list of item payloads (insertion order = BFS)
        # Used to build the full navigationMenuItems tree and PUT in one call.
        self._menu_item_buffer: dict[str, list[dict[str, Any]]] = {}
        # Cache: Basic Web Content structure ID (discovered on first use)
        self._basic_web_content_structure_id: Optional[str] = None

    # ------------------------------------------------------------------
    # TargetConnector interface — public methods
    # ------------------------------------------------------------------

    def connect(self) -> None:
        """Create a :class:`requests.Session`, configure auth and retries, and
        verify connectivity by calling ``/o/headless-admin-user/v1.0/my-user-account``.

        Raises
        ------
        ConnectionError
            If the verification request fails (network error, bad credentials,
            or an unexpected HTTP status code).
        """
        session = requests.Session()
        session.auth = (self._config.liferay_user, self._config.liferay_password)
        session.headers.update(
            {
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
        )

        # Retry adapter: 3 retries on 5xx only; do NOT retry 4xx errors.
        retry = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=[500, 502, 503, 504],
            allowed_methods=["GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"],
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("http://", adapter)
        session.mount("https://", adapter)

        self._session = session

        # Verify credentials
        verify_url = (
            f"{self._config.liferay_base_url}"
            "/o/headless-admin-user/v1.0/my-user-account"
        )
        try:
            resp = self._session.get(verify_url, timeout=30)
        except requests.RequestException as exc:
            raise ConnectionError(
                f"Failed to connect to Liferay at {self._config.liferay_base_url}: {exc}"
            ) from exc

        if not resp.ok:
            raise ConnectionError(
                f"Liferay connectivity check failed — "
                f"HTTP {resp.status_code}: {resp.text[:300]}"
            )

        logger.info(
            "Connected to Liferay at %s (user: %s)",
            self._config.liferay_base_url,
            self._config.liferay_user,
        )

    def create_entity(self, entity_type: str, data: dict[str, Any]) -> str:
        """Route *data* to the correct private method based on *entity_type*.

        Parameters
        ----------
        entity_type:
            Logical Drupal entity type (e.g. ``"taxonomy_term"``).
        data:
            Mapped payload from the :class:`~migrator.pipeline.FieldMapper`.

        Returns
        -------
        str
            Liferay entity ID as a string.

        Raises
        ------
        RuntimeError
            On non-recoverable API errors.
        ValueError
            If *entity_type* is not recognised.
        """
        if entity_type == "object_definition":
            return self._create_object_definition(data)

        if entity_type == "ddm_structure":
            return self._create_ddm_structure(data)

        if entity_type == "taxonomy_vocabulary":
            return self._create_vocabulary(data)

        if entity_type == "taxonomy_term":
            return self._create_category(data)

        if entity_type == "user":
            return self._create_user(data)

        if entity_type in ("file", "media__image", "media__document"):
            return self._upload_document(data)

        if entity_type in ("node__article", "node__page") or entity_type.startswith(
            "node__"
        ):
            if data.get("_target_type") == "object":
                return self._create_object_entry(data)
            return self._create_structured_content(data)

        if entity_type == "menu_link_content__menu_link_content":
            return self._create_menu_item(data)

        raise ValueError(
            f"Unsupported entity_type for LiferayTargetConnector: {entity_type!r}"
        )

    def entity_exists(self, entity_type: str, external_ref: str) -> bool:
        """Check whether *external_ref* already exists in Liferay.

        Uses OData ``$filter=externalReferenceCode eq '...'`` on the
        appropriate list endpoint.  Returns ``False`` on 404 (e.g. when the
        vocabulary/object hasn't been created yet) or any network error that
        doesn't raise.

        Parameters
        ----------
        entity_type:
            Logical entity type.
        external_ref:
            The ``externalReferenceCode`` value to search for.

        Returns
        -------
        bool
            ``True`` when ``totalCount > 0`` in the response.
        """
        # DDM Structures are imported by the SI from legacy XML files that
        # have no externalReferenceCode field, so the content-structures
        # endpoint rejects the OData ERC filter outright (it raises
        # InvalidFilterException).  Resolution must go through the same
        # name/key matching path as ``resolve_id_by_erc``.
        if entity_type == "ddm_structure":
            return self._get_ddm_structure_id_by_erc(external_ref) is not None

        endpoint_template = _LIST_ENDPOINTS.get(entity_type)
        if endpoint_template is None:
            # For unknown / object-entry types we cannot know the endpoint;
            # conservatively report as not existing so create_entity is called.
            logger.debug(
                "entity_exists: no list endpoint for entity_type=%r, returning False",
                entity_type,
            )
            return False

        endpoint = endpoint_template.format(site_id=self._config.liferay_site_id)
        url = f"{self._config.liferay_base_url}{endpoint}"
        params = {
            "filter": f"externalReferenceCode eq '{external_ref}'",
            "pageSize": 1,
            "fields": "id,externalReferenceCode",
        }
        try:
            response_data = self._get(url, params=params)
            total_count = response_data.get("totalCount", 0)
            return int(total_count) > 0
        except RuntimeError as exc:
            # A 404 here means the parent resource (e.g. vocabulary) doesn't
            # exist; treat it the same as "entity not found".
            logger.debug(
                "entity_exists lookup failed for %r / %r: %s",
                entity_type,
                external_ref,
                exc,
            )
            return False

    def resolve_id_by_erc(
        self,
        entity_type: str,
        external_ref: str,
    ) -> Optional[str]:
        """Public façade for ``externalReferenceCode`` → Liferay ID resolution.

        This is the primary entry point used by Site-Initializer-aware code
        (mappers and the IN-05 pre-flight validator) to translate a known ERC
        into the numeric ID Liferay assigned when the SI deployed the schema.

        Supports the SI-managed types declared in ``_SI_MANAGED_TYPES``
        (``object_definition``, ``ddm_structure``, ``picklist``) plus any
        type listed in ``_LIST_ENDPOINTS``.

        Parameters
        ----------
        entity_type:
            Logical entity type (e.g. ``"object_definition"``).
        external_ref:
            The ``externalReferenceCode`` to look up.

        Returns
        -------
        Optional[str]
            The Liferay ID as a string, or ``None`` when the ERC is not
            found.  Network errors are swallowed and reported as ``None``.
        """
        if entity_type == "object_definition":
            return self._get_object_definition_id_by_erc(external_ref)
        if entity_type == "ddm_structure":
            # The Site Initializer's legacy DDM XML format has no
            # externalReferenceCode field, so the
            # /content-structures endpoint cannot filter by ERC (it
            # rejects the filter with InvalidFilterException). Resolve
            # by matching the canonical ``drupal-ddm-{machine_name}``
            # ERC pattern against the structure's name/key instead.
            return self._get_ddm_structure_id_by_erc(external_ref)
        return self._get_id_by_erc(entity_type, external_ref)

    # ------------------------------------------------------------------
    # Private entity-creation methods
    # ------------------------------------------------------------------

    def _create_object_definition(self, data: dict[str, Any]) -> str:
        """Resolve a Site-Initializer-provisioned Object Definition by ERC.

        Since IN-04, the connector no longer creates Object Definitions via
        the Headless API.  Object Definitions are deployed by the
        ``drupal-schema`` Site Initializer Client Extension and Liferay
        publishes them automatically during startup.  This method's job is
        purely to translate the canonical ERC (``drupal-object-{bundle}``)
        into the Liferay numeric ID that subsequent Object-Entry POSTs need.

        Returns
        -------
        str
            The Liferay Object Definition ID (numeric, as a string).

        Raises
        ------
        RuntimeError
            When the ERC cannot be resolved.  This usually means the
            Site Initializer hasn't been deployed yet — see
            ``docs/site-initializer-architecture.md`` for the deploy
            procedure (``blade gw deploy`` from the SI's directory).
        """
        erc = data.get("externalReferenceCode")
        if not erc:
            raise RuntimeError(
                "Object Definition payload is missing 'externalReferenceCode' — "
                "cannot resolve via Site Initializer."
            )

        existing_id = self._get_object_definition_id_by_erc(erc)
        if existing_id is None:
            raise RuntimeError(
                f"Object Definition with externalReferenceCode={erc!r} not found "
                "in Liferay. Deploy the Site Initializer client extension before "
                "running the data migration (see docs/site-initializer-architecture.md)."
            )

        logger.debug(
            "Resolved Object Definition %r → id=%s (Site Initializer)",
            erc,
            existing_id,
        )
        return existing_id

    def _create_ddm_structure(self, data: dict[str, Any]) -> str:
        """Resolve a Site-Initializer-provisioned DDM Structure by ERC.

        Since IN-04, the connector no longer attempts to create DDM Structures
        via the Headless API.  Structures are deployed by the ``drupal-schema``
        Site Initializer Client Extension as ``ddm-structures/*.xml`` legacy
        DDM XML files which Liferay imports during the SI run (see G1 in
        ``CHANGELOG.md`` and the architecture doc — the older
        ``content-structures/*.json`` shape is silently ignored by
        ``BundleSiteInitializer.addOrUpdateDDMStructures``).

        Because the legacy XML format has no ``externalReferenceCode``
        field, lookup goes through
        :meth:`_get_ddm_structure_id_by_erc`, which matches the canonical
        ``drupal-ddm-{machine_name}`` ERC against the structure's
        key/name rather than via OData filter.

        Resolution order:

        1. Look up by canonical ERC (``drupal-ddm-{bundle}``) on the
           site-scoped ``content-structures`` endpoint by matching
           against ``key``, ``ddmStructureKey``, ``name``, or
           ``name_i18n.en_US``.
        2. If not found AND ``config.liferay_strict_si`` is False, fall back
           to the pre-installed "Basic Web Content" structure — useful for
           partial migrations and demos where the SI hasn't been deployed
           for every bundle yet.
        3. If not found AND strict mode is on, raise — the user needs to
           deploy the SI before running the data import.

        Returns
        -------
        str
            The Liferay ``contentStructureId`` (numeric, as a string).
        """
        erc = data.get("externalReferenceCode")
        if not erc:
            raise RuntimeError(
                "DDM Structure payload is missing 'externalReferenceCode' — "
                "cannot resolve via Site Initializer."
            )

        existing_id = self._get_ddm_structure_id_by_erc(erc)
        if existing_id is not None:
            logger.debug(
                "Resolved DDM Structure %r → id=%s (Site Initializer)",
                erc,
                existing_id,
            )
            return existing_id

        # Strict mode: refuse to fall back silently.
        if getattr(self._config, "liferay_strict_si", True):
            raise RuntimeError(
                f"DDM Structure with externalReferenceCode={erc!r} not found "
                "in Liferay. Deploy the Site Initializer client extension "
                "before running the data migration, or set "
                "'liferay_strict_si: false' in your config to fall back to "
                "Basic Web Content."
            )

        # Soft fallback: pre-installed Basic Web Content (legacy behaviour).
        if self._basic_web_content_structure_id is None:
            self._basic_web_content_structure_id = self._discover_basic_web_content_id()
        if self._basic_web_content_structure_id is None:
            raise RuntimeError(
                f"DDM Structure {erc!r} not found in Liferay and the "
                "'Basic Web Content' fallback is unavailable. Deploy the "
                "Site Initializer client extension."
            )
        logger.warning(
            "DDM Structure %r not found in Liferay (Site Initializer not "
            "deployed for this bundle?) — falling back to Basic Web Content "
            "id=%s.  Set 'liferay_strict_si: true' to make this a hard error.",
            erc,
            self._basic_web_content_structure_id,
        )
        return self._basic_web_content_structure_id

    def _discover_basic_web_content_id(self) -> Optional[str]:
        """Return the ID of the 'Basic Web Content' DDM structure.

        Queries the data-engine endpoint (no site filter) and looks for an entry
        whose name contains 'basic' (case-insensitive).
        """
        url = (
            f"{self._config.liferay_base_url}"
            "/o/data-engine/v2.0/data-definitions/by-content-type/journal"
        )
        try:
            resp = self._get(url, params={"pageSize": 100})
        except RuntimeError as exc:
            logger.warning("Could not list journal data definitions: %s", exc)
            return None
        for item in resp.get("items", []):
            name = item.get("name", {})
            name_values = name.values() if isinstance(name, dict) else [str(name)]
            if any("basic" in v.lower() for v in name_values):
                return str(item["id"])
        return None

    def _create_vocabulary(self, data: dict[str, Any]) -> str:
        """Create a Taxonomy Vocabulary under the configured site.

        POST /o/headless-admin-taxonomy/v1.0/sites/{site_id}/taxonomy-vocabularies

        Returns the new vocabulary ID as a string.
        """
        url = (
            f"{self._config.liferay_base_url}"
            f"/o/headless-admin-taxonomy/v1.0/sites"
            f"/{self._config.liferay_site_id}/taxonomy-vocabularies"
        )
        body: dict[str, Any] = {
            "name": data["name"],
            "externalReferenceCode": data["externalReferenceCode"],
        }
        # Optional fields forwarded when present
        for optional_key in ("description", "multiValued", "viewableBy", "name_i18n"):
            if optional_key in data:
                body[optional_key] = data[optional_key]

        try:
            response = self._post(url, json=body)
        except _ConflictError:
            # 409 — vocabulary already exists; retrieve the existing record's ID.
            logger.debug(
                "Vocabulary %r already exists (409) — resolving existing id", data["name"]
            )
            existing_id = self._get_id_by_erc("taxonomy_vocabulary", data["externalReferenceCode"])
            if existing_id:
                return existing_id
            raise RuntimeError(
                f"Vocabulary {data['name']!r} already exists but could not be resolved by ERC"
            )
        vocab_id = str(response["id"])
        logger.debug(
            "Created vocabulary %r → Liferay id=%s", data["name"], vocab_id
        )
        return vocab_id

    def _create_category(self, data: dict[str, Any]) -> str:
        """Create a Taxonomy Category, optionally nested under a parent.

        Routes to:
        * ``/taxonomy-categories/{parentId}/taxonomy-categories``
          when ``data["parentId"]`` is set.
        * ``/taxonomy-vocabularies/{vocabularyId}/taxonomy-categories``
          otherwise.

        Returns the new category ID as a string.
        """
        parent_id = data.get("parentId")
        if parent_id:
            url = (
                f"{self._config.liferay_base_url}"
                f"/o/headless-admin-taxonomy/v1.0"
                f"/taxonomy-categories/{parent_id}/taxonomy-categories"
            )
        else:
            vocabulary_id = data["vocabularyId"]
            url = (
                f"{self._config.liferay_base_url}"
                f"/o/headless-admin-taxonomy/v1.0"
                f"/taxonomy-vocabularies/{vocabulary_id}/taxonomy-categories"
            )

        body: dict[str, Any] = {
            "name": data["name"],
            "externalReferenceCode": data["externalReferenceCode"],
        }
        for optional_key in (
            "description",
            "taxonomyVocabularyId",
            "name_i18n",
            "description_i18n",
        ):
            if optional_key in data:
                body[optional_key] = data[optional_key]

        try:
            response = self._post(url, json=body)
        except (_ConflictError, RuntimeError) as exc:
            is_conflict = isinstance(exc, _ConflictError)
            is_erc_in_use = isinstance(exc, RuntimeError) and "external reference code is already in use" in str(exc).lower()
            if is_conflict or is_erc_in_use:
                # Try ERC-based lookup first
                existing_id = self._get_category_id_by_erc(
                    data["externalReferenceCode"],
                    data.get("vocabularyId", ""),
                )
                if existing_id:
                    logger.debug(
                        "Category %r conflict — resolved existing id=%s",
                        data["name"],
                        existing_id,
                    )
                    return existing_id
                # Fallback: find by name in the vocabulary
                if data.get("vocabularyId"):
                    existing_id = self._get_category_id_by_name(
                        data["name"],
                        str(data["vocabularyId"]),
                        data.get("parentId"),
                    )
                    if existing_id:
                        logger.debug(
                            "Category %r conflict — resolved by name, id=%s",
                            data["name"],
                            existing_id,
                        )
                        return existing_id
                raise RuntimeError(
                    f"Category {data['name']!r} conflict but could not be resolved by ERC or name: {exc}"
                )
            raise
        category_id = str(response["id"])
        logger.debug(
            "Created category %r (parent=%s) → Liferay id=%s",
            data["name"],
            parent_id,
            category_id,
        )
        return category_id

    def _create_user(self, data: dict[str, Any]) -> str:
        """Create a User Account in Liferay.

        On HTTP 409 (user already exists), logs a warning and fetches the
        existing user's ID via :meth:`entity_exists`.

        Returns the user ID as a string.

        Raises
        ------
        RuntimeError
            On any non-409 error response.
        """
        url = (
            f"{self._config.liferay_base_url}"
            "/o/headless-admin-user/v1.0/user-accounts"
        )
        body: dict[str, Any] = {
            "givenName": data["givenName"],
            "familyName": data["familyName"],
            "emailAddress": data["emailAddress"],
            "alternateName": data["alternateName"],
            "externalReferenceCode": data["externalReferenceCode"],
        }
        # Optional user fields
        for optional_key in (
            "password",
            "jobTitle",
            "languageId",
            "birthDate",
        ):
            if optional_key in data:
                body[optional_key] = data[optional_key]

        try:
            response = self._post(url, json=body)
        except _ConflictError:
            # 409 — user already exists; retrieve the existing record's ID.
            erc = data["externalReferenceCode"]
            logger.warning(
                "User already exists (externalReferenceCode=%r); retrieving existing ID.",
                erc,
            )
            existing_id = self._get_id_by_erc("user", erc)
            if existing_id is None:
                # Fallback: look up by email directly
                existing_id = self._get_user_id_by_email(data["emailAddress"])
            if existing_id is None:
                raise RuntimeError(
                    f"User with externalReferenceCode={erc!r} / "
                    f"email={data['emailAddress']!r} already exists but "
                    "could not be retrieved."
                )
            logger.debug(
                "Retrieved existing user id=%s for erc=%r", existing_id, erc
            )
            return str(existing_id)

        user_id = str(response["id"])
        logger.debug(
            "Created user %r → Liferay id=%s", data.get("emailAddress"), user_id
        )

        # Assign roles if the mapper resolved any.
        roles: list[str] = data.get("_roles", [])
        for role_name in roles:
            self._assign_role_to_user(user_id, role_name)

        return user_id

    # Liferay roles that are either auto-managed by the platform or
    # privileged enough that the headless association endpoint refuses to
    # assign them via REST in 2026.Q1.1 LTS. We skip them with an INFO
    # log so the operator can promote users manually via Control Panel
    # if they really want to. Most of these are also part of the
    # default install and every authenticated user inherits ``User``
    # automatically — assigning it would be redundant anyway.
    _ROLE_ASSIGNMENT_SKIPLIST: frozenset[str] = frozenset({
        "Administrator",
        "Power User",
        "User",
        "Guest",
        "Owner",
    })

    def _assign_role_to_user(self, user_id: str, role_name: str) -> None:
        """Assign a Liferay role to a user account.

        Looks up the role ID by name (with caching), then POSTs to the
        ``/roles/{roleId}/association/user-accounts/{userId}`` endpoint.

        For privileged or auto-managed roles
        (:attr:`_ROLE_ASSIGNMENT_SKIPLIST`) we short-circuit because the
        REST endpoint either refuses with HTTP 404 (Administrator,
        Power User on 2026.Q1.1 LTS) or the assignment is implicit in
        every authenticated session (User, Guest). If a user really
        needs to be promoted to one of those, do it via Site
        Administration → Users → Assign roles after the migration.

        Parameters
        ----------
        user_id:
            Liferay user account ID (numeric, as string).
        role_name:
            Liferay role name, e.g. ``"Administrator"`` or ``"Power User"``.
        """
        if role_name in self._ROLE_ASSIGNMENT_SKIPLIST:
            logger.info(
                "Skipping platform-managed role %r for user %s — assign "
                "manually via Control Panel if required.",
                role_name,
                user_id,
            )
            return

        role_id = self._get_role_id_by_name(role_name)
        if role_id is None:
            logger.info(
                "Role %r not found in Liferay — skipping assignment for "
                "user %s. Define it in Liferay or update user_role_map "
                "in config.yaml to point at an existing role.",
                role_name,
                user_id,
            )
            return

        url = (
            f"{self._config.liferay_base_url}"
            f"/o/headless-admin-user/v1.0"
            f"/roles/{role_id}/association/user-accounts/{user_id}"
        )
        assert self._session is not None
        resp = self._session.post(url, timeout=30)
        if resp.status_code in (200, 204):
            logger.debug("Assigned role %r to user %s", role_name, user_id)
            return
        if resp.status_code == 409:
            # Role already assigned — treat as success (idempotent re-runs).
            logger.debug(
                "Role %r already assigned to user %s (HTTP 409 — idempotent).",
                role_name,
                user_id,
            )
            return
        # Anything else is unexpected: still INFO (not WARNING) because the
        # migration is not blocked, but include enough context so the
        # operator can decide whether to act.
        logger.info(
            "Role assignment for user=%s role=%r returned HTTP %s — "
            "continuing without it. Body: %s",
            user_id,
            role_name,
            resp.status_code,
            resp.text[:200],
        )

    def _get_role_id_by_name(self, role_name: str) -> Optional[int]:
        """Return the Liferay role ID for *role_name*, or ``None`` if not found.

        Results are cached in ``_role_cache`` (case-insensitive key).
        """
        cache_key = role_name.lower()
        if cache_key in self._role_cache:
            return self._role_cache[cache_key]

        url = f"{self._config.liferay_base_url}/o/headless-admin-user/v1.0/roles"
        assert self._session is not None
        try:
            resp = self._session.get(
                url,
                params={"filter": f"name eq '{role_name}'"},
                timeout=30,
            )
            resp.raise_for_status()
            items = resp.json().get("items", [])
            if items:
                role_id = int(items[0]["id"])
                self._role_cache[cache_key] = role_id
                return role_id
        except Exception as exc:
            logger.warning("Could not look up role %r: %s", role_name, exc)
        return None

    def _upload_document(self, data: dict[str, Any]) -> str:
        """Upload a binary file to Liferay Documents & Media.

        Uses ``multipart/form-data`` with two parts:

        * ``file``     — the binary content
        * ``document`` — JSON metadata (title, externalReferenceCode, optional folderId)

        If the payload contains ``_folder_path`` (e.g. ``"images/2024"``), the
        corresponding Document Folder hierarchy is created automatically (via
        :meth:`_get_or_create_folder`) and the document is placed inside it.

        The ``Content-Type`` header for the overall request is omitted from
        ``session.headers`` before this call so that ``requests`` can set it
        together with the multipart boundary.  The session default is restored
        afterwards.

        Returns the new document ID as a string.
        """
        site_id = self._config.liferay_site_id

        # Resolve folder: prefer explicit folderId, then _folder_path.
        folder_id: Optional[int] = data.get("folderId") or data.get("documentFolderId")
        if folder_id is None:
            folder_path: str = data.get("_folder_path", "") or ""
            if folder_path:
                folder_id = self._get_or_create_folder(folder_path)

        if folder_id:
            url = (
                f"{self._config.liferay_base_url}"
                f"/o/headless-delivery/v1.0"
                f"/document-folders/{folder_id}/documents"
            )
        else:
            url = (
                f"{self._config.liferay_base_url}"
                f"/o/headless-delivery/v1.0/sites/{site_id}/documents"
            )

        filename: str = data.get("_filename", "upload")
        file_bytes: bytes = data["_file_bytes"]
        mime_type, _ = mimetypes.guess_type(filename)
        if mime_type is None:
            mime_type = "application/octet-stream"

        document_metadata: dict[str, Any] = {
            "title": data.get("title", filename),
            "externalReferenceCode": data["externalReferenceCode"],
        }
        for optional_key in (
            "description",
            "keywords",
            "taxonomyCategoryIds",
            "viewableBy",
            "fileName",
        ):
            if optional_key in data:
                document_metadata[optional_key] = data[optional_key]

        files = {
            "file": (filename, io.BytesIO(file_bytes), mime_type),
            "document": (
                None,
                json.dumps(document_metadata),
                "application/json",
            ),
        }

        response = self._post(url, files=files)
        doc_id = str(response["id"])
        logger.debug(
            "Uploaded document %r → Liferay id=%s (folder_id=%s)",
            filename, doc_id, folder_id,
        )
        return doc_id

    def _get_or_create_folder(self, folder_path: str) -> int:
        """Return the Liferay Document Folder ID for *folder_path*, creating it if absent.

        *folder_path* is a forward-slash–separated relative path, e.g.
        ``"images/2024"``.  Each segment is created as a child of the previous
        one, rooted at the site's default Documents folder (parent ID = 0).

        Results are cached in ``self._folder_cache`` so repeated calls for the
        same path require only one Liferay round-trip.

        Parameters
        ----------
        folder_path:
            Slash-separated path relative to the D&M root, e.g. ``"images/2024"``.

        Returns
        -------
        int
            Liferay document-folder ID of the leaf folder.
        """
        if folder_path in self._folder_cache:
            return self._folder_cache[folder_path]

        site_id = self._config.liferay_site_id
        segments = [s for s in folder_path.split("/") if s]
        parent_id: int = 0  # 0 = site root for D&M
        accumulated = ""

        for segment in segments:
            accumulated = f"{accumulated}/{segment}" if accumulated else segment
            if accumulated in self._folder_cache:
                parent_id = self._folder_cache[accumulated]
                continue

            erc = f"drupal-folder-{accumulated.replace('/', '-')}"
            body: dict[str, Any] = {
                "name": segment,
                "externalReferenceCode": erc,
            }
            if parent_id:
                body["parentDocumentFolderId"] = parent_id

            if parent_id:
                create_url = (
                    f"{self._config.liferay_base_url}"
                    f"/o/headless-delivery/v1.0"
                    f"/document-folders/{parent_id}/document-folders"
                )
            else:
                create_url = (
                    f"{self._config.liferay_base_url}"
                    f"/o/headless-delivery/v1.0/sites/{site_id}/document-folders"
                )

            try:
                resp = self._post(create_url, json=body)
                folder_id = int(resp["id"])
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code == 409:
                    # Folder already exists — look it up by ERC.
                    folder_id = self._get_folder_id_by_erc(erc, site_id)
                else:
                    raise

            self._folder_cache[accumulated] = folder_id
            parent_id = folder_id
            logger.debug(
                "Document folder %r → Liferay id=%s", accumulated, folder_id
            )

        return parent_id

    def _get_folder_id_by_erc(self, erc: str, site_id: int) -> int:
        """Resolve a document folder's Liferay ID by its ``externalReferenceCode``."""
        url = (
            f"{self._config.liferay_base_url}"
            f"/o/headless-delivery/v1.0/sites/{site_id}/document-folders"
        )
        assert self._session is not None
        resp = self._session.get(
            url,
            params={"filter": f"externalReferenceCode eq '{erc}'"},
            timeout=30,
        )
        resp.raise_for_status()
        items = resp.json().get("items", [])
        if not items:
            raise RuntimeError(
                f"Document folder with ERC {erc!r} not found after 409 conflict"
            )
        return int(items[0]["id"])

    def _create_structured_content(self, data: dict[str, Any]) -> str:
        """Create a Web Content Article (Structured Content) under the site.

        POST /o/headless-delivery/v1.0/sites/{site_id}/structured-contents

        Returns the new article ID as a string.
        """
        url = (
            f"{self._config.liferay_base_url}"
            f"/o/headless-delivery/v1.0/sites"
            f"/{self._config.liferay_site_id}/structured-contents"
        )
        if "contentStructureId" not in data:
            raise RuntimeError(
                f"contentStructureId not resolved for node {data.get('externalReferenceCode')!r} "
                "— ensure ddm_structure runs successfully before node__article/node__page"
            )
        # Normalise contentFields against the target structure.
        #
        # Two regimes:
        #   * Legacy / non-strict mode (``liferay_strict_si=False``):
        #     content is pushed into Liferay's built-in "Basic Web Content"
        #     structure, which only has ``content`` and ``summary`` fields.
        #     We rename ``body → content`` and drop everything else so the
        #     payload validates.
        #   * Strict SI mode (``liferay_strict_si=True``, the default):
        #     the structure was provisioned by the Site Initializer and its
        #     fields match the Drupal field names (``body``, ``field_image``,
        #     ``field_tags``…). The mapper already emits them with the right
        #     names, so we forward the array verbatim. Renaming ``body`` to
        #     ``content`` here would push Liferay onto a non-existent field
        #     and trigger HTTP 400 "Unable to get content field value for
        #     'content' for content structure N".
        raw_fields: list[dict[str, Any]] = data.get("contentFields", [])
        if getattr(self._config, "liferay_strict_si", True):
            normalized_fields: list[dict[str, Any]] = list(raw_fields)
        else:
            normalized_fields = []
            for cf in raw_fields:
                cf_name = cf.get("name", "")
                if cf_name == "body":
                    normalized_fields.append({**cf, "name": "content"})
                elif cf_name in ("content", "summary"):
                    normalized_fields.append(cf)
                # All other field_* fields not present in Basic Web Content → skip.
        body: dict[str, Any] = {
            "title": data["title"],
            "contentStructureId": data["contentStructureId"],
            "contentFields": normalized_fields,
            "externalReferenceCode": data["externalReferenceCode"],
        }
        for optional_key in (
            "description",
            "friendlyUrlPath",
            "datePublished",
            "keywords",
            "taxonomyCategoryIds",
            "structuredContentFolderId",
            "title_i18n",
            "description_i18n",
        ):
            if optional_key in data:
                body[optional_key] = data[optional_key]

        try:
            response = self._post(url, json=body)
        except (_ConflictError, RuntimeError) as exc:
            is_conflict = isinstance(exc, _ConflictError)
            is_erc_in_use = (
                isinstance(exc, RuntimeError)
                and "external reference code is already in use" in str(exc).lower()
            )
            if is_conflict or is_erc_in_use:
                # Content already exists from a previous run — resolve by ERC.
                # The OData filter on structured-contents doesn't support ERC;
                # use the site-scoped by-external-reference-code path instead.
                erc = data["externalReferenceCode"]
                site_id = self._config.liferay_site_id
                erc_url = (
                    f"{self._config.liferay_base_url}"
                    f"/o/headless-delivery/v1.0/sites/{site_id}"
                    f"/structured-contents/by-external-reference-code/{erc}"
                )
                try:
                    resp = self._get(erc_url)
                    existing_id = str(resp["id"])
                    logger.debug(
                        "Structured content %r already exists — resolved id=%s",
                        erc,
                        existing_id,
                    )
                    return existing_id
                except RuntimeError:
                    pass
                raise RuntimeError(
                    f"Structured content {erc!r} conflict but could not be resolved by ERC: {exc}"
                )
            raise
        content_id = str(response["id"])
        logger.debug(
            "Created structured content %r → Liferay id=%s",
            data.get("title"),
            content_id,
        )
        # In Liferay 2026.Q1, contentFields data is not persisted during POST creation.
        # A subsequent PATCH is required to store the field values.
        if normalized_fields:
            patch_url = (
                f"{self._config.liferay_base_url}"
                f"/o/headless-delivery/v1.0/structured-contents/{content_id}"
            )
            try:
                self._patch(patch_url, json={"contentFields": normalized_fields})
            except RuntimeError as exc:
                logger.warning(
                    "Could not PATCH contentFields for structured content id=%s: %s",
                    content_id,
                    exc,
                )
        return content_id

    def _create_object_entry(self, data: dict[str, Any]) -> str:
        """Create an entry for a custom Liferay Object.

        The Object's REST context path is ``/o/c/{pluralObjectName}/``.
        ``pluralObjectName`` is read from ``data["_objectName"]``.

        All keys in *data* that do **not** start with ``_`` are included in
        the POST body.

        Returns the new entry ID as a string.
        """
        plural_object_name: str = data["_objectName"]
        url = (
            f"{self._config.liferay_base_url}/o/c/{plural_object_name}/"
        )

        # Strip internal pipeline keys (prefixed with _)
        body = {k: v for k, v in data.items() if not k.startswith("_")}

        response = self._post(url, json=body)
        entry_id = str(response["id"])
        logger.debug(
            "Created object entry in %r → Liferay id=%s",
            plural_object_name,
            entry_id,
        )
        return entry_id

    def _create_menu_item(self, data: dict[str, Any]) -> str:
        """Ensure a Navigation Menu exists, then add an item to it.

        Liferay 2026.Q1 does not expose a per-item POST endpoint.  Items are
        managed by PUT-ing the full ``navigationMenuItems`` tree on the parent
        menu resource.  This method buffers items in insertion (BFS) order and
        rebuilds the tree on every call, so the menu state is always consistent
        after each item is processed.

        Returns the Liferay navigation-menu-item ID as a string.
        """
        site_id = self._config.liferay_site_id
        menu_erc: str = data.get(
            "_menuExternalReferenceCode",
            f"menu-{data.get('_menuName', 'default')}",
        )
        menu_name: str = data.get("_menuName", menu_erc)

        # ---- 1. Ensure menu exists ----
        if menu_erc not in self._menu_cache:
            menu_id = self._get_or_create_navigation_menu(
                site_id=site_id,
                menu_name=menu_name,
                menu_erc=menu_erc,
            )
            self._menu_cache[menu_erc] = menu_id
        else:
            menu_id = self._menu_cache[menu_erc]

        # ---- 2. Build item payload and buffer it ----
        item_erc: str = data["externalReferenceCode"]
        parent_drupal_uuid: Optional[str] = data.get("_parent_id")
        parent_erc: Optional[str] = (
            f"drupal-menu-{parent_drupal_uuid}" if parent_drupal_uuid else None
        )

        # Resolve the URL for typeSettings
        url_value: str = data.get("link", data.get("url", "/"))

        item_payload: dict[str, Any] = {
            "externalReferenceCode": item_erc,
            "type": "url",
            "useCustomName": True,
            "typeSettings": {"url": url_value},
            "navigationMenuItems": [],  # children appended in later calls
        }
        if "name_i18n" in data:
            item_payload["name_i18n"] = data["name_i18n"]
        else:
            item_payload["name_i18n"] = {"en_US": data.get("name", item_erc)}

        # Store item with its parent ERC for tree-building
        self._menu_item_buffer.setdefault(menu_erc, []).append(
            {"payload": item_payload, "parent_erc": parent_erc}
        )

        # ---- 3. Rebuild full tree and PUT ----
        menu_url = (
            f"{self._config.liferay_base_url}"
            f"/o/headless-delivery/v1.0/navigation-menus/{menu_id}"
        )
        tree = self._build_menu_item_tree(menu_erc)
        put_body: dict[str, Any] = {"name": menu_name, "navigationMenuItems": tree}
        self._put(menu_url, json=put_body)

        # ---- 4. Resolve the ID of the newly added item ----
        # Liferay 2026.Q1 does not return externalReferenceCode in navigation menu
        # item GET responses.  Identify the newly added item by its URL instead.
        get_response = self._get(menu_url, params={"nestedFields": "navigationMenuItems"})
        item_id_int = self._find_item_id_by_url(
            get_response.get("navigationMenuItems", []), url_value
        )
        if item_id_int is None:
            raise RuntimeError(
                f"Menu item with url={url_value!r} not found in GET response for menu {menu_name!r}"
            )
        item_id = str(item_id_int)
        self._menu_item_cache[item_erc] = item_id_int

        logger.debug(
            "Upserted menu item %r in menu id=%s → item id=%s",
            data.get("name"),
            menu_id,
            item_id,
        )
        return item_id

    def _build_menu_item_tree(self, menu_erc: str) -> list[dict[str, Any]]:
        """Build a nested navigationMenuItems list from the flat buffer.

        Items in the buffer are in BFS order (parents before children), so a
        single pass is sufficient to build the tree.
        """
        buffered = self._menu_item_buffer.get(menu_erc, [])
        # Map ERC → payload copy (with empty children list ready to append to)
        by_erc: dict[str, dict[str, Any]] = {}
        roots: list[dict[str, Any]] = []

        for entry in buffered:
            item = dict(entry["payload"])
            item["navigationMenuItems"] = []  # fresh children list
            parent_erc = entry["parent_erc"]
            by_erc[item["externalReferenceCode"]] = item

            if parent_erc and parent_erc in by_erc:
                by_erc[parent_erc]["navigationMenuItems"].append(item)
            else:
                roots.append(item)

        return roots

    @staticmethod
    def _find_item_id_by_erc(
        items: list[dict[str, Any]],
        erc: str,
    ) -> Optional[int]:
        """Recursively find a navigation menu item ID by its ERC."""
        for item in items:
            if item.get("externalReferenceCode") == erc:
                return int(item["id"])
            found = LiferayTargetConnector._find_item_id_by_erc(
                item.get("navigationMenuItems", []), erc
            )
            if found is not None:
                return found
        return None

    @staticmethod
    def _find_item_id_by_url(
        items: list[dict[str, Any]],
        url: str,
    ) -> Optional[int]:
        """Recursively find a navigation menu item ID by its typeSettings URL.

        Liferay 2026.Q1 does not return ``externalReferenceCode`` in item GET
        responses, so we identify items by their URL instead.
        """
        for item in items:
            if item.get("typeSettings", {}).get("url") == url:
                return int(item["id"])
            found = LiferayTargetConnector._find_item_id_by_url(
                item.get("navigationMenuItems", []), url
            )
            if found is not None:
                return found
        return None

    # ------------------------------------------------------------------
    # Navigation menu helpers
    # ------------------------------------------------------------------

    def _get_or_create_navigation_menu(
        self,
        *,
        site_id: int,
        menu_name: str,
        menu_erc: str,
    ) -> int:
        """Return the ID of an existing Navigation Menu or create one.

        First checks Liferay for an existing menu with *menu_erc*.  If not
        found, creates a new menu via POST.

        Returns the integer menu ID.
        """
        # Check whether the menu already exists
        existing_id = self._get_id_by_erc("menu_link_content__menu_link_content", menu_erc)
        if existing_id is not None:
            logger.debug(
                "Re-using existing navigation menu id=%s (erc=%r)",
                existing_id,
                menu_erc,
            )
            return int(existing_id)

        # Create a new navigation menu shell
        menus_url = (
            f"{self._config.liferay_base_url}"
            f"/o/headless-delivery/v1.0/sites/{site_id}/navigation-menus"
        )
        menu_body: dict[str, Any] = {
            "name": menu_name,
            "externalReferenceCode": menu_erc,
        }
        try:
            response = self._post(menus_url, json=menu_body)
        except _ConflictError:
            # Menu already exists (409) — find it by name and return its ID.
            logger.debug(
                "Navigation menu %r already exists (409) — resolving by name", menu_name
            )
            data = self._get(menus_url, params={"pageSize": 100})
            for item in data.get("items", []):
                if item.get("name") == menu_name or item.get("externalReferenceCode") == menu_erc:
                    return int(item["id"])
            raise RuntimeError(
                f"Navigation menu {menu_name!r} already exists but could not be resolved"
            )
        menu_id: int = response["id"]
        logger.debug(
            "Created navigation menu %r → id=%s", menu_name, menu_id
        )
        return menu_id

    # ------------------------------------------------------------------
    # ERC / ID resolution helpers
    # ------------------------------------------------------------------

    def _get_id_by_erc(
        self,
        entity_type: str,
        external_ref: str,
    ) -> Optional[str]:
        """Return the Liferay ID (as str) for *external_ref*, or ``None``.

        Uses the same list endpoint as :meth:`entity_exists` but retrieves the
        ``id`` field from the first matching record.
        """
        endpoint_template = _LIST_ENDPOINTS.get(entity_type)
        if endpoint_template is None:
            return None

        endpoint = endpoint_template.format(site_id=self._config.liferay_site_id)
        url = f"{self._config.liferay_base_url}{endpoint}"
        params = {
            "filter": f"externalReferenceCode eq '{external_ref}'",
            "pageSize": 1,
            "fields": "id,externalReferenceCode",
        }
        try:
            data = self._get(url, params=params)
        except RuntimeError:
            return None

        items = data.get("items", [])
        if items:
            return str(items[0]["id"])
        return None

    def _get_ddm_structure_id_by_erc(self, erc: str) -> Optional[str]:
        """Resolve a DDM Structure ID from the canonical migration ERC.

        Why this exists
        ---------------
        Liferay's Site Initializer ingests DDM Structures from legacy
        ``ddm-structures/*.xml`` files which have no
        ``externalReferenceCode`` field — only ``<name>`` (which becomes
        the structure's display name and the basis of the ddmStructureKey).
        So:

          * The migrator generator emits files named
            ``ddm-structures/{machine_name}.xml`` (where ``machine_name``
            is the Drupal bundle's ``drupal_internal__type``).
          * The mapper continues to use the ERC pattern
            ``drupal-ddm-{machine_name}`` so callers in the data
            pipeline have a stable handle.
          * This method bridges the two: it strips the ``drupal-ddm-``
            prefix and matches the resulting ``machine_name`` against
            the structure list returned by Liferay, in priority order:
              1. ``key`` (Liferay's internal ddmStructureKey)
              2. ``name`` and ``name_i18n.en_US`` (display label)
            with a final defensive case-insensitive contains match.

        Returns ``None`` when nothing plausible is found; callers decide
        whether to escalate (strict SI mode) or fall back (Basic Web
        Content).
        """
        if not erc:
            return None
        # The migrator's canonical ERC pattern.
        prefix = "drupal-ddm-"
        if erc.startswith(prefix):
            machine_name = erc[len(prefix):]
        else:
            # Tolerate callers that already pass a bare machine_name.
            machine_name = erc
        if not machine_name:
            return None

        endpoint = (
            f"/o/headless-delivery/v1.0/sites/"
            f"{self._config.liferay_site_id}/content-structures"
        )
        url = f"{self._config.liferay_base_url}{endpoint}"

        # The Liferay endpoint paginates with ``page`` (1-indexed).
        # Fetch up to 10 pages of 100 rows each — generous for any
        # realistic Drupal schema and small enough that resolution stays
        # responsive even in worst-case migrations.
        normalised_target = re.sub(r"[^a-z0-9]+", "_", machine_name.lower()).strip("_")
        for page in range(1, 11):
            try:
                data = self._get(url, params={"page": page, "pageSize": 100})
            except RuntimeError:
                return None
            items = data.get("items", []) or []
            if not items:
                break
            for item in items:
                # Try every plausible field; the public API exposes
                # different shapes across DXP minor releases.
                candidates: list[str] = []
                for k in ("key", "ddmStructureKey", "name"):
                    v = item.get(k)
                    if isinstance(v, str) and v:
                        candidates.append(v)
                name_i18n = item.get("name_i18n")
                if isinstance(name_i18n, dict):
                    for v in name_i18n.values():
                        if isinstance(v, str) and v:
                            candidates.append(v)
                for cand in candidates:
                    norm = re.sub(r"[^a-z0-9]+", "_", cand.lower()).strip("_")
                    if norm == normalised_target:
                        return str(item["id"])
            if page >= int(data.get("lastPage", page) or page):
                break
        return None

    def _get_category_id_by_name(
        self,
        name: str,
        vocabulary_id: str,
        parent_id: Optional[str] = None,
    ) -> Optional[str]:
        """Look up a Taxonomy Category ID by exact name within a vocabulary.

        Lists all categories (up to 100) in the vocabulary and returns the
        first whose ``name`` matches exactly.
        """
        if parent_id:
            url = (
                f"{self._config.liferay_base_url}"
                f"/o/headless-admin-taxonomy/v1.0"
                f"/taxonomy-categories/{parent_id}/taxonomy-categories"
            )
        else:
            url = (
                f"{self._config.liferay_base_url}"
                f"/o/headless-admin-taxonomy/v1.0"
                f"/taxonomy-vocabularies/{vocabulary_id}/taxonomy-categories"
            )
        try:
            data = self._get(url, params={"pageSize": 100, "fields": "id,name"})
        except RuntimeError:
            return None
        for item in data.get("items", []):
            if item.get("name") == name:
                return str(item["id"])
        return None

    def _get_category_id_by_erc(
        self,
        external_ref: str,
        vocabulary_id: str,
    ) -> Optional[str]:
        """Look up a Taxonomy Category ID by ERC.

        Queries the vocabulary-scoped categories list (ERC filter on the
        cross-vocabulary endpoint is not always available).
        """
        if vocabulary_id:
            url = (
                f"{self._config.liferay_base_url}"
                f"/o/headless-admin-taxonomy/v1.0"
                f"/taxonomy-vocabularies/{vocabulary_id}/taxonomy-categories"
            )
        else:
            url = (
                f"{self._config.liferay_base_url}"
                "/o/headless-admin-taxonomy/v1.0/taxonomy-categories"
            )
        params = {
            "filter": f"externalReferenceCode eq '{external_ref}'",
            "pageSize": 1,
            "fields": "id,externalReferenceCode",
        }
        try:
            data = self._get(url, params=params)
        except RuntimeError:
            return None
        items = data.get("items", [])
        if items:
            return str(items[0]["id"])
        return None

    def _get_user_id_by_email(self, email: str) -> Optional[str]:
        """Look up a Liferay user ID by email address.

        Returns ``None`` when not found or on API error.
        """
        url = (
            f"{self._config.liferay_base_url}"
            "/o/headless-admin-user/v1.0/user-accounts"
        )
        params = {
            "filter": f"emailAddress eq '{email}'",
            "pageSize": 1,
            "fields": "id,emailAddress",
        }
        try:
            data = self._get(url, params=params)
        except RuntimeError:
            return None

        items = data.get("items", [])
        if items:
            return str(items[0]["id"])
        return None

    def _get_object_definition_id_by_erc(self, erc: str) -> Optional[str]:
        """Return the Liferay Object Definition ID for *erc*, or ``None``.

        Queries ``/o/object-admin/v1.0/object-definitions`` filtered by ERC.
        """
        url = f"{self._config.liferay_base_url}/o/object-admin/v1.0/object-definitions"
        params = {
            "filter": f"externalReferenceCode eq '{erc}'",
            "pageSize": 1,
            "fields": "id,externalReferenceCode",
        }
        try:
            data = self._get(url, params=params)
        except RuntimeError:
            return None
        items = data.get("items", [])
        return str(items[0]["id"]) if items else None

    def _poll_batch_task(self, task_id: str) -> bool:
        """Poll a Batch Engine import task until it completes or times out.

        Parameters
        ----------
        task_id:
            The ``id`` returned by the Batch Engine import-task POST.

        Returns
        -------
        bool
            ``True`` if the task reached ``COMPLETED`` status within the
            timeout window.  ``False`` on timeout.

        Raises
        ------
        RuntimeError
            When the task status is ``FAILED``.
        """
        url = (
            f"{self._config.liferay_base_url}"
            f"/o/headless-batch-engine/v1.0/import-task/{task_id}"
        )
        deadline = time.monotonic() + _BATCH_POLL_TIMEOUT_SECS
        while time.monotonic() < deadline:
            try:
                resp = self._get(url)
            except RuntimeError as exc:
                logger.warning("Batch task poll error for id=%s: %s", task_id, exc)
                return False

            status: str = resp.get("executeStatus", "")
            if status == "COMPLETED":
                return True
            if status == "FAILED":
                failed_items = resp.get("failedItems", [])
                raise RuntimeError(
                    f"Batch Engine task {task_id} FAILED. "
                    f"Failed items: {failed_items[:3]}"
                )

            time.sleep(_BATCH_POLL_INTERVAL_SECS)

        return False

    # ------------------------------------------------------------------
    # Low-level HTTP helpers
    # ------------------------------------------------------------------

    def _post(
        self,
        url: str,
        json: Optional[Any] = None,  # noqa: A002  (shadowing builtin intentionally)
        files: Optional[dict] = None,
    ) -> dict[str, Any]:
        """Perform a POST request and return the parsed JSON response body.

        When *files* is provided the request is sent as ``multipart/form-data``
        (the session-level ``Content-Type: application/json`` header is
        temporarily suppressed so that ``requests`` can set the correct
        boundary).

        Parameters
        ----------
        url:
            Fully qualified endpoint URL.
        json:
            Dict to serialise as a JSON request body.  Mutually exclusive with
            *files*.
        files:
            Multipart parts dict as accepted by ``requests.Session.post``.

        Returns
        -------
        dict[str, Any]
            Parsed JSON response body.

        Raises
        ------
        _ConflictError
            On HTTP 409 so callers can handle duplicate-entity scenarios.
        RuntimeError
            On any other 4xx or 5xx response.
        """
        assert self._session is not None, "connect() must be called before _post()"

        if files is not None:
            # Temporarily remove Content-Type so requests sets the multipart boundary
            saved_ct = self._session.headers.pop("Content-Type", None)
            try:
                response = self._session.post(url, files=files, timeout=120)
            finally:
                if saved_ct is not None:
                    self._session.headers["Content-Type"] = saved_ct
        else:
            response = self._session.post(url, json=json, timeout=60)

        self._handle_response(response)
        return response.json()

    def _put(
        self,
        url: str,
        json: Optional[Any] = None,  # noqa: A002
    ) -> dict[str, Any]:
        """Perform a PUT request and return the parsed JSON response body.

        Raises
        ------
        _ConflictError
            On HTTP 409.
        RuntimeError
            On any other 4xx or 5xx response.
        """
        assert self._session is not None, "connect() must be called before _put()"
        response = self._session.put(url, json=json, timeout=60)
        self._handle_response(response)
        return response.json()

    def _patch(
        self,
        url: str,
        json: Optional[Any] = None,  # noqa: A002
    ) -> dict[str, Any]:
        """Perform a PATCH request and return the parsed JSON response body."""
        assert self._session is not None, "connect() must be called before _patch()"
        response = self._session.patch(url, json=json, timeout=60)
        self._handle_response(response)
        return response.json()

    def _get(
        self,
        url: str,
        params: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Perform a GET request and return the parsed JSON response body.

        Parameters
        ----------
        url:
            Fully qualified endpoint URL.
        params:
            Optional query-string parameters dict.

        Returns
        -------
        dict[str, Any]
            Parsed JSON response body.

        Raises
        ------
        RuntimeError
            On any 4xx or 5xx response.
        """
        assert self._session is not None, "connect() must be called before _get()"
        response = self._session.get(url, params=params, timeout=30)
        self._handle_response(response)
        return response.json()

    @staticmethod
    def _handle_response(response: requests.Response) -> None:
        """Raise a descriptive exception for non-2xx responses.

        HTTP 409 raises :class:`_ConflictError` (a subclass of
        :class:`RuntimeError`) so that callers can treat it differently from
        other errors.

        Parameters
        ----------
        response:
            The :class:`requests.Response` to inspect.

        Raises
        ------
        _ConflictError
            On HTTP 409.
        RuntimeError
            On any other 4xx or 5xx status.
        """
        if response.ok:
            return

        # Truncate large bodies to keep log lines readable
        body_snippet = response.text[:500] if response.text else "<empty body>"

        if response.status_code == 409:
            raise _ConflictError(
                f"HTTP 409 Conflict — {response.url}\n{body_snippet}"
            )

        raise RuntimeError(
            f"Liferay API error HTTP {response.status_code} "
            f"— {response.url}\n{body_snippet}"
        )


# ---------------------------------------------------------------------------
# Internal sentinel exception
# ---------------------------------------------------------------------------


class _ConflictError(RuntimeError):
    """Raised specifically for HTTP 409 responses.

    Kept private to this module; callers outside this file should catch
    :class:`RuntimeError` for the general case.
    """
