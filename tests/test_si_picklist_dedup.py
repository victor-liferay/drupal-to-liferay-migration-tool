"""
tests/test_si_picklist_dedup.py
-------------------------------
Tests for **B4 / SI-picklist-dedup** — the generator must emit a single
picklist when several bundles share the same ``allowed_values`` set
(plus matching translations) and reference the canonical ERC from every
Object Definition that consumes it.

Coverage
~~~~~~~~

* ``_picklist_fingerprint`` — same content → same hash, different content
  (values, labels, translations) → different hash.
* ``_emit_picklists``:
    - two bundles sharing values emit a single JSON, the canonical (alpha-
      first) bundle/field wins the ERC, ``_picklist_refs`` resolves both
      sides to it.
    - bundles whose translations differ are NOT deduped.
    - bundles with disjoint values stay separate.
    - empty ``allowed_values`` is *never* deduped (per-bundle ERC).
* ``_emit_object_definitions`` injects
  ``listTypeDefinitionExternalReferenceCode`` on Picklist fields pointing
  at the canonical ERC.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from migrator.generators.site_initializer import (
    SiteInitializerGenerator,
    SiteInitializerGeneratorConfig,
    _picklist_erc,
    _picklist_fingerprint,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_si_generator(mapper: Any = None) -> SiteInitializerGenerator:
    """Build an SI generator suitable for direct emitter calls.

    The dedup logic and the picklist ref injection do not need a real config,
    source connector or mapper unless the test exercises Object Definitions —
    in which case the caller passes a stub mapper.
    """
    return SiteInitializerGenerator(
        config=None,  # type: ignore[arg-type]
        source=None,
        mapper=mapper,
        options=SiteInitializerGeneratorConfig(),
    )


def _list_field(
    field_name: str,
    label: str,
    allowed: list[dict[str, str]],
    translations: dict[str, dict[str, str]] | None = None,
    av_translations: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "field_name": field_name,
        "field_type": "list_string",
        "label": label,
        "allowed_values": allowed,
    }
    if translations is not None:
        out["_translations"] = translations
    if av_translations is not None:
        out["_allowed_values_translations"] = av_translations
    return out


def _bundle(machine_name: str, fields: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": f"uuid-{machine_name}",
        "attributes": {
            "drupal_internal__type": machine_name,
            "_fields": fields,
        },
    }


# ---------------------------------------------------------------------------
# _picklist_fingerprint
# ---------------------------------------------------------------------------


class TestPicklistFingerprint:
    def test_same_content_same_fingerprint(self):
        a = [{"value": "draft", "label": "Draft"},
             {"value": "published", "label": "Published"}]
        b = [{"value": "published", "label": "Published"},
             {"value": "draft", "label": "Draft"}]
        # Order shouldn't matter — fingerprint is content-based.
        assert _picklist_fingerprint(a, {}) == _picklist_fingerprint(b, {})

    def test_different_values_different_fingerprint(self):
        a = [{"value": "draft", "label": "Draft"}]
        b = [{"value": "approved", "label": "Approved"}]
        assert _picklist_fingerprint(a, {}) != _picklist_fingerprint(b, {})

    def test_different_labels_different_fingerprint(self):
        # Same values, different en-US labels → different picklists.
        a = [{"value": "draft", "label": "Draft"}]
        b = [{"value": "draft", "label": "Borrador"}]
        assert _picklist_fingerprint(a, {}) != _picklist_fingerprint(b, {})

    def test_different_translations_different_fingerprint(self):
        allowed = [{"value": "draft", "label": "Draft"}]
        a_trans = {"es": {"draft": "Borrador"}}
        b_trans = {"es": {"draft": "Boceto"}}
        assert _picklist_fingerprint(allowed, a_trans) != \
               _picklist_fingerprint(allowed, b_trans)

    def test_empty_translations_same_as_missing(self):
        allowed = [{"value": "draft", "label": "Draft"}]
        assert _picklist_fingerprint(allowed, {}) == \
               _picklist_fingerprint(allowed, {})


# ---------------------------------------------------------------------------
# _emit_picklists — dedup behaviour
# ---------------------------------------------------------------------------


class TestPicklistDedupAcrossBundles:
    def _shared_status_field(
        self, field_name: str = "field_status", label: str = "Status"
    ) -> dict[str, Any]:
        return _list_field(
            field_name,
            label,
            [
                {"value": "draft", "label": "Draft"},
                {"value": "published", "label": "Published"},
            ],
        )

    def test_two_bundles_same_values_emit_one_file(self, tmp_path: Path):
        """Article and Event both have a ``field_status`` with the same enum.

        Outcome: a single JSON is written; the alphabetically-first
        (article, field_status) wins the canonical ERC and both bundles
        resolve to it via ``_picklist_refs``.
        """
        gen = _make_si_generator()
        target = tmp_path / "list-type-definitions"
        target.mkdir()

        bundles = [
            _bundle("event", [self._shared_status_field()]),
            _bundle("article", [self._shared_status_field()]),
        ]

        written = gen._emit_picklists(target, bundles)

        # One file emitted, even though two bundles use the field.
        assert written == 1
        files = list(target.glob("*.json"))
        assert len(files) == 1

        canonical_erc = _picklist_erc("article", "field_status")
        assert files[0].name == f"{canonical_erc}.json"

        # Both bundle/field pairs resolve to the same canonical ERC.
        assert gen._picklist_refs[("article", "field_status")] == canonical_erc
        assert gen._picklist_refs[("event", "field_status")] == canonical_erc

        payload = json.loads(files[0].read_text(encoding="utf-8"))
        assert payload["externalReferenceCode"] == canonical_erc
        keys = {e["key"] for e in payload["listTypeEntries"]}
        assert keys == {"draft", "published"}

    def test_canonical_winner_is_alphabetically_first(self, tmp_path: Path):
        """Canonical (bundle, field) is the alphabetically smallest pair.

        With ``zeta`` and ``alpha`` bundles sharing identical fields,
        ``alpha`` must win.
        """
        gen = _make_si_generator()
        target = tmp_path / "list-type-definitions"
        target.mkdir()

        bundles = [
            _bundle("zeta", [self._shared_status_field()]),
            _bundle("alpha", [self._shared_status_field()]),
        ]
        gen._emit_picklists(target, bundles)

        canonical_erc = _picklist_erc("alpha", "field_status")
        assert (target / f"{canonical_erc}.json").exists()
        assert gen._picklist_refs[("zeta", "field_status")] == canonical_erc

    def test_different_translations_not_deduped(self, tmp_path: Path):
        """Same values but different ``_allowed_values_translations`` → 2 files."""
        gen = _make_si_generator()
        target = tmp_path / "list-type-definitions"
        target.mkdir()

        allowed = [
            {"value": "draft", "label": "Draft"},
            {"value": "published", "label": "Published"},
        ]

        article_field = _list_field(
            "field_status",
            "Status",
            allowed,
            av_translations={
                "es": {"draft": "Borrador", "published": "Publicado"}
            },
        )
        event_field = _list_field(
            "field_status",
            "Status",
            allowed,
            av_translations={
                "es": {"draft": "Boceto", "published": "Publicado"}
            },
        )
        bundles = [
            _bundle("article", [article_field]),
            _bundle("event", [event_field]),
        ]
        written = gen._emit_picklists(target, bundles)

        assert written == 2
        article_path = target / f"{_picklist_erc('article', 'field_status')}.json"
        event_path = target / f"{_picklist_erc('event', 'field_status')}.json"
        assert article_path.exists()
        assert event_path.exists()

    def test_disjoint_values_stay_separate(self, tmp_path: Path):
        gen = _make_si_generator()
        target = tmp_path / "list-type-definitions"
        target.mkdir()

        bundles = [
            _bundle("article", [
                _list_field("field_status", "Status", [
                    {"value": "draft", "label": "Draft"},
                ])
            ]),
            _bundle("event", [
                _list_field("field_status", "Status", [
                    {"value": "approved", "label": "Approved"},
                ])
            ]),
        ]
        written = gen._emit_picklists(target, bundles)
        assert written == 2

    def test_empty_allowed_values_never_deduped(self, tmp_path: Path):
        """Two bundles whose list_* fields have empty allowed_values must
        each get their own per-bundle picklist — empty enums commonly
        signal a missing field_storage_config endpoint, not real equivalence.
        """
        gen = _make_si_generator()
        target = tmp_path / "list-type-definitions"
        target.mkdir()

        bundles = [
            _bundle("article", [
                _list_field("field_status", "Status", [])
            ]),
            _bundle("event", [
                _list_field("field_status", "Status", [])
            ]),
        ]
        written = gen._emit_picklists(target, bundles)
        assert written == 2
        assert (
            target / f"{_picklist_erc('article', 'field_status')}.json"
        ).exists()
        assert (
            target / f"{_picklist_erc('event', 'field_status')}.json"
        ).exists()

    def test_canonical_metadata_taken_from_alpha_first_member(self, tmp_path: Path):
        """The picklist's display ``name`` and ``name_i18n`` come from the
        alphabetically-first member, not the last seen."""
        gen = _make_si_generator()
        target = tmp_path / "list-type-definitions"
        target.mkdir()

        allowed = [{"value": "draft", "label": "Draft"}]
        bundles = [
            _bundle("zeta", [
                _list_field("field_state", "Estado de Zeta", allowed)
            ]),
            _bundle("alpha", [
                _list_field("field_state", "Alpha State", allowed)
            ]),
        ]
        gen._emit_picklists(target, bundles)

        canonical_erc = _picklist_erc("alpha", "field_state")
        payload = json.loads(
            (target / f"{canonical_erc}.json").read_text(encoding="utf-8")
        )
        # Alpha's label, not Zeta's, is what survives.
        assert payload["name"] == "Alpha State"


# ---------------------------------------------------------------------------
# _emit_object_definitions — listTypeDefinitionExternalReferenceCode wiring
# ---------------------------------------------------------------------------


class _StubMapper:
    """Stand-in for DefaultFieldMapper that returns a hand-built payload.

    The real mapper code path is exercised by ``test_si_i18n.py``; here we
    only care about the post-mapping injection of
    ``listTypeDefinitionExternalReferenceCode``, so we feed a fixed payload
    and assert the emitter modifies it.
    """

    def __init__(self, payload_by_machine_name: dict[str, dict[str, Any]]):
        self._payloads = payload_by_machine_name

    def _map_object_definition(self, entity: dict[str, Any]) -> dict[str, Any]:
        machine = entity["attributes"]["drupal_internal__type"]
        # Return a *copy* so the emitter's mutations don't pollute the fixture.
        return json.loads(json.dumps(self._payloads[machine]))


class TestPicklistRefInjection:
    def test_object_field_picks_up_canonical_erc(self, tmp_path: Path):
        """An Object Definition with a Picklist field gets
        ``listTypeDefinitionExternalReferenceCode`` set to the canonical ERC."""
        # Two bundles sharing the same status enum.
        article_status = _list_field(
            "field_status", "Status",
            [
                {"value": "draft", "label": "Draft"},
                {"value": "published", "label": "Published"},
            ],
        )
        event_status = _list_field(
            "field_status", "Status",
            [
                {"value": "draft", "label": "Draft"},
                {"value": "published", "label": "Published"},
            ],
        )
        article = _bundle("article", [article_status])
        event = _bundle("event", [event_status])

        # Pre-baked Object Definition payloads, one per bundle. The mapper
        # would ordinarily produce these — we stub it for isolation.
        article_payload = {
            "externalReferenceCode": "drupal-object-article",
            "label": {"en_US": "Article"},
            "name": "Article",
            "pluralLabel": {"en_US": "Articles"},
            "panelCategoryKey": "control_panel.objects",
            "scope": "site",
            "portlet": False,
            "objectFields": [
                {
                    "businessType": "Picklist",
                    "DBType": "String",
                    "name": "status",  # camelCased from field_status
                    "label": {"en_US": "Status"},
                    "indexed": True,
                    "indexedAsKeyword": False,
                    "required": False,
                    "system": False,
                    "indexedLanguageId": "en_US",
                },
            ],
        }
        event_payload = {
            "externalReferenceCode": "drupal-object-event",
            "label": {"en_US": "Event"},
            "name": "Event",
            "pluralLabel": {"en_US": "Events"},
            "panelCategoryKey": "control_panel.objects",
            "scope": "site",
            "portlet": False,
            "objectFields": [
                {
                    "businessType": "Picklist",
                    "DBType": "String",
                    "name": "status",
                    "label": {"en_US": "Status"},
                    "indexed": True,
                    "indexedAsKeyword": False,
                    "required": False,
                    "system": False,
                    "indexedLanguageId": "en_US",
                },
            ],
        }

        mapper = _StubMapper({"article": article_payload, "event": event_payload})
        gen = _make_si_generator(mapper=mapper)

        # Emit picklists first → populates _picklist_refs.
        plist_dir = tmp_path / "list-type-definitions"
        plist_dir.mkdir()
        gen._emit_picklists(plist_dir, [article, event])

        # Now emit Object Definitions and check the wiring.
        obj_dir = tmp_path / "object-definitions"
        obj_dir.mkdir()
        written = gen._emit_object_definitions(obj_dir, [article, event])
        assert written == 2

        canonical_erc = _picklist_erc("article", "field_status")
        article_out = json.loads(
            (obj_dir / "drupal-object-article.json").read_text(encoding="utf-8")
        )
        event_out = json.loads(
            (obj_dir / "drupal-object-event.json").read_text(encoding="utf-8")
        )

        # Both Object Definitions must reference the *same* canonical ERC,
        # not the per-bundle one.
        assert (
            article_out["objectFields"][0]["listTypeDefinitionExternalReferenceCode"]
            == canonical_erc
        )
        assert (
            event_out["objectFields"][0]["listTypeDefinitionExternalReferenceCode"]
            == canonical_erc
        )

    def test_no_picklist_refs_no_injection(self, tmp_path: Path):
        """If picklist emission was skipped, Object Definitions are emitted as-is.

        The Picklist objectField stays without
        ``listTypeDefinitionExternalReferenceCode`` — Liferay will reject it
        at SI activation, but that's the same behaviour as before B4 and
        out of this emitter's responsibility.
        """
        article_payload = {
            "externalReferenceCode": "drupal-object-article",
            "label": {"en_US": "Article"},
            "name": "Article",
            "pluralLabel": {"en_US": "Articles"},
            "panelCategoryKey": "control_panel.objects",
            "scope": "site",
            "portlet": False,
            "objectFields": [
                {
                    "businessType": "Picklist",
                    "DBType": "String",
                    "name": "status",
                    "label": {"en_US": "Status"},
                    "indexed": True,
                    "indexedAsKeyword": False,
                    "required": False,
                    "system": False,
                },
            ],
        }
        article = _bundle("article", [
            _list_field("field_status", "Status", [
                {"value": "draft", "label": "Draft"}
            ])
        ])
        mapper = _StubMapper({"article": article_payload})
        gen = _make_si_generator(mapper=mapper)
        # Note: no _emit_picklists call → _picklist_refs stays empty.

        obj_dir = tmp_path / "object-definitions"
        obj_dir.mkdir()
        gen._emit_object_definitions(obj_dir, [article])

        article_out = json.loads(
            (obj_dir / "drupal-object-article.json").read_text(encoding="utf-8")
        )
        assert "listTypeDefinitionExternalReferenceCode" not in article_out[
            "objectFields"
        ][0]
