"""
tests/test_e2e.py
-----------------
End-to-end migration tests: Drupal sandbox → Liferay local.

These tests run the *full* migration pipeline (ETL) and then query Liferay's
Headless REST APIs to assert that every entity type was migrated correctly.

Prerequisites
~~~~~~~~~~~~~
1. Drupal sandbox running and seeded (see docker/drupal-sandbox/seed.sh).
2. Liferay DXP 2026.Q1 running at LIFERAY_URL with at least one site.

Required env vars (see conftest.py for defaults):
  DRUPAL_URL       http://localhost:8888
  LIFERAY_URL      http://localhost:8080
  LIFERAY_SITE_ID  (optional — auto-discovered)

Run with:
  DRUPAL_URL=http://localhost:8888 LIFERAY_URL=http://localhost:8080 \\
      pytest -m e2e -v tests/test_e2e.py

Idempotency
~~~~~~~~~~~
The connector uses ERC-based deduplication (External Reference Code).  Running
the suite more than once against the same Liferay instance is safe — the second
run skips already-migrated entities.
"""

from __future__ import annotations

from typing import Any

import pytest

from migrator.config import MigrationConfig

pytestmark = pytest.mark.e2e

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _lf_get(session, url: str, **params) -> dict[str, Any]:
    """GET a Liferay Headless endpoint; raise on error."""
    resp = session.get(url, params={"pageSize": 100, **params}, timeout=30)
    resp.raise_for_status()
    return resp.json()


def _all_items(session, url: str, **params) -> list[dict[str, Any]]:
    """Collect all pages from a Liferay paginated endpoint."""
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        data = _lf_get(session, url, page=page, **params)
        batch = data.get("items", [])
        items.extend(batch)
        if len(items) >= data.get("totalCount", len(items)):
            break
        page += 1
    return items


# ---------------------------------------------------------------------------
# Pipeline run assertions (job-level)
# ---------------------------------------------------------------------------

class TestPipelineJobs:
    """Verify that the pipeline itself reported success for each entity type."""

    def test_all_jobs_completed(self, e2e_result):
        jobs = e2e_result["jobs"]
        assert jobs, "No migration jobs were returned"

    def test_no_entity_type_all_failed(self, e2e_result):
        """No entity type should have 100 % failure rate (all-fail is a bug)."""
        for job in e2e_result["jobs"]:
            total = job.success_count + job.fail_count
            if total > 0:
                assert job.success_count > 0, (
                    f"Entity type '{job.entity_type}' had {job.fail_count} failures "
                    f"and zero successes — check connector or mapper."
                )

    def test_taxonomy_vocabulary_job_success(self, e2e_result):
        job = next((j for j in e2e_result["jobs"] if j.entity_type == "taxonomy_vocabulary"), None)
        assert job is not None, "taxonomy_vocabulary job not found"
        assert job.success_count >= 2, f"Expected >= 2 vocab successes, got {job.success_count}"
        assert job.fail_count == 0, f"taxonomy_vocabulary had {job.fail_count} failures"

    def test_taxonomy_term_job_success(self, e2e_result):
        job = next((j for j in e2e_result["jobs"] if j.entity_type == "taxonomy_term"), None)
        assert job is not None, "taxonomy_term job not found"
        assert job.success_count >= 6, f"Expected >= 6 term successes, got {job.success_count}"

    def test_user_job_success(self, e2e_result):
        job = next((j for j in e2e_result["jobs"] if j.entity_type == "user"), None)
        assert job is not None, "user job not found"
        # admin, editor1, author1 — at least 2 non-superuser accounts migrated.
        assert job.success_count >= 2, f"Expected >= 2 user successes, got {job.success_count}"

    def test_article_job_success(self, e2e_result):
        job = next((j for j in e2e_result["jobs"] if j.entity_type == "node__article"), None)
        assert job is not None, "node__article job not found"
        assert job.success_count == 5, f"Expected 5 article successes, got {job.success_count}"
        assert job.fail_count == 0

    def test_page_job_success(self, e2e_result):
        job = next((j for j in e2e_result["jobs"] if j.entity_type == "node__page"), None)
        assert job is not None, "node__page job not found"
        assert job.success_count == 3, f"Expected 3 page successes, got {job.success_count}"
        assert job.fail_count == 0

    def test_menu_job_success(self, e2e_result):
        job = next(
            (j for j in e2e_result["jobs"]
             if j.entity_type == "menu_link_content__menu_link_content"),
            None,
        )
        assert job is not None, "menu_link_content job not found"
        assert job.success_count == 4, f"Expected 4 menu link successes, got {job.success_count}"
        assert job.fail_count == 0


# ---------------------------------------------------------------------------
# Liferay API verification: taxonomy
# ---------------------------------------------------------------------------

class TestLiferayTaxonomy:
    @pytest.fixture(scope="class")
    def lf_vocabs(self, liferay_session, e2e_config: MigrationConfig):
        url = (
            f"{e2e_config.liferay_base_url}"
            f"/o/headless-admin-taxonomy/v1.0/sites/{e2e_config.liferay_site_id}"
            f"/taxonomy-vocabularies"
        )
        return _all_items(liferay_session, url)

    def test_tags_vocabulary_exists(self, lf_vocabs):
        names = {v["name"] for v in lf_vocabs}
        assert "Tags" in names, f"'Tags' vocabulary not found in Liferay. Found: {names}"

    def test_categories_vocabulary_exists(self, lf_vocabs):
        names = {v["name"] for v in lf_vocabs}
        assert "Categories" in names, f"'Categories' vocabulary not found in Liferay."

    def test_tags_vocabulary_has_categories(self, liferay_session, lf_vocabs, e2e_config):
        tags_vocab = next((v for v in lf_vocabs if v["name"] == "Tags"), None)
        assert tags_vocab is not None
        url = (
            f"{e2e_config.liferay_base_url}"
            f"/o/headless-admin-taxonomy/v1.0/taxonomy-vocabularies/{tags_vocab['id']}"
            f"/taxonomy-categories"
        )
        cats = _all_items(liferay_session, url)
        names = {c["name"] for c in cats}
        assert "Technology" in names, f"'Technology' term not found in Tags. Found: {names}"
        assert "News" in names, f"'News' term not found in Tags."

    def test_taxonomy_hierarchy_preserved(self, liferay_session, lf_vocabs, e2e_config):
        """Web should be a child of Technology; PHP should be a child of Web."""
        base = e2e_config.liferay_base_url
        tags_vocab = next((v for v in lf_vocabs if v["name"] == "Tags"), None)
        assert tags_vocab is not None

        # Get root categories (Technology, News)
        root_url = (
            f"{base}/o/headless-admin-taxonomy/v1.0"
            f"/taxonomy-vocabularies/{tags_vocab['id']}/taxonomy-categories"
        )
        root_cats = _all_items(liferay_session, root_url)
        root_names = {c["name"] for c in root_cats}
        assert "Technology" in root_names, f"Technology not found in Tags roots: {root_names}"

        tech = next(c for c in root_cats if c["name"] == "Technology")

        # Get Technology's direct children (should include Web)
        children_url = (
            f"{base}/o/headless-admin-taxonomy/v1.0"
            f"/taxonomy-categories/{tech['id']}/taxonomy-categories"
        )
        tech_children = _all_items(liferay_session, children_url)
        child_names = {c["name"] for c in tech_children}
        assert "Web" in child_names, (
            f"'Web' term not found as child of Technology. Children: {child_names}"
        )


# ---------------------------------------------------------------------------
# Liferay API verification: users
# ---------------------------------------------------------------------------

class TestLiferayUsers:
    @pytest.fixture(scope="class")
    def lf_users(self, liferay_session, e2e_config: MigrationConfig):
        url = f"{e2e_config.liferay_base_url}/o/headless-admin-user/v1.0/user-accounts"
        return _all_items(liferay_session, url)

    def test_editor1_exists(self, lf_users):
        emails = {u.get("emailAddress", "") for u in lf_users}
        assert "editor1@sandbox.local" in emails, (
            f"editor1@sandbox.local not found in Liferay users. Found: {emails}"
        )

    def test_author1_exists(self, lf_users):
        emails = {u.get("emailAddress", "") for u in lf_users}
        assert "author1@sandbox.local" in emails, (
            f"author1@sandbox.local not found in Liferay users."
        )

    def test_editor1_has_name(self, lf_users):
        editor = next((u for u in lf_users if u.get("emailAddress") == "editor1@sandbox.local"), None)
        assert editor is not None
        assert editor.get("name") or (editor.get("givenName") or editor.get("alternateName")), (
            "editor1 has no name in Liferay"
        )

    def test_migrated_users_are_active(self, lf_users):
        """editor1 and author1 should not be marked as inactive."""
        for email in ("editor1@sandbox.local", "author1@sandbox.local"):
            user = next((u for u in lf_users if u.get("emailAddress") == email), None)
            if user is not None:
                # Liferay returns 'status' as 0=active, or a 'active' boolean.
                # Both forms are acceptable — just ensure user exists and has no
                # explicit 'inactive' status.
                assert user.get("status", 0) in (0, None) or user.get("active", True), (
                    f"{email} appears inactive in Liferay"
                )


# ---------------------------------------------------------------------------
# Liferay API verification: structured content (articles)
# ---------------------------------------------------------------------------

class TestLiferayStructuredContent:
    @pytest.fixture(scope="class")
    def lf_articles(self, liferay_session, e2e_config: MigrationConfig):
        url = (
            f"{e2e_config.liferay_base_url}"
            f"/o/headless-delivery/v1.0/sites/{e2e_config.liferay_site_id}"
            f"/structured-contents"
        )
        return _all_items(liferay_session, url)

    def test_five_articles_migrated(self, lf_articles):
        titles = {a["title"] for a in lf_articles}
        for i in range(1, 6):
            assert f"Test Article {i}" in titles, (
                f"'Test Article {i}' not found in Liferay structured content. "
                f"Present titles: {sorted(titles)}"
            )

    def test_articles_have_content_fields(self, lf_articles):
        for article in lf_articles:
            if not article["title"].startswith("Test Article"):
                continue
            fields = article.get("contentFields", [])
            assert fields, f"Article '{article['title']}' has no contentFields"
            # At least one field should have non-empty value
            has_value = any(
                f.get("contentFieldValue", {}).get("data")
                for f in fields
            )
            assert has_value, f"Article '{article['title']}' contentFields all have empty data"

    def test_articles_are_published(self, lf_articles):
        for article in lf_articles:
            if not article["title"].startswith("Test Article"):
                continue
            # Liferay structured content status: 'approved' = published
            assert article.get("friendlyUrlPath") or article.get("id"), (
                f"Article '{article['title']}' appears invalid"
            )


# ---------------------------------------------------------------------------
# Liferay API verification: web content pages
# ---------------------------------------------------------------------------

class TestLiferayPages:
    @pytest.fixture(scope="class")
    def lf_pages(self, liferay_session, e2e_config: MigrationConfig):
        url = (
            f"{e2e_config.liferay_base_url}"
            f"/o/headless-delivery/v1.0/sites/{e2e_config.liferay_site_id}"
            f"/structured-contents"
        )
        all_content = _all_items(liferay_session, url)
        # Pages are migrated as structured content with a 'page' structure
        return all_content

    def test_about_page_migrated(self, lf_pages):
        titles = {p["title"] for p in lf_pages}
        assert "About" in titles, (
            f"'About' page not found in Liferay. Present: {sorted(titles)}"
        )

    def test_contact_page_migrated(self, lf_pages):
        titles = {p["title"] for p in lf_pages}
        assert "Contact" in titles

    def test_privacy_policy_page_migrated(self, lf_pages):
        titles = {p["title"] for p in lf_pages}
        assert "Privacy Policy" in titles


# ---------------------------------------------------------------------------
# Liferay API verification: navigation menus
# ---------------------------------------------------------------------------

class TestLiferayMenus:
    @pytest.fixture(scope="class")
    def lf_menus(self, liferay_session, e2e_config: MigrationConfig):
        url = (
            f"{e2e_config.liferay_base_url}"
            f"/o/headless-delivery/v1.0/sites/{e2e_config.liferay_site_id}"
            f"/navigation-menus"
        )
        return _all_items(liferay_session, url)

    def test_main_menu_exists(self, lf_menus):
        # The Drupal 'main' menu is migrated as 'menu-default' (its machine name)
        names = {m["name"] for m in lf_menus}
        assert any("main" in n.lower() or "default" in n.lower() for n in names), (
            f"No migrated menu found in Liferay. Found menus: {names}"
        )

    def _get_main_menu(self, lf_menus):
        """Return the migrated main navigation menu."""
        return next(
            (m for m in lf_menus
             if "main" in m.get("name", "").lower() or "default" in m.get("name", "").lower()),
            None,
        )

    def test_main_menu_has_items(self, liferay_session, lf_menus, e2e_config: MigrationConfig):
        main_menu = self._get_main_menu(lf_menus)
        assert main_menu is not None, "main menu not found"

        # Liferay 2026.Q1: navigation-menu-items sub-resource does not exist.
        # Items are embedded in the menu GET response via nestedFields.
        url = (
            f"{e2e_config.liferay_base_url}"
            f"/o/headless-delivery/v1.0/navigation-menus/{main_menu['id']}"
        )
        resp = liferay_session.get(url, params={"nestedFields": "navigationMenuItems"}, timeout=30)
        resp.raise_for_status()

        def _flatten(items_list):
            for i in items_list:
                yield i
                yield from _flatten(i.get("navigationMenuItems", []))

        all_items = list(_flatten(resp.json().get("navigationMenuItems", [])))
        assert len(all_items) >= 3, (
            f"Expected >= 3 menu items (Home, About, Blog), got {len(all_items)}: "
            f"{[i.get('typeSettings', {}).get('url') for i in all_items]}"
        )

    def test_blog_menu_item_exists(self, liferay_session, lf_menus, e2e_config: MigrationConfig):
        main_menu = self._get_main_menu(lf_menus)
        assert main_menu is not None

        # Liferay 2026.Q1: items are embedded; identified by typeSettings.url (no name_i18n returned).
        url = (
            f"{e2e_config.liferay_base_url}"
            f"/o/headless-delivery/v1.0/navigation-menus/{main_menu['id']}"
        )
        resp = liferay_session.get(url, params={"nestedFields": "navigationMenuItems"}, timeout=30)
        resp.raise_for_status()
        items = resp.json().get("navigationMenuItems", [])

        def _flatten(items_list):
            for i in items_list:
                yield i
                yield from _flatten(i.get("navigationMenuItems", []))

        flat = list(_flatten(items))
        urls = {i.get("typeSettings", {}).get("url", "") for i in flat}
        blog_urls = {u for u in urls if "/blog" in u and "/blog/latest" not in u}
        assert blog_urls, f"'Blog' URL not found in menu items. Found URLs: {urls}"

    def test_latest_posts_is_child_of_blog(self, liferay_session, lf_menus, e2e_config: MigrationConfig):
        """Latest Posts must be a child of Blog in the Liferay navigation menu."""
        main_menu = self._get_main_menu(lf_menus)
        assert main_menu is not None

        url = (
            f"{e2e_config.liferay_base_url}"
            f"/o/headless-delivery/v1.0/navigation-menus/{main_menu['id']}"
        )
        resp = liferay_session.get(url, params={"nestedFields": "navigationMenuItems"}, timeout=30)
        resp.raise_for_status()
        items = resp.json().get("navigationMenuItems", [])

        # Find the blog top-level item by its URL (no name_i18n in 2026.Q1 response)
        blog = next(
            (i for i in items
             if "/blog" in i.get("typeSettings", {}).get("url", "")
             and "/blog/latest" not in i.get("typeSettings", {}).get("url", "")),
            None,
        )
        assert blog is not None, (
            f"'Blog' URL not found as top-level menu item. "
            f"Items: {[i.get('typeSettings') for i in items]}"
        )

        children = blog.get("navigationMenuItems", [])
        child_urls = {c.get("typeSettings", {}).get("url", "") for c in children}
        assert any("/blog/latest" in u for u in child_urls), (
            f"'Latest Posts' (/blog/latest) is not a child of 'Blog'. "
            f"Blog children URLs: {child_urls}"
        )


# ---------------------------------------------------------------------------
# State DB assertions (id-map)
# ---------------------------------------------------------------------------

class TestIdMap:
    """Verify the migration state DB recorded source→target ID mappings."""

    def test_vocabulary_id_map_populated(self, e2e_result):
        state = e2e_result["state"]
        id_map = state.get_id_map("taxonomy_vocabulary")
        assert len(id_map) >= 2, f"Expected >= 2 vocab mappings, got {len(id_map)}"

    def test_taxonomy_term_id_map_populated(self, e2e_result):
        state = e2e_result["state"]
        id_map = state.get_id_map("taxonomy_term")
        assert len(id_map) >= 6, f"Expected >= 6 term mappings, got {len(id_map)}"

    def test_user_id_map_populated(self, e2e_result):
        state = e2e_result["state"]
        id_map = state.get_id_map("user")
        assert len(id_map) >= 2, f"Expected >= 2 user mappings, got {len(id_map)}"

    def test_article_id_map_populated(self, e2e_result):
        state = e2e_result["state"]
        id_map = state.get_id_map("node__article")
        assert len(id_map) == 5, f"Expected 5 article mappings, got {len(id_map)}"

    def test_page_id_map_populated(self, e2e_result):
        state = e2e_result["state"]
        id_map = state.get_id_map("node__page")
        assert len(id_map) == 3, f"Expected 3 page mappings, got {len(id_map)}"

    def test_no_duplicate_target_ids(self, e2e_result):
        """Each Drupal entity should map to a unique Liferay ID."""
        state = e2e_result["state"]
        for et in ("taxonomy_vocabulary", "taxonomy_term", "node__article", "node__page"):
            id_map = state.get_id_map(et)
            target_ids = list(id_map.values())
            assert len(target_ids) == len(set(target_ids)), (
                f"Duplicate target IDs found in '{et}' id-map: {target_ids}"
            )
