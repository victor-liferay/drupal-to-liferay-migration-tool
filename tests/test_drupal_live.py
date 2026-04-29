"""
tests/test_drupal_live.py
-------------------------
Live integration tests for DrupalSourceConnector against a real Drupal sandbox.

These tests are marked ``@pytest.mark.live`` and are **skipped** unless the
``DRUPAL_URL`` environment variable is set (see conftest.py).

Run with:
  DRUPAL_URL=http://localhost:8888 pytest -m live -v tests/test_drupal_live.py

The sandbox must be seeded with ``docker/drupal-sandbox/seed.sh`` first.
Expected data (post-seed):
  - Vocabularies: tags, categories
  - Terms (tags): Technology > Web > PHP, News  (4 total, hierarchical)
  - Terms (categories): Articles, Tutorials     (2 total)
  - Users: admin, editor1 (editor role), author1 (author role)
  - Articles: Test Article 1-5                  (5 total, published)
  - Pages: About, Contact, Privacy Policy       (3 total)
  - Menu links: Home, About, Blog (Blog > Latest Posts)  (4 total)
"""

from __future__ import annotations

import os
import pytest

from connectors.drupal import DrupalSourceConnector
from migrator.config import MigrationConfig


# All tests in this module require a live sandbox.
pytestmark = pytest.mark.live


# ---------------------------------------------------------------------------
# connect() and entity-type discovery
# ---------------------------------------------------------------------------

class TestLiveConnect:
    def test_connect_populates_manifest(self, live_drupal: DrupalSourceConnector):
        """connect() should populate the internal entity-type manifest."""
        assert live_drupal._manifest, "Manifest should not be empty after connect()"

    def test_entity_type_discovery(self, live_drupal: DrupalSourceConnector):
        """fetch_entity_types() returns strings, in migration order, for present types."""
        types = live_drupal.fetch_entity_types()
        # Must be a list of strings (not dicts).
        assert all(isinstance(t, str) for t in types), "Expected list[str]"
        expected = {
            "taxonomy_vocabulary",
            "taxonomy_term",
            "node__article",
            "node__page",
            "user",
            "menu_link_content__menu_link_content",
        }
        keys = set(types)
        assert expected.issubset(keys), f"Missing entity types: {expected - keys}"

    def test_entity_types_are_ordered(self, live_drupal: DrupalSourceConnector):
        """taxonomy_vocabulary must come before node__article in migration order."""
        types = live_drupal.fetch_entity_types()
        assert "taxonomy_vocabulary" in types
        assert "node__article" in types
        assert types.index("taxonomy_vocabulary") < types.index("node__article")


# ---------------------------------------------------------------------------
# Taxonomy vocabularies
# ---------------------------------------------------------------------------

class TestLiveTaxonomyVocabularies:
    @pytest.fixture(scope="class")
    def vocabs(self, live_drupal: DrupalSourceConnector):
        return list(live_drupal.fetch_entities("taxonomy_vocabulary"))

    def test_vocab_count(self, vocabs):
        """Seed creates exactly 2 vocabularies: tags and categories."""
        vids = {v["attributes"]["drupal_internal__vid"] for v in vocabs}
        assert "tags" in vids
        assert "categories" in vids

    def test_vocab_has_name(self, vocabs):
        """Every vocabulary has a non-empty 'name' attribute."""
        for v in vocabs:
            assert v["attributes"].get("name"), f"Vocab missing name: {v.get('id')}"

    def test_vocab_has_uuid(self, vocabs):
        for v in vocabs:
            assert v.get("id"), "Vocabulary missing UUID"


# ---------------------------------------------------------------------------
# Taxonomy terms
# ---------------------------------------------------------------------------

class TestLiveTaxonomyTerms:
    @pytest.fixture(scope="class")
    def terms(self, live_drupal: DrupalSourceConnector):
        return list(live_drupal.fetch_entities("taxonomy_term"))

    def test_total_term_count(self, terms):
        """Seed creates 6 terms total (4 tags + 2 categories)."""
        assert len(terms) >= 6, f"Expected >= 6 terms, got {len(terms)}"

    def test_tags_terms_present(self, terms):
        names = {t["attributes"]["name"] for t in terms}
        assert {"Technology", "Web", "PHP", "News"}.issubset(names)

    def test_categories_terms_present(self, terms):
        names = {t["attributes"]["name"] for t in terms}
        assert {"Articles", "Tutorials"}.issubset(names)

    def test_hierarchy_ordering_parent_before_child(self, terms):
        """BFS ordering: Technology must appear before Web, Web before PHP."""
        names = [t["attributes"]["name"] for t in terms]
        assert "Technology" in names and "Web" in names and "PHP" in names
        idx = {n: i for i, n in enumerate(names)}
        assert idx["Technology"] < idx["Web"], "Technology must precede Web"
        assert idx["Web"] < idx["PHP"], "Web must precede PHP"

    def test_terms_have_vid(self, terms):
        """Each term must reference its parent vocabulary."""
        for t in terms:
            rels = t.get("relationships", {})
            vid_rel = rels.get("vid") or rels.get("vocabulary_id")
            assert vid_rel, f"Term {t.get('id')} missing vocabulary relationship"


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------

class TestLiveUsers:
    @pytest.fixture(scope="class")
    def users(self, live_drupal: DrupalSourceConnector):
        return list(live_drupal.fetch_entities("user"))

    def test_seeded_users_present(self, users):
        """admin, editor1, author1 must be present."""
        names = {u["attributes"].get("name", "") for u in users}
        assert "admin" in names
        assert "editor1" in names
        assert "author1" in names

    def test_users_have_mail(self, users):
        """Each user has an email address."""
        for u in users:
            assert u["attributes"].get("mail") is not None, (
                f"User {u['attributes'].get('name')} missing mail"
            )

    def test_editor1_has_roles(self, users):
        """editor1 must have _role_names with 'editor'."""
        editor = next(
            (u for u in users if u["attributes"].get("name") == "editor1"), None
        )
        assert editor is not None, "editor1 not found"
        roles = editor.get("_role_names", [])
        assert "editor" in roles, f"editor1 roles: {roles}"

    def test_author1_has_roles(self, users):
        """author1 must have _role_names with 'author'."""
        author = next(
            (u for u in users if u["attributes"].get("name") == "author1"), None
        )
        assert author is not None, "author1 not found"
        roles = author.get("_role_names", [])
        assert "author" in roles, f"author1 roles: {roles}"

    def test_no_anonymous_user_in_results(self, users):
        """The anonymous user (uid=0) should not appear in migration results."""
        for u in users:
            uid = u["attributes"].get("drupal_internal__uid")
            assert uid != 0, f"Anonymous user (uid=0) leaked into results: {u}"


# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------

class TestLiveNodes:
    @pytest.fixture(scope="class")
    def articles(self, live_drupal: DrupalSourceConnector):
        return list(live_drupal.fetch_entities("node__article"))

    @pytest.fixture(scope="class")
    def pages(self, live_drupal: DrupalSourceConnector):
        return list(live_drupal.fetch_entities("node__page"))

    def test_article_count(self, articles):
        assert len(articles) == 5, f"Expected 5 articles, got {len(articles)}"

    def test_page_count(self, pages):
        assert len(pages) == 3, f"Expected 3 pages, got {len(pages)}"

    def test_article_titles(self, articles):
        titles = {a["attributes"]["title"] for a in articles}
        for i in range(1, 6):
            assert f"Test Article {i}" in titles

    def test_page_titles(self, pages):
        titles = {p["attributes"]["title"] for p in pages}
        assert {"About", "Contact", "Privacy Policy"}.issubset(titles)

    def test_articles_are_published(self, articles):
        for a in articles:
            assert a["attributes"].get("status") is True, (
                f"Article '{a['attributes']['title']}' is not published"
            )

    def test_articles_have_body(self, articles):
        for a in articles:
            body = a["attributes"].get("body")
            assert body is not None, f"Article '{a['attributes']['title']}' has no body"
            assert body.get("value"), "Body value is empty"

    def test_articles_have_author_attached(self, articles):
        """_author must be attached by the connector (via ?include=uid)."""
        for a in articles:
            assert "_author" in a, (
                f"Article '{a['attributes']['title']}' missing _author"
            )

    def test_articles_have_tags_relationship(self, articles):
        """Articles' field_tags relationship references taxonomy_term resources."""
        for a in articles:
            tags_rel = a.get("relationships", {}).get("field_tags", {})
            data = tags_rel.get("data", [])
            if data:
                for tag_ref in data:
                    assert "id" in tag_ref, "Tag reference missing UUID"
                    assert tag_ref.get("type", "").startswith("taxonomy_term"), (
                        f"Unexpected tag type: {tag_ref.get('type')}"
                    )


# ---------------------------------------------------------------------------
# Menu links
# ---------------------------------------------------------------------------

class TestLiveMenuLinks:
    @pytest.fixture(scope="class")
    def links(self, live_drupal: DrupalSourceConnector):
        return list(live_drupal.fetch_entities("menu_link_content__menu_link_content"))

    def test_menu_link_count(self, links):
        assert len(links) == 4, f"Expected 4 menu links, got {len(links)}"

    def test_expected_titles(self, links):
        titles = {l["attributes"]["title"] for l in links}
        assert {"Home", "About", "Blog", "Latest Posts"}.issubset(titles)

    def test_hierarchy_parent_before_child(self, links):
        """Blog must appear before its child Latest Posts."""
        titles = [l["attributes"]["title"] for l in links]
        assert "Blog" in titles and "Latest Posts" in titles
        assert titles.index("Blog") < titles.index("Latest Posts"), (
            "Blog must precede Latest Posts in BFS order"
        )

    def test_latest_posts_has_parent_attribute(self, links):
        """Latest Posts stores its parent in the 'parent' attribute as
        'menu_link_content:<uuid>', not in a JSON:API relationship."""
        sub = next((l for l in links if l["attributes"]["title"] == "Latest Posts"), None)
        assert sub is not None, "Latest Posts not found"
        parent_attr = sub.get("attributes", {}).get("parent", "")
        assert parent_attr.startswith("menu_link_content:"), (
            f"Expected 'menu_link_content:<uuid>', got: '{parent_attr}'"
        )

    def test_top_level_links_have_empty_parent(self, links):
        """Home, About, Blog are top-level: their 'parent' attribute is empty/null."""
        top_level_names = {"Home", "About", "Blog"}
        for link in links:
            if link["attributes"]["title"] in top_level_names:
                parent_attr = link.get("attributes", {}).get("parent", "")
                assert not parent_attr, (
                    f"'{link['attributes']['title']}' should have no parent but has: '{parent_attr}'"
                )


# ---------------------------------------------------------------------------
# count_entities
# ---------------------------------------------------------------------------

class TestLiveCountEntities:
    def test_count_articles(self, live_drupal: DrupalSourceConnector):
        count = live_drupal.count_entities("node__article")
        assert count == 5, f"Expected 5 articles, got {count}"

    def test_count_pages(self, live_drupal: DrupalSourceConnector):
        count = live_drupal.count_entities("node__page")
        assert count == 3, f"Expected 3 pages, got {count}"

    def test_count_taxonomy_terms(self, live_drupal: DrupalSourceConnector):
        """taxonomy_term count sums across all vocab bundles (tags + categories = 6)."""
        count = live_drupal.count_entities("taxonomy_term")
        assert count is not None, "count_entities('taxonomy_term') returned None"
        assert count >= 6, f"Expected >= 6 total terms, got {count}"

    def test_count_vocabularies(self, live_drupal: DrupalSourceConnector):
        count = live_drupal.count_entities("taxonomy_vocabulary")
        assert count is not None, "count_entities('taxonomy_vocabulary') returned None"
        assert count >= 2, f"Expected >= 2 vocabularies, got {count}"

    def test_count_menu_links(self, live_drupal: DrupalSourceConnector):
        count = live_drupal.count_entities("menu_link_content__menu_link_content")
        assert count == 4, f"Expected 4 menu links, got {count}"

    def test_count_users(self, live_drupal: DrupalSourceConnector):
        count = live_drupal.count_entities("user")
        # admin + editor1 + author1 = at least 3 non-anonymous users.
        assert count is not None, "count_entities('user') returned None"
        assert count >= 3, f"Expected >= 3 users, got {count}"


# ---------------------------------------------------------------------------
# Pagination
# ---------------------------------------------------------------------------

class TestLivePagination:
    def test_small_page_size_yields_all_articles(self):
        """Forcing page size=2 should still yield all 5 articles via pagination."""
        import connectors.drupal as drupal_mod

        url = os.environ.get("DRUPAL_URL", "").rstrip("/")
        if not url:
            pytest.skip("DRUPAL_URL not set")

        original_limit = drupal_mod._PAGE_LIMIT
        try:
            drupal_mod._PAGE_LIMIT = 2
            config = MigrationConfig(
                drupal_url=url,
                drupal_user=os.environ.get("DRUPAL_USER", "admin"),
                drupal_password=os.environ.get("DRUPAL_PASSWORD", "admin"),
                liferay_url="http://localhost:8080",
                liferay_user="test@liferay.com",
                liferay_password="test",
                liferay_site_id=0,
            )
            connector = DrupalSourceConnector(config)
            connector.connect()
            articles = list(connector.fetch_entities("node__article"))
            assert len(articles) == 5, (
                f"Pagination with page_size=2 returned {len(articles)} articles, expected 5"
            )
        finally:
            drupal_mod._PAGE_LIMIT = original_limit


# ---------------------------------------------------------------------------
# Error resilience
# ---------------------------------------------------------------------------

class TestLiveErrorResilience:
    def test_unknown_entity_type_returns_empty(self, live_drupal: DrupalSourceConnector):
        """Fetching an unknown entity type should return an empty iterator."""
        results = list(live_drupal.fetch_entities("nonexistent__type"))
        assert results == []

    def test_count_unknown_type_returns_none(self, live_drupal: DrupalSourceConnector):
        """count_entities for an unknown type returns None (not an error)."""
        count = live_drupal.count_entities("nonexistent__type")
        assert count is None
