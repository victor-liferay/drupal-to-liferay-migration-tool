"""
Tests for the SI-i18n pipeline (Drupal → Liferay translation labels).

Covers:
* ``mappers.default._drupal_to_liferay_locale`` — langcode normalisation.
* ``mappers.default._build_label_i18n`` — locale-map construction helper.
* ``DefaultFieldMapper._map_object_definition`` — content-type & field labels.
* ``DefaultFieldMapper._map_ddm_structure`` — same for DDM structures.
* ``SiteInitializerGenerator._emit_picklists`` — translated picklist labels.

The mapper tests build the mapper with stubbed config/state (the i18n logic
does not touch either), and the generator tests use ``tmp_path`` plus a
hand-rolled bundles list — there is no real Drupal connector in the loop.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mappers.default import (
    DefaultFieldMapper,
    _build_label_i18n,
    _drupal_to_liferay_locale,
)
from migrator.generators.site_initializer import (
    SiteInitializerGenerator,
    SiteInitializerGeneratorConfig,
)


# ---------------------------------------------------------------------------
# Fixtures and stubs
# ---------------------------------------------------------------------------


class _FakeConfig:
    """Minimal MigrationConfig stand-in — the i18n mapper code never reads it."""

    drupal_user = "u"
    drupal_password = "p"
    drupal_url = "http://drupal.test"
    user_role_map: dict[str, str] = {}


class _FakeState:
    """Minimal state stub — i18n flow never queries the state DB."""

    def get_id_map(self, entity_type: str) -> dict[str, int]:
        return {}

    def get_target_id(self, entity_type: str, source_id: str) -> int | None:
        return None

    def get_target_id_by_erc(self, entity_type: str, erc: str) -> int | None:
        return None


@pytest.fixture
def mapper() -> DefaultFieldMapper:
    return DefaultFieldMapper(_FakeConfig(), _FakeState())  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Locale helper
# ---------------------------------------------------------------------------


class TestDrupalToLiferayLocale:
    @pytest.mark.parametrize(
        "drupal,liferay",
        [
            ("en", "en_US"),
            ("es", "es_ES"),
            ("fr", "fr_FR"),
            ("de", "de_DE"),
            ("pt", "pt_BR"),
            ("pt-br", "pt_BR"),
            ("pt-pt", "pt_PT"),
            ("zh-hans", "zh_CN"),
            ("zh-hant", "zh_TW"),
            ("ca", "ca_ES"),
        ],
    )
    def test_known_codes(self, drupal: str, liferay: str):
        assert _drupal_to_liferay_locale(drupal) == liferay

    def test_underscore_separator_is_tolerated(self):
        # Some pipelines hand back ``pt_br`` instead of ``pt-br``.
        assert _drupal_to_liferay_locale("pt_br") == "pt_BR"

    def test_case_insensitive(self):
        assert _drupal_to_liferay_locale("EN") == "en_US"
        assert _drupal_to_liferay_locale("Pt-BR") == "pt_BR"

    def test_unknown_two_part_falls_back_to_uppercase_country(self):
        # ``xx-yy`` -> ``xx_YY`` (Liferay-shaped, even if not a real locale)
        assert _drupal_to_liferay_locale("xx-yy") == "xx_YY"

    def test_unknown_single_part_doubles_itself(self):
        assert _drupal_to_liferay_locale("xx") == "xx_XX"

    def test_empty_string_returns_empty(self):
        assert _drupal_to_liferay_locale("") == ""


class TestBuildLabelI18n:
    def test_only_default_when_no_translations(self):
        assert _build_label_i18n("Event", None, "name") == {"en_US": "Event"}
        assert _build_label_i18n("Event", {}, "name") == {"en_US": "Event"}

    def test_combines_default_with_translations(self):
        result = _build_label_i18n(
            "Event",
            {"es": {"name": "Evento"}, "fr": {"name": "Événement"}},
            "name",
        )
        assert result == {
            "en_US": "Event",
            "es_ES": "Evento",
            "fr_FR": "Événement",
        }

    def test_missing_attr_key_skipped(self):
        # 'description' is the only key — we asked for 'name', so no add.
        result = _build_label_i18n(
            "Event",
            {"es": {"description": "Evento descripción"}},
            "name",
        )
        assert result == {"en_US": "Event"}

    def test_empty_translated_value_skipped(self):
        result = _build_label_i18n(
            "Event",
            {"es": {"name": ""}, "fr": {"name": "Événement"}},
            "name",
        )
        assert result == {"en_US": "Event", "fr_FR": "Événement"}

    def test_default_locale_never_overwritten_by_a_translation(self):
        # Even if a translation comes back keyed at 'en' (Drupal default lang),
        # the canonical ``default_value`` wins for ``en_US``.
        result = _build_label_i18n(
            "Event",
            {"en": {"name": "ShouldNotWin"}, "es": {"name": "Evento"}},
            "name",
        )
        assert result["en_US"] == "Event"
        assert result["es_ES"] == "Evento"


# ---------------------------------------------------------------------------
# Mapper: Object Definition
# ---------------------------------------------------------------------------


class TestObjectDefinitionI18n:
    def _entity(self, with_translations: bool) -> dict[str, Any]:
        ent: dict[str, Any] = {
            "id": "uuid-event",
            "attributes": {
                "drupal_internal__type": "event",
                "name": "Event",
                "_fields": [
                    {
                        "field_name": "field_event_region",
                        "field_type": "string",
                        "label": "Region",
                        "required": False,
                    }
                ],
            },
        }
        if with_translations:
            ent["_translations"] = {
                "es": {"name": "Evento"},
                "fr": {"name": "Événement"},
            }
            ent["attributes"]["_fields"][0]["_translations"] = {
                "es": {"label": "Región"},
                "fr": {"label": "Région"},
            }
        return ent

    def test_no_translations_emits_only_en_us(self, mapper: DefaultFieldMapper):
        out = mapper._map_object_definition(self._entity(with_translations=False))
        assert out["label"] == {"en_US": "Event"}
        assert out["pluralLabel"] == {"en_US": "Events"}
        assert out["objectFields"][0]["label"] == {"en_US": "Region"}

    def test_translations_populate_locale_maps(self, mapper: DefaultFieldMapper):
        out = mapper._map_object_definition(self._entity(with_translations=True))
        assert out["label"] == {
            "en_US": "Event",
            "es_ES": "Evento",
            "fr_FR": "Événement",
        }
        # Plural label uses the translated singular for non-default locales —
        # we don't pluralise per language.
        assert out["pluralLabel"] == {
            "en_US": "Events",
            "es_ES": "Evento",
            "fr_FR": "Événement",
        }
        assert out["objectFields"][0]["label"] == {
            "en_US": "Region",
            "es_ES": "Región",
            "fr_FR": "Région",
        }

    def test_field_without_translations_alongside_translated_ct(
        self, mapper: DefaultFieldMapper,
    ):
        ent = self._entity(with_translations=True)
        # Drop the per-field translations — content type still has its own.
        del ent["attributes"]["_fields"][0]["_translations"]
        out = mapper._map_object_definition(ent)
        assert "es_ES" in out["label"]
        assert out["objectFields"][0]["label"] == {"en_US": "Region"}


# ---------------------------------------------------------------------------
# Mapper: DDM Structure
# ---------------------------------------------------------------------------


class TestDDMStructureI18n:
    def _entity(self, with_translations: bool) -> dict[str, Any]:
        ent: dict[str, Any] = {
            "id": "uuid-article",
            "attributes": {
                "drupal_internal__type": "article",
                "name": "Article",
                "_fields": [
                    {
                        "field_name": "title",
                        "field_type": "string",
                        "label": "Title",
                    }
                ],
            },
        }
        if with_translations:
            ent["_translations"] = {"es": {"name": "Artículo"}}
            ent["attributes"]["_fields"][0]["_translations"] = {
                "es": {"label": "Título"},
            }
        return ent

    def test_no_translations(self, mapper: DefaultFieldMapper):
        out = mapper._map_ddm_structure(self._entity(with_translations=False))
        assert out["name"] == {"en_US": "Article"}
        assert out["contentStructureFields"][0]["label"] == {"en_US": "Title"}

    def test_translations(self, mapper: DefaultFieldMapper):
        out = mapper._map_ddm_structure(self._entity(with_translations=True))
        assert out["name"] == {"en_US": "Article", "es_ES": "Artículo"}
        assert out["contentStructureFields"][0]["label"] == {
            "en_US": "Title",
            "es_ES": "Título",
        }


# ---------------------------------------------------------------------------
# Generator: Picklist emission
# ---------------------------------------------------------------------------


def _make_si_generator() -> SiteInitializerGenerator:
    """Build an SI generator we can call ``_emit_picklists`` on directly."""
    return SiteInitializerGenerator(
        config=None,  # type: ignore[arg-type]
        source=None,
        mapper=None,
        options=SiteInitializerGeneratorConfig(),
    )


class TestPicklistI18n:
    def _bundles(self, *, translated: bool) -> list[dict[str, Any]]:
        field: dict[str, Any] = {
            "field_name": "field_event_region",
            "field_type": "list_string",
            "label": "Region",
            "allowed_values": [
                {"value": "madrid", "label": "Madrid"},
                {"value": "paris", "label": "Paris"},
            ],
        }
        if translated:
            field["_translations"] = {
                "es": {"label": "Región"},
                "fr": {"label": "Région"},
            }
            field["_allowed_values_translations"] = {
                "es": {"madrid": "Madrid", "paris": "París"},
                "fr": {"madrid": "Madrid", "paris": "Paris"},
            }
        return [
            {
                "id": "uuid-event",
                "attributes": {
                    "drupal_internal__type": "event",
                    "_fields": [field],
                },
            }
        ]

    def test_picklist_without_translations_only_en_us(self, tmp_path: Path):
        gen = _make_si_generator()
        target = tmp_path / "list-type-definitions"
        target.mkdir()

        written = gen._emit_picklists(target, self._bundles(translated=False))
        assert written == 1

        files = list(target.glob("*.json"))
        assert len(files) == 1
        payload = json.loads(files[0].read_text(encoding="utf-8"))
        assert payload["name_i18n"] == {"en_US": "Region"}
        for entry in payload["listTypeEntries"]:
            assert set(entry["name_i18n"].keys()) == {"en_US"}

    def test_picklist_with_translations_populates_locale_maps(self, tmp_path: Path):
        gen = _make_si_generator()
        target = tmp_path / "list-type-definitions"
        target.mkdir()

        gen._emit_picklists(target, self._bundles(translated=True))
        payload = json.loads(
            (target / "drupal-picklist-event-field-event-region.json")
            .read_text(encoding="utf-8")
        )

        assert payload["name_i18n"] == {
            "en_US": "Region",
            "es_ES": "Región",
            "fr_FR": "Région",
        }

        by_value = {entry["key"]: entry for entry in payload["listTypeEntries"]}
        assert by_value["madrid"]["name_i18n"] == {
            "en_US": "Madrid",
            "es_ES": "Madrid",
            "fr_FR": "Madrid",
        }
        assert by_value["paris"]["name_i18n"] == {
            "en_US": "Paris",
            "es_ES": "París",
            "fr_FR": "Paris",
        }

    def test_partial_av_translations_do_not_overwrite_default(self, tmp_path: Path):
        """A language that only translates some entries leaves the rest at en_US."""
        gen = _make_si_generator()
        target = tmp_path / "list-type-definitions"
        target.mkdir()

        bundles = self._bundles(translated=True)
        # Drop "paris" from the Spanish overrides so only "madrid" is translated.
        del bundles[0]["attributes"]["_fields"][0][
            "_allowed_values_translations"
        ]["es"]["paris"]

        gen._emit_picklists(target, bundles)
        payload = json.loads(
            (target / "drupal-picklist-event-field-event-region.json")
            .read_text(encoding="utf-8")
        )
        by_value = {entry["key"]: entry for entry in payload["listTypeEntries"]}
        # paris has no Spanish override → only en_US + fr_FR.
        assert "es_ES" not in by_value["paris"]["name_i18n"]
        assert by_value["paris"]["name_i18n"]["fr_FR"] == "Paris"
        # madrid still has its Spanish override.
        assert by_value["madrid"]["name_i18n"]["es_ES"] == "Madrid"
