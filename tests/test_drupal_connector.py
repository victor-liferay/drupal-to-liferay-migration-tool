"""
tests/test_drupal_connector.py
------------------------------
Integration tests for DrupalSourceConnector using mocked HTTP responses.

Strategy
--------
All HTTP calls are intercepted by the ``responses`` library — no real Drupal
instance required.  Tests exercise the full extraction pipeline path:

  connect() → fetch_entity_types() → fetch_entities() → count_entities()

Coverage
--------
* Manifest parsing and entity-type discovery
* Taxonomy vocabularies (with translations)
* Taxonomy terms (hierarchy ordering: parent-before-child BFS)
* Users (role side-loading and _role_names attachment)
* Files
* Media (image + document, two-hop file resolution)
* Nodes (author side-loading, translation attachment, paginated)
* Menu links (hierarchy ordering)
* count_entities for all supported types
* Graceful handling of HTTP errors and missing optional fields
"""

from __future__ import annotations

import json
import pytest
import responses as rsps_lib
from responses import RequestsMock

from connectors.drupal import DrupalSourceConnector
from migrator.config import MigrationConfig

BASE = "https://drupal.test"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_config(**kwargs) -> MigrationConfig:
    defaults = dict(
        drupal_url=BASE,
        drupal_user="admin",
        drupal_password="secret",
        liferay_url="http://liferay.test:8080",
        liferay_user="test@liferay.com",
        liferay_password="test",
        liferay_site_id=20121,
        translation_languages=[],
    )
    defaults.update(kwargs)
    return MigrationConfig(**defaults)


def _connector(**kwargs) -> DrupalSourceConnector:
    return DrupalSourceConnector(_make_config(**kwargs))


def _entrypoint(extra_types: dict | None = None) -> dict:
    """Return a minimal JSON:API entrypoint response."""
    base_links = {
        "self": {"href": f"{BASE}/jsonapi/"},
        "taxonomy_vocabulary--taxonomy_vocabulary": {
            "href": f"{BASE}/jsonapi/taxonomy_vocabulary/taxonomy_vocabulary"
        },
        "taxonomy_term--tags": {
            "href": f"{BASE}/jsonapi/taxonomy_term/tags"
        },
        "user--user": {"href": f"{BASE}/jsonapi/user/user"},
        "file--file": {"href": f"{BASE}/jsonapi/file/file"},
        "media--image": {"href": f"{BASE}/jsonapi/media/image"},
        "media--document": {"href": f"{BASE}/jsonapi/media/document"},
        "node--article": {"href": f"{BASE}/jsonapi/node/article"},
        "menu_link_content--menu_link_content": {
            "href": f"{BASE}/jsonapi/menu_link_content/menu_link_content"
        },
        "node_type--node_type": {"href": f"{BASE}/jsonapi/node_type/node_type"},
    }
    if extra_types:
        base_links.update(extra_types)
    return {"links": base_links}


def _page(data: list, next_href: str | None = None, count: int | None = None) -> dict:
    """Wrap a list of resource objects in a JSON:API collection response."""
    resp: dict = {"data": data, "links": {}, "included": []}
    if next_href:
        resp["links"]["next"] = {"href": next_href}
    if count is not None:
        resp["meta"] = {"count": count}
    return resp


def _vocab_resource(uuid: str, name: str, vid: str = "tags") -> dict:
    return {
        "id": uuid,
        "type": "taxonomy_vocabulary--taxonomy_vocabulary",
        "attributes": {
            "name": name,
            "drupal_internal__vid": vid,
            "description": f"Description of {name}",
        },
        "relationships": {},
    }


def _term_resource(
    uuid: str,
    name: str,
    vid_uuid: str,
    parent_uuid: str = "virtual",
) -> dict:
    return {
        "id": uuid,
        "type": "taxonomy_term--tags",
        "attributes": {"name": name, "description": {"processed": f"<p>{name}</p>"}},
        "relationships": {
            "vid": {"data": {"id": vid_uuid, "type": "taxonomy_vocabulary--taxonomy_vocabulary"}},
            "parent": {"data": [{"id": parent_uuid, "type": "taxonomy_term--tags"}]},
        },
    }


def _user_resource(uuid: str, name: str, mail: str, role_uuids: list[str] | None = None) -> dict:
    return {
        "id": uuid,
        "type": "user--user",
        "attributes": {"name": name, "mail": mail, "drupal_internal__uid": 2},
        "relationships": {
            "roles": {
                "data": [
                    {"id": r, "type": "user_role--user_role"} for r in (role_uuids or [])
                ]
            }
        },
    }


def _role_resource(uuid: str, machine_name: str) -> dict:
    return {
        "id": uuid,
        "type": "user_role--user_role",
        "attributes": {"drupal_internal__id": machine_name, "label": machine_name},
    }


def _file_resource(uuid: str, filename: str, uri_path: str) -> dict:
    return {
        "id": uuid,
        "type": "file--file",
        "attributes": {
            "filename": filename,
            "status": True,
            "uri": {"url": f"/sites/default/files/{uri_path}", "value": f"public://{uri_path}"},
            "drupal_internal__fid": 1,
        },
        "relationships": {},
    }


def _media_resource(uuid: str, name: str, file_uuid: str) -> dict:
    return {
        "id": uuid,
        "type": "media--image",
        "attributes": {"name": name},
        "relationships": {
            "field_media_image": {
                "data": {"id": file_uuid, "type": "file--file"}
            }
        },
    }


def _node_resource(uuid: str, title: str, author_uuid: str) -> dict:
    return {
        "id": uuid,
        "type": "node--article",
        "attributes": {
            "title": title,
            "created": "2024-03-01T12:00:00Z",
            "body": {"processed": "<p>Body text</p>", "value": "Body text", "summary": ""},
            "path": {"alias": f"/{title.lower().replace(' ', '-')}"},
        },
        "relationships": {
            "uid": {"data": {"id": author_uuid, "type": "user--user"}},
            "field_tags": {"data": []},
        },
    }


def _menu_link_resource(
    uuid: str,
    title: str,
    menu_name: str,
    parent_attr: str = "",
) -> dict:
    return {
        "id": uuid,
        "type": "menu_link_content--menu_link_content",
        "attributes": {
            "title": title,
            "menu_name": menu_name,
            "link": {"uri": f"internal:/node/1"},
            "parent": parent_attr,
        },
        "relationships": {},
    }


# ---------------------------------------------------------------------------
# Tests: connect() and manifest parsing
# ---------------------------------------------------------------------------

class TestConnect:

    @rsps_lib.activate
    def test_connect_builds_manifest(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        conn = _connector()
        conn.connect()
        types = conn.fetch_entity_types()
        assert "taxonomy_vocabulary" in types
        assert "user" in types
        assert "node__article" in types

    @rsps_lib.activate
    def test_connect_raises_on_http_error(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", status=500)
        conn = _connector()
        with pytest.raises(ConnectionError):
            conn.connect()

    @rsps_lib.activate
    def test_manifest_excludes_self_link(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        conn = _connector()
        conn.connect()
        types = conn.fetch_entity_types()
        assert "self" not in types

    @rsps_lib.activate
    def test_fetch_entity_types_respects_migration_order(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        conn = _connector()
        conn.connect()
        types = conn.fetch_entity_types()
        # taxonomy_vocabulary must precede taxonomy_term
        assert types.index("taxonomy_vocabulary") < types.index("taxonomy_term")
        # users must come before nodes
        assert types.index("user") < types.index("node__article")


# ---------------------------------------------------------------------------
# Tests: Taxonomy vocabularies
# ---------------------------------------------------------------------------

class TestTaxonomyVocabularies:

    @rsps_lib.activate
    def test_fetches_all_vocabularies(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/taxonomy_vocabulary/taxonomy_vocabulary",
            json=_page([
                _vocab_resource("v1", "Tags"),
                _vocab_resource("v2", "Categories", vid="categories"),
            ], count=2),
        )
        conn = _connector()
        conn.connect()
        vocabs = list(conn.fetch_entities("taxonomy_vocabulary"))
        assert len(vocabs) == 2
        names = {v["attributes"]["name"] for v in vocabs}
        assert names == {"Tags", "Categories"}

    @rsps_lib.activate
    def test_vocabulary_no_translations_when_not_configured(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/taxonomy_vocabulary/taxonomy_vocabulary",
            json=_page([_vocab_resource("v1", "Tags")]),
        )
        conn = _connector()
        conn.connect()
        vocabs = list(conn.fetch_entities("taxonomy_vocabulary"))
        assert "_translations" not in vocabs[0]

    @rsps_lib.activate
    def test_vocabulary_attaches_translations(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/taxonomy_vocabulary/taxonomy_vocabulary",
            json=_page([_vocab_resource("v1", "Tags")]),
        )
        # Translation endpoint
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/taxonomy_vocabulary/taxonomy_vocabulary/v1",
            json={"data": {"id": "v1", "attributes": {"name": "Etiquetas", "description": ""}}},
        )
        conn = _connector(translation_languages=["es"])
        conn.connect()
        vocabs = list(conn.fetch_entities("taxonomy_vocabulary"))
        assert "_translations" in vocabs[0]
        assert "es" in vocabs[0]["_translations"]
        assert vocabs[0]["_translations"]["es"]["name"] == "Etiquetas"

    @rsps_lib.activate
    def test_count_entities_vocabulary(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/taxonomy_vocabulary/taxonomy_vocabulary",
            json=_page([], count=7),
        )
        conn = _connector()
        conn.connect()
        assert conn.count_entities("taxonomy_vocabulary") == 7


# ---------------------------------------------------------------------------
# Tests: Taxonomy terms (hierarchy)
# ---------------------------------------------------------------------------

class TestTaxonomyTerms:

    @rsps_lib.activate
    def test_terms_yielded_parent_before_child(self):
        """Terms must come out root → child → grandchild regardless of API order."""
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        grandchild = _term_resource("gc1", "Grandchild", "v1", parent_uuid="ch1")
        child = _term_resource("ch1", "Child", "v1", parent_uuid="r1")
        root = _term_resource("r1", "Root", "v1")
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/taxonomy_term/tags",
            # API returns grandchild first — connector must reorder
            json=_page([grandchild, child, root], count=3),
        )
        conn = _connector()
        conn.connect()
        terms = list(conn.fetch_entities("taxonomy_term"))
        ids = [t["id"] for t in terms]
        assert ids.index("r1") < ids.index("ch1") < ids.index("gc1"), \
            f"Wrong hierarchy order: {ids}"

    @rsps_lib.activate
    def test_orphan_terms_appended_at_end(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        orphan = _term_resource("orphan", "Orphan", "v1", parent_uuid="nonexistent-uuid")
        root = _term_resource("r1", "Root", "v1")
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/taxonomy_term/tags",
            json=_page([root, orphan]),
        )
        conn = _connector()
        conn.connect()
        terms = list(conn.fetch_entities("taxonomy_term"))
        ids = [t["id"] for t in terms]
        assert ids[-1] == "orphan", f"Orphan should be last: {ids}"

    @rsps_lib.activate
    def test_count_entities_terms_sums_vocabularies(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        # tags vocab
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/taxonomy_term/tags",
            json=_page([], count=12),
        )
        conn = _connector()
        conn.connect()
        assert conn.count_entities("taxonomy_term") == 12


# ---------------------------------------------------------------------------
# Tests: Users (with role side-loading)
# ---------------------------------------------------------------------------

class TestUsers:

    @rsps_lib.activate
    def test_fetches_users_with_roles(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        editor_role = _role_resource("role-editor-uuid", "editor")
        user = _user_resource("u1", "alice", "alice@example.com", ["role-editor-uuid"])
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/user/user",
            json=_page([user], count=1) | {"included": [editor_role]},
        )
        conn = _connector()
        conn.connect()
        users = list(conn.fetch_entities("user"))
        assert len(users) == 1
        assert users[0]["_role_names"] == ["editor"]

    @rsps_lib.activate
    def test_user_without_roles_has_no_role_names(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        user = _user_resource("u2", "bob", "bob@example.com")
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/user/user",
            json=_page([user]),
        )
        conn = _connector()
        conn.connect()
        users = list(conn.fetch_entities("user"))
        assert "_role_names" not in users[0]

    @rsps_lib.activate
    def test_multiple_roles_attached(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        roles = [
            _role_resource("r1", "administrator"),
            _role_resource("r2", "editor"),
        ]
        user = _user_resource("u3", "carol", "carol@example.com", ["r1", "r2"])
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/user/user",
            json=_page([user]) | {"included": roles},
        )
        conn = _connector()
        conn.connect()
        users = list(conn.fetch_entities("user"))
        assert set(users[0]["_role_names"]) == {"administrator", "editor"}

    @rsps_lib.activate
    def test_count_entities_user(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/user/user",
            json=_page([], count=42),
        )
        conn = _connector()
        conn.connect()
        assert conn.count_entities("user") == 42


# ---------------------------------------------------------------------------
# Tests: Files
# ---------------------------------------------------------------------------

class TestFiles:

    @rsps_lib.activate
    def test_fetches_permanent_files(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/file/file",
            json=_page([
                _file_resource("f1", "photo.jpg", "images/photo.jpg"),
                _file_resource("f2", "doc.pdf", "docs/doc.pdf"),
            ], count=2),
        )
        conn = _connector()
        conn.connect()
        files = list(conn.fetch_entities("file"))
        assert len(files) == 2
        filenames = {f["attributes"]["filename"] for f in files}
        assert filenames == {"photo.jpg", "doc.pdf"}

    @rsps_lib.activate
    def test_file_uri_preserved(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/file/file",
            json=_page([_file_resource("f1", "img.png", "2024/img.png")]),
        )
        conn = _connector()
        conn.connect()
        files = list(conn.fetch_entities("file"))
        uri = files[0]["attributes"]["uri"]
        assert uri["value"] == "public://2024/img.png"

    @rsps_lib.activate
    def test_count_entities_file(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/file/file",
            json=_page([], count=33),
        )
        conn = _connector()
        conn.connect()
        assert conn.count_entities("file") == 33


# ---------------------------------------------------------------------------
# Tests: Media
# ---------------------------------------------------------------------------

class TestMedia:

    @rsps_lib.activate
    def test_fetches_media_with_resolved_file(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        file_entity = _file_resource("f1", "hero.jpg", "hero/hero.jpg")
        media = _media_resource("m1", "Hero Image", "f1")
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/media/image",
            json=_page([media]) | {"included": [file_entity]},
        )
        conn = _connector()
        conn.connect()
        items = list(conn.fetch_entities("media__image"))
        assert len(items) == 1
        assert items[0]["attributes"]["name"] == "Hero Image"
        # Resolved file should be attached
        assert items[0].get("_resolved_file") is not None
        assert items[0]["_resolved_file"]["id"] == "f1"

    @rsps_lib.activate
    def test_media_without_resolved_file_still_yielded(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        media = _media_resource("m2", "Orphan Media", "f-nonexistent")
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/media/image",
            json=_page([media]),  # no included
        )
        conn = _connector()
        conn.connect()
        items = list(conn.fetch_entities("media__image"))
        assert len(items) == 1
        assert items[0].get("_resolved_file") is None

    @rsps_lib.activate
    def test_count_entities_media_image(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/media/image",
            json=_page([], count=8),
        )
        conn = _connector()
        conn.connect()
        assert conn.count_entities("media__image") == 8


# ---------------------------------------------------------------------------
# Tests: Nodes (pagination + author attachment + translations)
# ---------------------------------------------------------------------------

class TestNodes:

    @rsps_lib.activate
    def test_fetches_nodes_with_author(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        author = _user_resource("u1", "alice", "alice@example.com")
        node = _node_resource("n1", "First Article", "u1")
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/node/article",
            json=_page([node]) | {"included": [author]},
        )
        conn = _connector()
        conn.connect()
        nodes = list(conn.fetch_entities("node__article"))
        assert len(nodes) == 1
        assert nodes[0]["attributes"]["title"] == "First Article"
        # Author should be attached
        assert nodes[0].get("_author") is not None
        assert nodes[0]["_author"]["id"] == "u1"

    @rsps_lib.activate
    def test_node_without_author_still_yielded(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        node = _node_resource("n2", "No Author", "unknown-user")
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/node/article",
            json=_page([node]),  # no included
        )
        conn = _connector()
        conn.connect()
        nodes = list(conn.fetch_entities("node__article"))
        assert len(nodes) == 1
        assert "_author" not in nodes[0]

    @rsps_lib.activate
    def test_node_pagination_yields_all_pages(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        page2_url = f"{BASE}/jsonapi/node/article?page[offset]=50"
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/node/article",
            json=_page(
                [_node_resource("n1", "Page1 Article", "u1")],
                next_href=page2_url,
            ),
        )
        rsps_lib.add(
            rsps_lib.GET,
            page2_url,
            json=_page([_node_resource("n2", "Page2 Article", "u1")]),
        )
        conn = _connector()
        conn.connect()
        nodes = list(conn.fetch_entities("node__article"))
        assert len(nodes) == 2
        titles = {n["attributes"]["title"] for n in nodes}
        assert titles == {"Page1 Article", "Page2 Article"}

    @rsps_lib.activate
    def test_node_attaches_translations(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        node = _node_resource("n3", "My Article", "u1")
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/node/article",
            json=_page([node]),
        )
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/node/article/n3",
            json={"data": {"id": "n3", "attributes": {"title": "Mi Articulo"}}},
        )
        conn = _connector(translation_languages=["es"])
        conn.connect()
        nodes = list(conn.fetch_entities("node__article"))
        assert "_translations" in nodes[0]
        assert nodes[0]["_translations"]["es"]["title"] == "Mi Articulo"

    @rsps_lib.activate
    def test_count_entities_node(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/node/article",
            json=_page([], count=150),
        )
        conn = _connector()
        conn.connect()
        assert conn.count_entities("node__article") == 150


# ---------------------------------------------------------------------------
# Tests: Menu links (hierarchy ordering)
# ---------------------------------------------------------------------------

class TestMenuLinks:

    @rsps_lib.activate
    def test_menu_links_yielded_parent_before_child(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        child = _menu_link_resource("child-1", "Child Page", "main",
                                    parent_attr="menu_link_content:root-1")
        root = _menu_link_resource("root-1", "Root Page", "main")
        # API returns child first; connector must reorder
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/menu_link_content/menu_link_content",
            json=_page([child, root]),
        )
        conn = _connector()
        conn.connect()
        links = list(conn.fetch_entities("menu_link_content__menu_link_content"))
        ids = [l["id"] for l in links]
        assert ids.index("root-1") < ids.index("child-1"), \
            f"Parent must come before child, got: {ids}"

    @rsps_lib.activate
    def test_menu_links_multi_level_hierarchy(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        grandchild = _menu_link_resource("gc", "Grandchild", "main",
                                         parent_attr="menu_link_content:ch")
        child = _menu_link_resource("ch", "Child", "main",
                                    parent_attr="menu_link_content:root")
        root = _menu_link_resource("root", "Root", "main")
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/menu_link_content/menu_link_content",
            json=_page([grandchild, child, root]),
        )
        conn = _connector()
        conn.connect()
        links = list(conn.fetch_entities("menu_link_content__menu_link_content"))
        ids = [l["id"] for l in links]
        assert ids.index("root") < ids.index("ch") < ids.index("gc"), \
            f"Wrong multi-level order: {ids}"

    @rsps_lib.activate
    def test_menu_links_multiple_roots(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        root_a = _menu_link_resource("a", "Root A", "main")
        root_b = _menu_link_resource("b", "Root B", "main")
        child_of_a = _menu_link_resource("c", "Child of A", "main",
                                         parent_attr="menu_link_content:a")
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/menu_link_content/menu_link_content",
            json=_page([child_of_a, root_b, root_a]),
        )
        conn = _connector()
        conn.connect()
        links = list(conn.fetch_entities("menu_link_content__menu_link_content"))
        ids = [l["id"] for l in links]
        assert ids.index("a") < ids.index("c")
        assert "b" in ids

    @rsps_lib.activate
    def test_count_entities_menu_links(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/menu_link_content/menu_link_content",
            json=_page([], count=25),
        )
        conn = _connector()
        conn.connect()
        assert conn.count_entities("menu_link_content__menu_link_content") == 25


# ---------------------------------------------------------------------------
# Tests: count_entities edge cases
# ---------------------------------------------------------------------------

class TestCountEntities:

    @rsps_lib.activate
    def test_count_returns_none_for_unknown_type(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        conn = _connector()
        conn.connect()
        assert conn.count_entities("nonexistent_type") is None

    @rsps_lib.activate
    def test_count_returns_none_on_http_error(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/file/file", status=500)
        conn = _connector()
        conn.connect()
        # Should swallow the error and return None
        assert conn.count_entities("file") is None

    @rsps_lib.activate
    def test_count_returns_none_when_meta_absent(self):
        rsps_lib.add(rsps_lib.GET, f"{BASE}/jsonapi/", json=_entrypoint())
        rsps_lib.add(
            rsps_lib.GET,
            f"{BASE}/jsonapi/file/file",
            # No meta.count in response
            json={"data": [], "links": {}},
        )
        conn = _connector()
        conn.connect()
        assert conn.count_entities("file") is None


# ---------------------------------------------------------------------------
# Tests: fetch_entities before connect() raises
# ---------------------------------------------------------------------------

class TestRequiresConnect:

    def test_fetch_entities_before_connect_raises(self):
        conn = _connector()
        with pytest.raises(RuntimeError, match="connect"):
            list(conn.fetch_entities("user"))

    def test_count_entities_before_connect_raises(self):
        conn = _connector()
        with pytest.raises(RuntimeError, match="connect"):
            conn.count_entities("user")
