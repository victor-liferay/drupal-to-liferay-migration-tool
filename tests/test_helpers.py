"""
tests/test_helpers.py
---------------------
Unit tests for the pure helper functions in mappers/default.py.
These functions have no I/O and require no mocks.
"""

import pytest

from mappers.default import (
    _extract_html_value,
    _extract_text_value,
    _make_absolute_url,
    _make_content_field,
    _normalise_menu_uri,
)


# ---------------------------------------------------------------------------
# _extract_text_value
# ---------------------------------------------------------------------------

class TestExtractTextValue:
    def test_plain_string(self):
        assert _extract_text_value("hello world") == "hello world"

    def test_empty_string(self):
        assert _extract_text_value("") == ""

    def test_dict_with_value(self):
        assert _extract_text_value({"value": "raw text"}) == "raw text"

    def test_dict_prefers_value_over_processed(self):
        # _extract_text_value is for plain text — returns unrendered `value`
        result = _extract_text_value({"value": "raw", "processed": "<p>html</p>"})
        assert result == "raw"

    def test_dict_fallback_to_processed_when_no_value(self):
        assert _extract_text_value({"processed": "<p>html</p>"}) == "<p>html</p>"

    def test_dict_empty_returns_empty(self):
        assert _extract_text_value({}) == ""

    def test_none_returns_empty(self):
        assert _extract_text_value(None) == ""

    def test_integer_coerced_to_string(self):
        assert _extract_text_value(42) == "42"

    def test_dict_with_null_value_falls_through_to_processed(self):
        result = _extract_text_value({"value": None, "processed": "rendered"})
        assert result == "rendered"


# ---------------------------------------------------------------------------
# _extract_html_value
# ---------------------------------------------------------------------------

class TestExtractHtmlValue:
    def test_plain_string(self):
        assert _extract_html_value("<p>hello</p>") == "<p>hello</p>"

    def test_empty_string(self):
        assert _extract_html_value("") == ""

    def test_dict_prefers_processed(self):
        v = {"value": "<p>raw</p>", "processed": "<p>rendered</p>"}
        assert _extract_html_value(v) == "<p>rendered</p>"

    def test_dict_fallback_to_value(self):
        assert _extract_html_value({"value": "<p>raw</p>"}) == "<p>raw</p>"

    def test_dict_empty_returns_empty(self):
        assert _extract_html_value({}) == ""

    def test_none_returns_empty(self):
        assert _extract_html_value(None) == ""

    def test_integer_returns_empty(self):
        # Non-string, non-dict types yield ""
        assert _extract_html_value(42) == ""

    def test_html_with_special_chars_preserved(self):
        html = '<p>Hello &amp; <strong>World</strong></p>'
        assert _extract_html_value(html) == html

    def test_html_in_processed_field(self):
        v = {"processed": "<ul><li>item1</li><li>item2</li></ul>"}
        assert _extract_html_value(v) == "<ul><li>item1</li><li>item2</li></ul>"


# ---------------------------------------------------------------------------
# _make_absolute_url
# ---------------------------------------------------------------------------

class TestMakeAbsoluteUrl:
    BASE = "https://drupal.example.com"

    def test_relative_path_prepends_base(self):
        result = _make_absolute_url("/sites/default/files/img.jpg", self.BASE)
        assert result == "https://drupal.example.com/sites/default/files/img.jpg"

    def test_already_absolute_https_unchanged(self):
        url = "https://cdn.example.com/img.jpg"
        assert _make_absolute_url(url, self.BASE) == url

    def test_already_absolute_http_unchanged(self):
        url = "http://old.example.com/file.pdf"
        assert _make_absolute_url(url, self.BASE) == url

    def test_empty_string_returns_empty(self):
        assert _make_absolute_url("", self.BASE) == ""

    def test_base_trailing_slash_stripped(self):
        result = _make_absolute_url("/file.pdf", "https://drupal.example.com/")
        assert result == "https://drupal.example.com/file.pdf"

    def test_deep_nested_path(self):
        result = _make_absolute_url("/sites/default/files/2024/01/photo.jpg", self.BASE)
        assert result == "https://drupal.example.com/sites/default/files/2024/01/photo.jpg"


# ---------------------------------------------------------------------------
# _normalise_menu_uri
# ---------------------------------------------------------------------------

class TestNormaliseMenuUri:
    def test_internal_simple_alias(self):
        assert _normalise_menu_uri("internal:/about-us") == "/web/guest/about-us"

    def test_internal_node_path(self):
        assert _normalise_menu_uri("internal:/node/42") == "/web/guest/node/42"

    def test_internal_root(self):
        assert _normalise_menu_uri("internal:/") == "/web/guest/"

    def test_entity_node(self):
        assert _normalise_menu_uri("entity:node/42") == "/web/guest/node/42"

    def test_entity_taxonomy_term(self):
        assert _normalise_menu_uri("entity:taxonomy_term/7") == "/web/guest/taxonomy_term/7"

    def test_external_https(self):
        assert _normalise_menu_uri("https://example.com/page") == "https://example.com/page"

    def test_external_http(self):
        assert _normalise_menu_uri("http://example.com") == "http://example.com"

    def test_route_front(self):
        assert _normalise_menu_uri("route:<front>") == "/web/guest"

    def test_route_nolink(self):
        assert _normalise_menu_uri("route:<nolink>") == "/web/guest"

    def test_already_absolute_path(self):
        assert _normalise_menu_uri("/already/absolute") == "/already/absolute"

    def test_relative_path_gets_leading_slash(self):
        assert _normalise_menu_uri("relative/path") == "/relative/path"

    def test_empty_returns_hash(self):
        assert _normalise_menu_uri("") == "#"


# ---------------------------------------------------------------------------
# _make_content_field
# ---------------------------------------------------------------------------

class TestMakeContentField:
    def test_basic_structure(self):
        result = _make_content_field("body", {"data": "<p>hi</p>"})
        assert result == {
            "name": "body",
            "contentFieldValue": {"data": "<p>hi</p>"},
        }

    def test_image_value(self):
        result = _make_content_field("field_image", {"image": {"id": 99}})
        assert result["name"] == "field_image"
        assert result["contentFieldValue"] == {"image": {"id": 99}}

    def test_name_preserved_exactly(self):
        result = _make_content_field("field_hero_image", {"data": "x"})
        assert result["name"] == "field_hero_image"
