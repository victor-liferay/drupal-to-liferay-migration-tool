"""
tests/test_mapper.py
--------------------
Unit tests for DefaultFieldMapper — all entity types, field transforms,
and edge cases (empty fields, HTML bodies, date formats, broken references).
"""

from __future__ import annotations

import pytest
from unittest.mock import patch, MagicMock

from mappers.default import DefaultFieldMapper


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------

class _FakeConfig:
    """Minimal config stub — no I/O, no YAML."""

    drupal_url: str = "https://drupal.example.com"
    drupal_user: str = "admin"
    drupal_password: str = "password"
    object_types: list = []
    content_structure_ids: dict = {}

    @property
    def drupal_base_url(self) -> str:
        return self.drupal_url.rstrip("/")


class _FakeState:
    """Minimal state stub — returns pre-seeded id_maps and erc_maps."""

    def __init__(
        self,
        id_maps: dict | None = None,
        erc_maps: dict | None = None,
    ):
        self._id_maps: dict = id_maps or {}
        # erc_maps: {entity_type: {external_ref: target_id}}.
        # Used by mappers that resolve schema IDs via Site Initializer ERCs.
        self._erc_maps: dict = erc_maps or {}

    def get_id_map(self, entity_type: str) -> dict:
        return self._id_maps.get(entity_type, {})

    def get_target_id(self, entity_type: str, source_id: str):
        return self._id_maps.get(entity_type, {}).get(source_id)

    def get_target_id_by_erc(self, entity_type: str, external_ref: str):
        return self._erc_maps.get(entity_type, {}).get(external_ref)


# ---------------------------------------------------------------------------
# Fixtures and entity builders
# ---------------------------------------------------------------------------

@pytest.fixture
def mapper():
    return DefaultFieldMapper(_FakeConfig(), _FakeState())


def _vocab(uuid="v1", name="Tags", description=""):
    return {
        "id": uuid,
        "type": "taxonomy_vocabulary--taxonomy_vocabulary",
        "attributes": {"name": name, "description": description},
        "relationships": {},
    }


def _term(uuid="t1", name="Python", vocab_uuid="v1", parent_uuid=None, description=None):
    parent_data: list = []
    if parent_uuid:
        parent_data = [{"type": "taxonomy_term--tags", "id": parent_uuid}]
    return {
        "id": uuid,
        "type": "taxonomy_term--tags",
        "attributes": {
            "name": name,
            "description": description or {"value": "A term", "processed": "<p>A term</p>"},
        },
        "relationships": {
            "vid": {"data": {"type": "taxonomy_vocabulary--taxonomy_vocabulary", "id": vocab_uuid}},
            "parent": {"data": parent_data},
        },
    }


def _user(uuid="u1", mail="user@example.com", username="jdoe",
          first_name=None, last_name=None, display_name=None):
    attrs: dict = {"mail": mail, "name": username}
    if first_name is not None:
        attrs["field_first_name"] = first_name
    if last_name is not None:
        attrs["field_last_name"] = last_name
    if display_name is not None:
        attrs["display_name"] = display_name
    return {"id": uuid, "type": "user--user", "attributes": attrs, "relationships": {}}


def _file(uuid="f1", filename="photo.jpg", uri_url="/sites/default/files/photo.jpg"):
    return {
        "id": uuid,
        "type": "file--file",
        "attributes": {
            "filename": filename,
            "uri": {"url": uri_url},
        },
        "relationships": {},
    }


def _node(uuid="n1", title="My Article", bundle="article",
          body=None, created="2024-01-15T10:00:00+00:00",
          alias=None, extra_attrs=None, relationships=None):
    attrs: dict = {"title": title, "created": created}
    if body is not None:
        attrs["body"] = body
    if alias is not None:
        attrs["path"] = {"alias": alias}
    if extra_attrs:
        attrs.update(extra_attrs)
    return {
        "id": uuid,
        "type": f"node--{bundle}",
        "attributes": attrs,
        "relationships": relationships or {},
    }


def _menu_link(uuid="ml1", title="About", uri="internal:/about-us",
               menu_name="main", parent_uuid=None, parent_attr=None):
    attrs: dict = {
        "title": title,
        "link": {"uri": uri},
        "menu_name": menu_name,
    }
    if parent_attr is not None:
        attrs["parent"] = parent_attr

    rel_parent_data = None
    if parent_uuid:
        rel_parent_data = {"type": "menu_link_content--menu_link_content", "id": parent_uuid}

    return {
        "id": uuid,
        "type": "menu_link_content--menu_link_content",
        "attributes": attrs,
        "relationships": {
            "parent": {"data": rel_parent_data} if rel_parent_data else {}
        },
    }


# ===========================================================================
# Taxonomy Vocabulary
# ===========================================================================

class TestMapTaxonomyVocabulary:
    def test_standard(self, mapper):
        result = mapper.map(_vocab(uuid="v1", name="Tags"), "taxonomy_vocabulary")
        assert result["externalReferenceCode"] == "drupal-vocab-v1"
        assert result["name"] == "Tags"

    def test_erc_format(self, mapper):
        result = mapper.map(_vocab(uuid="abc-123"), "taxonomy_vocabulary")
        assert result["externalReferenceCode"] == "drupal-vocab-abc-123"

    def test_plain_string_description(self, mapper):
        result = mapper.map(_vocab(description="Plain text"), "taxonomy_vocabulary")
        assert result["description"] == "Plain text"

    def test_dict_description_uses_value(self, mapper):
        v = _vocab(description={"value": "raw", "processed": "<p>html</p>"})
        result = mapper.map(v, "taxonomy_vocabulary")
        assert result["description"] == "raw"

    def test_empty_description(self, mapper):
        result = mapper.map(_vocab(description=""), "taxonomy_vocabulary")
        assert result["description"] == ""

    def test_missing_name_returns_empty_string(self, mapper):
        v = _vocab()
        v["attributes"]["name"] = ""
        result = mapper.map(v, "taxonomy_vocabulary")
        assert result["name"] == ""


# ===========================================================================
# Taxonomy Term
# ===========================================================================

class TestMapTaxonomyTerm:
    def test_standard(self, mapper):
        state = _FakeState({"taxonomy_vocabulary": {"v1": "100"}})
        m = DefaultFieldMapper(_FakeConfig(), state)
        result = m.map(_term(uuid="t1", name="Python", vocab_uuid="v1"), "taxonomy_term")

        assert result["externalReferenceCode"] == "drupal-term-t1"
        assert result["name"] == "Python"
        assert result["vocabularyId"] == 100

    def test_resolved_parent(self, mapper):
        state = _FakeState({
            "taxonomy_vocabulary": {"v1": "100"},
            "taxonomy_term": {"parent-uuid": "200"},
        })
        m = DefaultFieldMapper(_FakeConfig(), state)
        result = m.map(_term(vocab_uuid="v1", parent_uuid="parent-uuid"), "taxonomy_term")
        assert result["parentId"] == 200

    def test_virtual_parent_excluded(self, mapper):
        entity = _term()
        entity["relationships"]["parent"]["data"] = [{"type": "taxonomy_term--tags", "id": "virtual"}]
        result = mapper.map(entity, "taxonomy_term")
        assert "parentId" not in result

    def test_unresolved_vocab_omits_vocabulary_id(self, mapper):
        # state has no vocabulary_id map
        result = mapper.map(_term(vocab_uuid="missing-vocab"), "taxonomy_term")
        assert "vocabularyId" not in result

    def test_missing_vid_relationship_omits_vocabulary_id(self, mapper):
        entity = _term()
        entity["relationships"].pop("vid")
        result = mapper.map(entity, "taxonomy_term")
        assert "vocabularyId" not in result

    def test_unresolved_parent_omits_parent_id(self, mapper):
        # parent UUID exists but is not in state
        result = mapper.map(_term(parent_uuid="unknown-parent"), "taxonomy_term")
        assert "parentId" not in result

    def test_dict_description_prefers_processed(self, mapper):
        entity = _term(description={"value": "raw", "processed": "<p>html</p>"})
        result = mapper.map(entity, "taxonomy_term")
        assert result["description"] == "<p>html</p>"

    def test_string_description(self, mapper):
        entity = _term(description="plain text description")
        result = mapper.map(entity, "taxonomy_term")
        assert result["description"] == "plain text description"

    def test_empty_name(self, mapper):
        entity = _term(name="")
        result = mapper.map(entity, "taxonomy_term")
        assert result["name"] == ""

    def test_dispatch_with_bundle_suffix(self, mapper):
        # taxonomy_term__tags should also route correctly
        result = mapper.map(_term(), "taxonomy_term__tags")
        assert "externalReferenceCode" in result

    def test_no_parent_data_at_all(self, mapper):
        entity = _term()
        entity["relationships"]["parent"]["data"] = None
        result = mapper.map(entity, "taxonomy_term")
        assert "parentId" not in result


# ===========================================================================
# User
# ===========================================================================

class TestMapUser:
    def test_standard_with_explicit_name_fields(self, mapper):
        result = mapper.map(
            _user(uuid="u1", mail="alice@example.com", first_name="Alice", last_name="Smith"),
            "user",
        )
        assert result["externalReferenceCode"] == "drupal-user-u1"
        assert result["emailAddress"] == "alice@example.com"
        assert result["givenName"] == "Alice"
        assert result["familyName"] == "Smith"
        assert result["alternateName"] == "jdoe"

    def test_password_format(self, mapper):
        result = mapper.map(_user(uuid="abcd1234efgh"), "user")
        assert result["password"] == "Migrated@abcd1234"

    def test_display_name_split(self, mapper):
        # No field_first_name — split display_name
        result = mapper.map(_user(display_name="Bob Jones"), "user")
        assert result["givenName"] == "Bob"
        assert result["familyName"] == "Jones"

    def test_display_name_single_word(self, mapper):
        # Liferay's user creation rejects empty familyName, so the mapper
        # mirrors givenName into familyName when the source has only a single
        # token (common for machine-generated sandbox accounts).
        result = mapper.map(_user(display_name="mononym"), "user")
        assert result["givenName"] == "mononym"
        assert result["familyName"] == "mononym"

    def test_username_fallback_when_no_display_name(self, mapper):
        # No display_name, no field_first_name → falls back to username
        result = mapper.map(_user(username="jdoe"), "user")
        assert result["givenName"] == "jdoe"

    def test_missing_email_yields_empty(self, mapper):
        entity = _user(mail="")
        result = mapper.map(entity, "user")
        assert result["emailAddress"] == ""

    def test_first_name_empty_falls_back_to_display_name(self, mapper):
        result = mapper.map(
            _user(first_name="", display_name="Alice Wonderland"),
            "user",
        )
        assert result["givenName"] == "Alice"
        assert result["familyName"] == "Wonderland"


# ===========================================================================
# File
# ===========================================================================

class TestMapFile:
    def test_standard_relative_url(self, mapper):
        with patch.object(mapper, "_fetch_file_bytes", return_value=b"bytes"):
            result = mapper.map(_file(uri_url="/sites/default/files/photo.jpg"), "file")
        assert result["externalReferenceCode"] == "drupal-file-f1"
        assert result["title"] == "photo.jpg"
        assert result["_filename"] == "photo.jpg"
        assert result["_file_url"] == "https://drupal.example.com/sites/default/files/photo.jpg"
        assert result["_file_bytes"] == b"bytes"

    def test_absolute_url_unchanged(self, mapper):
        f = _file(uri_url="https://cdn.example.com/img.jpg")
        with patch.object(mapper, "_fetch_file_bytes", return_value=b"data"):
            result = mapper.map(f, "file")
        assert result["_file_url"] == "https://cdn.example.com/img.jpg"

    def test_uri_as_plain_string(self, mapper):
        entity = _file()
        entity["attributes"]["uri"] = "/sites/default/files/doc.pdf"
        with patch.object(mapper, "_fetch_file_bytes", return_value=b"pdf"):
            result = mapper.map(entity, "file")
        assert result["_file_url"] == "https://drupal.example.com/sites/default/files/doc.pdf"

    def test_missing_uri_yields_none_bytes(self, mapper):
        entity = _file()
        entity["attributes"]["uri"] = {}
        result = mapper.map(entity, "file")
        assert result["_file_url"] == ""
        assert result["_file_bytes"] is None

    def test_download_failure_yields_none_bytes(self, mapper):
        with patch.object(mapper, "_fetch_file_bytes", side_effect=RuntimeError("HTTP 403")):
            result = mapper.map(_file(), "file")
        assert result["_file_bytes"] is None

    def test_missing_filename_falls_back_to_uuid(self, mapper):
        entity = _file(uuid="abc-123")
        entity["attributes"]["filename"] = ""
        with patch.object(mapper, "_fetch_file_bytes", return_value=b"x"):
            result = mapper.map(entity, "file")
        assert result["title"] == "file-abc-123"


# ===========================================================================
# Media
# ===========================================================================

class TestMapMedia:
    def test_uses_resolved_file_attrs(self, mapper):
        entity = {
            "id": "media-1",
            "type": "media--image",
            "attributes": {},
            "relationships": {},
            "_resolved_file": {
                "attributes": {
                    "filename": "hero.jpg",
                    "uri": {"url": "/sites/default/files/hero.jpg"},
                }
            },
        }
        with patch.object(mapper, "_fetch_file_bytes", return_value=b"img"):
            result = mapper.map(entity, "media__image")
        assert result["externalReferenceCode"] == "drupal-media-media-1"
        assert result["_filename"] == "hero.jpg"
        assert "drupal.example.com" in result["_file_url"]

    def test_fallback_to_entity_attrs(self, mapper):
        entity = {
            "id": "media-2",
            "type": "media--image",
            "attributes": {
                "name": "fallback.jpg",
                "uri": {"url": "/sites/default/files/fallback.jpg"},
            },
            "relationships": {},
        }
        with patch.object(mapper, "_fetch_file_bytes", return_value=b"img"):
            result = mapper.map(entity, "media__image")
        assert result["_filename"] == "fallback.jpg"

    def test_no_uri_yields_none_bytes(self, mapper):
        entity = {
            "id": "media-3",
            "type": "media--document",
            "attributes": {},
            "relationships": {},
        }
        result = mapper.map(entity, "media__document")
        assert result["_file_bytes"] is None
        assert result["_filename"] == "media-media-3"


# ===========================================================================
# _map_attribute_to_content_field_value
# ===========================================================================

class TestMapAttributeToContentFieldValue:
    """Test the field-type dispatcher in isolation."""

    @pytest.fixture
    def m(self):
        return DefaultFieldMapper(_FakeConfig(), _FakeState())

    def test_none_returns_none(self, m):
        assert m._map_attribute_to_content_field_value("f", None) is None

    def test_empty_string_returns_none(self, m):
        assert m._map_attribute_to_content_field_value("f", "") is None

    def test_non_empty_string(self, m):
        assert m._map_attribute_to_content_field_value("f", "hello") == {"data": "hello"}

    def test_bool_true(self, m):
        assert m._map_attribute_to_content_field_value("f", True) == {"data": "true"}

    def test_bool_false(self, m):
        assert m._map_attribute_to_content_field_value("f", False) == {"data": "false"}

    def test_integer(self, m):
        assert m._map_attribute_to_content_field_value("f", 42) == {"data": "42"}

    def test_float(self, m):
        assert m._map_attribute_to_content_field_value("f", 3.14) == {"data": "3.14"}

    def test_list_joined(self, m):
        assert m._map_attribute_to_content_field_value("f", ["a", "b", "c"]) == {"data": "a, b, c"}

    def test_empty_list_returns_none(self, m):
        assert m._map_attribute_to_content_field_value("f", []) is None

    def test_list_skips_none_items(self, m):
        result = m._map_attribute_to_content_field_value("f", ["x", None, "y"])
        assert result == {"data": "x, y"}

    def test_rich_text_uses_processed(self, m):
        v = {"value": "<p>raw</p>", "processed": "<p>rendered</p>"}
        assert m._map_attribute_to_content_field_value("f", v) == {"data": "<p>rendered</p>"}

    def test_rich_text_fallback_to_value(self, m):
        v = {"value": "<p>raw</p>"}
        assert m._map_attribute_to_content_field_value("f", v) == {"data": "<p>raw</p>"}

    def test_rich_text_empty_returns_none(self, m):
        assert m._map_attribute_to_content_field_value("f", {"value": "", "processed": ""}) is None

    def test_link_field(self, m):
        v = {"uri": "https://example.com", "title": "Example"}
        assert m._map_attribute_to_content_field_value("f", v) == {"data": "https://example.com"}

    def test_link_field_empty_uri_returns_none(self, m):
        assert m._map_attribute_to_content_field_value("f", {"uri": ""}) is None

    def test_date_range_uses_start_value(self, m):
        v = {"value": "2024-01-01T00:00:00", "end_value": "2024-01-07T00:00:00"}
        assert m._map_attribute_to_content_field_value("f", v) == {"data": "2024-01-01T00:00:00"}

    def test_date_range_null_start_returns_none(self, m):
        v = {"value": None, "end_value": "2024-01-07"}
        assert m._map_attribute_to_content_field_value("f", v) is None

    def test_unknown_dict_shape_returns_none(self, m):
        assert m._map_attribute_to_content_field_value("f", {"unknown_key": "x"}) is None

    def test_date_string(self, m):
        assert m._map_attribute_to_content_field_value("f", "2024-03-15") == {"data": "2024-03-15"}

    def test_iso_datetime_string(self, m):
        assert m._map_attribute_to_content_field_value("f", "2024-03-15T10:30:00+00:00") == {
            "data": "2024-03-15T10:30:00+00:00"
        }


# ===========================================================================
# Node → Structured Content
# ===========================================================================

class TestMapNodeStructuredContent:
    def test_standard(self, mapper):
        result = mapper.map(_node(uuid="n1", title="My Article"), "node__article")
        assert result["externalReferenceCode"] == "drupal-node-n1"
        assert result["title"] == "My Article"

    def test_date_published(self, mapper):
        result = mapper.map(_node(created="2024-06-01T08:00:00+00:00"), "node__article")
        assert result["datePublished"] == "2024-06-01T08:00:00+00:00"

    def test_missing_created_omits_date_published(self, mapper):
        entity = _node()
        entity["attributes"].pop("created")
        result = mapper.map(entity, "node__article")
        assert "datePublished" not in result

    def test_friendly_url_path_strips_leading_slash(self, mapper):
        result = mapper.map(_node(alias="/my-article"), "node__article")
        assert result["friendlyUrlPath"] == "my-article"

    def test_missing_alias_omits_friendly_url(self, mapper):
        result = mapper.map(_node(), "node__article")
        assert "friendlyUrlPath" not in result

    def test_content_structure_id_from_config(self):
        cfg = _FakeConfig()
        cfg.content_structure_ids = {"article": 9999}
        m = DefaultFieldMapper(cfg, _FakeState())
        result = m.map(_node(bundle="article"), "node__article")
        assert result["contentStructureId"] == 9999

    def test_missing_content_structure_id_omits_field(self, mapper):
        result = mapper.map(_node(bundle="article"), "node__article")
        assert "contentStructureId" not in result

    def test_body_html_in_content_fields(self, mapper):
        entity = _node(body={"value": "<p>raw</p>", "processed": "<p>rendered</p>"})
        result = mapper.map(entity, "node__article")
        body_field = next(f for f in result["contentFields"] if f["name"] == "body")
        assert body_field["contentFieldValue"]["data"] == "<p>rendered</p>"

    def test_body_with_summary(self, mapper):
        entity = _node(body={"value": "body text", "processed": "body text", "summary": "A brief summary"})
        result = mapper.map(entity, "node__article")
        names = [f["name"] for f in result["contentFields"]]
        assert "body" in names
        assert "summary" in names

    def test_empty_body_excluded_from_content_fields(self, mapper):
        entity = _node(body={"value": "", "processed": ""})
        result = mapper.map(entity, "node__article")
        body_fields = [f for f in result.get("contentFields", []) if f["name"] == "body"]
        assert body_fields == []

    def test_field_string_attribute(self, mapper):
        entity = _node(extra_attrs={"field_subtitle": "Subtitle text"})
        result = mapper.map(entity, "node__article")
        cf = next((f for f in result.get("contentFields", []) if f["name"] == "field_subtitle"), None)
        assert cf is not None
        assert cf["contentFieldValue"]["data"] == "Subtitle text"

    def test_field_boolean_attribute(self, mapper):
        entity = _node(extra_attrs={"field_featured": True})
        result = mapper.map(entity, "node__article")
        cf = next(f for f in result["contentFields"] if f["name"] == "field_featured")
        assert cf["contentFieldValue"]["data"] == "true"

    def test_field_integer_attribute(self, mapper):
        entity = _node(extra_attrs={"field_sort_order": 5})
        result = mapper.map(entity, "node__article")
        cf = next(f for f in result["contentFields"] if f["name"] == "field_sort_order")
        assert cf["contentFieldValue"]["data"] == "5"

    def test_null_field_excluded(self, mapper):
        entity = _node(extra_attrs={"field_empty": None})
        result = mapper.map(entity, "node__article")
        cf = [f for f in result.get("contentFields", []) if f["name"] == "field_empty"]
        assert cf == []

    def test_taxonomy_relationship_resolves_to_category_ids(self):
        state = _FakeState({"taxonomy_term": {"term-uuid-1": "501", "term-uuid-2": "502"}})
        m = DefaultFieldMapper(_FakeConfig(), state)
        entity = _node()
        entity["relationships"]["field_tags"] = {
            "data": [
                {"type": "taxonomy_term--tags", "id": "term-uuid-1"},
                {"type": "taxonomy_term--tags", "id": "term-uuid-2"},
            ]
        }
        result = m.map(entity, "node__article")
        assert sorted(result["taxonomyCategoryIds"]) == [501, 502]

    def test_unresolved_taxonomy_ref_excluded(self, mapper):
        entity = _node()
        entity["relationships"]["field_tags"] = {
            "data": [{"type": "taxonomy_term--tags", "id": "missing-uuid"}]
        }
        result = mapper.map(entity, "node__article")
        assert "taxonomyCategoryIds" not in result

    def test_file_relationship_resolves_to_content_field(self):
        state = _FakeState({"file": {"file-uuid": "301"}})
        m = DefaultFieldMapper(_FakeConfig(), state)
        entity = _node()
        entity["relationships"]["field_image"] = {
            "data": {"type": "file--file", "id": "file-uuid"}
        }
        result = m.map(entity, "node__article")
        img_field = next(f for f in result["contentFields"] if f["name"] == "field_image")
        assert img_field["contentFieldValue"] == {"image": {"id": 301}}

    def test_unresolved_file_ref_excluded(self, mapper):
        entity = _node()
        entity["relationships"]["field_image"] = {
            "data": {"type": "file--file", "id": "missing-file"}
        }
        result = mapper.map(entity, "node__article")
        img_fields = [f for f in result.get("contentFields", []) if f["name"] == "field_image"]
        assert img_fields == []

    def test_no_relationships_returns_no_taxonomy_ids(self, mapper):
        result = mapper.map(_node(), "node__article")
        assert "taxonomyCategoryIds" not in result

    def test_title_fallback_on_missing(self, mapper):
        entity = _node(uuid="n99")
        entity["attributes"]["title"] = ""
        result = mapper.map(entity, "node__article")
        assert result["title"] == "node-n99"


# ===========================================================================
# Node → Object Entry
# ===========================================================================

class TestMapNodeAsObject:
    @pytest.fixture
    def object_mapper(self):
        cfg = _FakeConfig()
        cfg.object_types = ["node__event"]
        return DefaultFieldMapper(cfg, _FakeState())

    def test_target_type_and_object_name(self, object_mapper):
        result = object_mapper.map(_node(bundle="event"), "node__event")
        assert result["_target_type"] == "object"
        assert result["_objectName"] == "events"

    def test_field_string_flattened(self, object_mapper):
        entity = _node(bundle="event", extra_attrs={"field_location": "Madrid"})
        result = object_mapper.map(entity, "node__event")
        assert result["field_location"] == "Madrid"

    def test_rich_text_field_unwrapped(self, object_mapper):
        entity = _node(
            bundle="event",
            extra_attrs={"field_description": {"value": "raw", "processed": "<p>rendered</p>"}},
        )
        result = object_mapper.map(entity, "node__event")
        assert result["field_description"] == "<p>rendered</p>"

    def test_link_field_unwrapped_to_uri(self, object_mapper):
        entity = _node(
            bundle="event",
            extra_attrs={"field_website": {"uri": "https://example.com", "title": "Site"}},
        )
        result = object_mapper.map(entity, "node__event")
        assert result["field_website"] == "https://example.com"

    def test_date_range_uses_start_value(self, object_mapper):
        entity = _node(
            bundle="event",
            extra_attrs={"field_date": {"value": "2024-05-01", "end_value": "2024-05-03"}},
        )
        result = object_mapper.map(entity, "node__event")
        assert result["field_date"] == "2024-05-01"

    def test_list_field_joined(self, object_mapper):
        entity = _node(bundle="event", extra_attrs={"field_tags": ["python", "django"]})
        result = object_mapper.map(entity, "node__event")
        assert result["field_tags"] == "python, django"

    def test_null_field_excluded(self, object_mapper):
        entity = _node(bundle="event", extra_attrs={"field_optional": None})
        result = object_mapper.map(entity, "node__event")
        assert "field_optional" not in result

    def test_erc_format(self, object_mapper):
        result = object_mapper.map(_node(uuid="ev-99", bundle="event"), "node__event")
        assert result["externalReferenceCode"] == "drupal-node-ev-99"


# ===========================================================================
# Menu Link
# ===========================================================================

class TestMapMenuLink:
    def test_internal_uri(self, mapper):
        result = mapper.map(_menu_link(uri="internal:/about-us"), "menu_link_content__menu_link_content")
        assert result["url"] == "/web/guest/about-us"
        assert result["externalReferenceCode"] == "drupal-menu-ml1"
        assert result["name"] == "About"

    def test_external_url_preserved(self, mapper):
        result = mapper.map(
            _menu_link(uri="https://external.example.com"),
            "menu_link_content__menu_link_content",
        )
        assert result["url"] == "https://external.example.com"

    def test_entity_uri(self, mapper):
        result = mapper.map(_menu_link(uri="entity:node/5"), "menu_link_content__menu_link_content")
        assert result["url"] == "/web/guest/node/5"

    def test_route_front(self, mapper):
        result = mapper.map(_menu_link(uri="route:<front>"), "menu_link_content__menu_link_content")
        assert result["url"] == "/web/guest"

    def test_empty_uri_yields_hash(self, mapper):
        result = mapper.map(_menu_link(uri=""), "menu_link_content__menu_link_content")
        assert result["url"] == "#"

    def test_menu_name_stored(self, mapper):
        result = mapper.map(_menu_link(menu_name="footer"), "menu_link_content__menu_link_content")
        assert result["_menu_name"] == "footer"

    def test_parent_from_relationship(self, mapper):
        result = mapper.map(
            _menu_link(parent_uuid="parent-uuid-1"),
            "menu_link_content__menu_link_content",
        )
        assert result["_parent_id"] == "parent-uuid-1"

    def test_parent_from_attribute_with_prefix(self, mapper):
        result = mapper.map(
            _menu_link(parent_attr="menu_link_content:parent-uuid-2"),
            "menu_link_content__menu_link_content",
        )
        assert result["_parent_id"] == "parent-uuid-2"

    def test_no_parent_excludes_parent_id(self, mapper):
        result = mapper.map(_menu_link(), "menu_link_content__menu_link_content")
        assert "_parent_id" not in result

    def test_link_as_plain_string(self, mapper):
        entity = _menu_link()
        entity["attributes"]["link"] = "internal:/contact"
        result = mapper.map(entity, "menu_link_content__menu_link_content")
        assert result["url"] == "/web/guest/contact"


# ===========================================================================
# map() dispatch
# ===========================================================================

class TestMapDispatch:
    def test_taxonomy_vocabulary(self, mapper):
        result = mapper.map(_vocab(), "taxonomy_vocabulary")
        assert result["externalReferenceCode"].startswith("drupal-vocab-")

    def test_taxonomy_term(self, mapper):
        result = mapper.map(_term(), "taxonomy_term")
        assert result["externalReferenceCode"].startswith("drupal-term-")

    def test_taxonomy_term_with_bundle_suffix(self, mapper):
        result = mapper.map(_term(), "taxonomy_term__tags")
        assert result["externalReferenceCode"].startswith("drupal-term-")

    def test_user(self, mapper):
        result = mapper.map(_user(), "user")
        assert result["externalReferenceCode"].startswith("drupal-user-")

    def test_file(self, mapper):
        with patch.object(mapper, "_fetch_file_bytes", return_value=b""):
            result = mapper.map(_file(), "file")
        assert result["externalReferenceCode"].startswith("drupal-file-")

    def test_media_image(self, mapper):
        entity = {"id": "m1", "type": "media--image", "attributes": {}, "relationships": {}}
        with patch.object(mapper, "_fetch_file_bytes", return_value=b""):
            result = mapper.map(entity, "media__image")
        assert result["externalReferenceCode"].startswith("drupal-media-")

    def test_media_document(self, mapper):
        entity = {"id": "m2", "type": "media--document", "attributes": {}, "relationships": {}}
        result = mapper.map(entity, "media__document")
        assert result["externalReferenceCode"].startswith("drupal-media-")

    def test_node_article(self, mapper):
        result = mapper.map(_node(bundle="article"), "node__article")
        assert result["externalReferenceCode"].startswith("drupal-node-")

    def test_node_page(self, mapper):
        result = mapper.map(_node(bundle="page"), "node__page")
        assert result["externalReferenceCode"].startswith("drupal-node-")

    def test_node_as_object_type(self):
        cfg = _FakeConfig()
        cfg.object_types = ["node__event"]
        m = DefaultFieldMapper(cfg, _FakeState())
        result = m.map(_node(bundle="event"), "node__event")
        assert result["_target_type"] == "object"

    def test_menu_link(self, mapper):
        result = mapper.map(_menu_link(), "menu_link_content__menu_link_content")
        assert result["externalReferenceCode"].startswith("drupal-menu-")

    def test_unknown_entity_type_raises_value_error(self, mapper):
        with pytest.raises(ValueError, match="unrecognised entity_type"):
            mapper.map({}, "unsupported__type")
