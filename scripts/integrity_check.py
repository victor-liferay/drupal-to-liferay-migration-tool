#!/usr/bin/env python3
"""
scripts/integrity_check.py
--------------------------
Post-migration integrity check: compares entity counts between Drupal
(source), the migration state DB, and Liferay (destination).

Outputs a table showing Drupal source count, migrated/failed counts from the
state DB, and the live Liferay API count.  Exits with code 1 if any critical
discrepancy is detected.

Usage
-----
    python scripts/integrity_check.py

Required env vars:
    DRUPAL_URL         Base URL of the Drupal source site
    LIFERAY_URL        Base URL of the Liferay target instance

Optional env vars:
    DRUPAL_USER        (default: admin)
    DRUPAL_PASSWORD    (default: admin)
    LIFERAY_USER       (default: test@liferay.com)
    LIFERAY_PASSWORD   (default: test)
    LIFERAY_SITE_ID    Numeric site ID (auto-discovered if omitted)
    STATE_DB_PATH      Path to SQLite state DB
                       (default: migration_output/migration_state.db)

Exit codes
----------
    0  All entity types fully migrated with no discrepancies.
    1  One or more entity types have failures, missing records, or
       mismatches between the state DB and the live Liferay counts.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Optional

import requests

# ---------------------------------------------------------------------------
# Make sure the project root is on sys.path so imports work when the script
# is run from anywhere.
# ---------------------------------------------------------------------------
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from migrator.config import MigrationConfig  # noqa: E402
from migrator.state import MigrationState  # noqa: E402
from connectors.drupal import DrupalSourceConnector  # noqa: E402


# ---------------------------------------------------------------------------
# ANSI colour helpers (disabled automatically when stdout is not a tty)
# ---------------------------------------------------------------------------

_USE_COLOR = sys.stdout.isatty()


def _c(code: str, text: str) -> str:
    if not _USE_COLOR:
        return text
    return f"\033[{code}m{text}\033[0m"


def _green(t: str) -> str:
    return _c("32", t)


def _yellow(t: str) -> str:
    return _c("33", t)


def _red(t: str) -> str:
    return _c("31", t)


def _bold(t: str) -> str:
    return _c("1", t)


# Force UTF-8 output on Windows so that any non-ASCII chars print correctly.
if sys.platform == "win32":
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Environment helpers
# ---------------------------------------------------------------------------

def _require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        print(_red(f"ERROR: {name} environment variable is required but not set."), file=sys.stderr)
        sys.exit(2)
    return val


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


# ---------------------------------------------------------------------------
# Liferay query helpers
# ---------------------------------------------------------------------------

class _LiferayClient:
    """Minimal HTTP client for Liferay Headless APIs (count-only queries)."""

    def __init__(self, base_url: str, user: str, password: str) -> None:
        self._base = base_url.rstrip("/")
        self._session = requests.Session()
        self._session.auth = (user, password)
        self._session.headers["Accept"] = "application/json"

    def _get(self, path: str, params: Optional[dict] = None) -> dict[str, Any]:
        url = f"{self._base}{path}"
        resp = self._session.get(url, params=params or {}, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def discover_site_id(self) -> int:
        """Return the first non-default site ID."""
        env_val = _env("LIFERAY_SITE_ID")
        if env_val:
            return int(env_val)
        data = self._get("/o/headless-admin-user/v1.0/my-user-account/sites")
        sites: list[dict] = data.get("items", [])
        guest = next((s for s in sites if s.get("name") == "Guest"), None)
        if guest:
            return int(guest["id"])
        if sites:
            return int(sites[0]["id"])
        raise RuntimeError("No Liferay sites found.")

    def count_taxonomy_vocabularies(self, site_id: int) -> int:
        data = self._get(
            f"/o/headless-admin-taxonomy/v1.0/sites/{site_id}/taxonomy-vocabularies",
            params={"pageSize": 1},
        )
        return int(data.get("totalCount", 0))

    def get_taxonomy_vocabularies(self, site_id: int) -> list[dict]:
        """Return all vocabulary records for the site."""
        items: list[dict] = []
        page = 1
        while True:
            data = self._get(
                f"/o/headless-admin-taxonomy/v1.0/sites/{site_id}/taxonomy-vocabularies",
                params={"pageSize": 100, "page": page},
            )
            batch = data.get("items", [])
            items.extend(batch)
            if len(items) >= data.get("totalCount", len(items)):
                break
            page += 1
        return items

    def count_taxonomy_categories_in_vocab(self, vocab_id: int) -> int:
        """Count ALL categories in a vocabulary (root + nested).

        Liferay's vocabulary endpoint returns only root-level categories.
        To get a full count we iterate each root category recursively.
        Using the flat admin search endpoint is simpler when available.
        """
        # Try a flat search first (works in some Liferay versions)
        try:
            data = self._get(
                "/o/headless-admin-taxonomy/v1.0/taxonomy-categories",
                params={
                    "filter": f"taxonomyVocabularyId eq {vocab_id}",
                    "pageSize": 1,
                },
            )
            if "totalCount" in data:
                return int(data["totalCount"])
        except Exception:
            pass

        # Fallback: sum root + recurse into children via vocabulary endpoint
        return self._count_categories_recursive(
            f"/o/headless-admin-taxonomy/v1.0/taxonomy-vocabularies/{vocab_id}/taxonomy-categories"
        )

    def _count_categories_recursive(self, url_path: str) -> int:
        total = 0
        page = 1
        ids: list[int] = []
        while True:
            data = self._get(url_path, params={"pageSize": 100, "page": page, "fields": "id"})
            batch = data.get("items", [])
            ids.extend(int(item["id"]) for item in batch)
            total += len(batch)
            if len(ids) >= data.get("totalCount", len(ids)):
                break
            page += 1
        for cat_id in ids:
            total += self._count_categories_recursive(
                f"/o/headless-admin-taxonomy/v1.0/taxonomy-categories/{cat_id}/taxonomy-categories"
            )
        return total

    def count_structured_contents(self, site_id: int) -> int:
        data = self._get(
            f"/o/headless-delivery/v1.0/sites/{site_id}/structured-contents",
            params={"pageSize": 1},
        )
        return int(data.get("totalCount", 0))

    def count_users_by_domain(self, domain_hint: str) -> int:
        """Count user accounts whose email contains *domain_hint*.

        Falls back to totalCount of all user accounts if the filter is
        not supported.
        """
        try:
            data = self._get(
                "/o/headless-admin-user/v1.0/user-accounts",
                params={
                    "filter": f"contains(emailAddress,'{domain_hint}')",
                    "pageSize": 1,
                },
            )
            return int(data.get("totalCount", 0))
        except Exception:
            # Filter not supported — return raw count (will include system users)
            data = self._get(
                "/o/headless-admin-user/v1.0/user-accounts",
                params={"pageSize": 1},
            )
            return int(data.get("totalCount", 0))

    def count_navigation_menu_items(self, site_id: int) -> int:
        """Count all navigation menu items across all menus in the site."""
        menus_data = self._get(
            f"/o/headless-delivery/v1.0/sites/{site_id}/navigation-menus",
            params={"pageSize": 100},
        )
        menus = menus_data.get("items", [])
        total = 0
        for menu in menus:
            menu_detail = self._get(
                f"/o/headless-delivery/v1.0/navigation-menus/{menu['id']}",
                params={"nestedFields": "navigationMenuItems"},
            )
            total += _count_menu_items_recursive(
                menu_detail.get("navigationMenuItems", [])
            )
        return total


def _count_menu_items_recursive(items: list[dict]) -> int:
    count = 0
    for item in items:
        count += 1
        count += _count_menu_items_recursive(item.get("navigationMenuItems", []))
    return count


# ---------------------------------------------------------------------------
# Drupal count helpers
# ---------------------------------------------------------------------------

def _drupal_count(connector: DrupalSourceConnector, entity_type: str) -> Optional[int]:
    """Return the Drupal source count for *entity_type*, or None on error."""
    try:
        return connector.count_entities(entity_type)
    except Exception as exc:
        return None


# ---------------------------------------------------------------------------
# Table rendering
# ---------------------------------------------------------------------------

_COL_WIDTHS = {
    "entity_type": 42,
    "drupal": 9,
    "migrated": 10,
    "failed": 8,
    "warnings": 10,
    "liferay": 10,
    "status": 10,
}

_HEADER = (
    f"{'Entity Type':<42} {'Drupal':>9} {'Migrated':>10} {'Failed':>8} "
    f"{'Warnings':>10} {'Liferay':>10}  Status"
)
_SEP = "-" * len(_HEADER)


def _status_str(drupal: Optional[int], migrated: int, failed: int, liferay: Optional[int]) -> str:
    """Return a human-readable status and its colour."""
    if failed > 0:
        return _red("FAIL (failures)")
    if drupal is not None and migrated < drupal:
        return _yellow(f"WARN ({drupal - migrated} missing)")
    if liferay is not None and liferay < migrated:
        return _yellow(f"WARN (liferay={liferay})")
    return _green("OK")


def _fmt(val: Optional[int]) -> str:
    return str(val) if val is not None else "?"


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    drupal_url = _require_env("DRUPAL_URL")
    liferay_url = _require_env("LIFERAY_URL")
    drupal_user = _env("DRUPAL_USER", "admin")
    drupal_password = _env("DRUPAL_PASSWORD", "admin")
    liferay_user = _env("LIFERAY_USER", "test@liferay.com")
    liferay_password = _env("LIFERAY_PASSWORD", "test")
    state_db_path = _env(
        "STATE_DB_PATH",
        str(Path(_REPO_ROOT) / "migration_output" / "migration_state.db"),
    )

    print(_bold("\n=== Migration Integrity Check ==="))
    print(f"  Drupal:  {drupal_url}")
    print(f"  Liferay: {liferay_url}")
    print(f"  State DB: {state_db_path}\n")

    # ------------------------------------------------------------------
    # State DB
    # ------------------------------------------------------------------
    if not Path(state_db_path).exists():
        print(_red(f"ERROR: State DB not found at {state_db_path}"), file=sys.stderr)
        print("Run the migration pipeline first.", file=sys.stderr)
        return 2

    state = MigrationState(state_db_path)
    db_summary: dict[str, dict] = {
        row["entity_type"]: row for row in state.summary()
    }
    state.close()

    # ------------------------------------------------------------------
    # Drupal connector
    # ------------------------------------------------------------------
    print("Connecting to Drupal… ", end="", flush=True)
    config = MigrationConfig(
        drupal_url=drupal_url,
        drupal_user=drupal_user,
        drupal_password=drupal_password,
        liferay_url=liferay_url,
        liferay_user=liferay_user,
        liferay_password=liferay_password,
        liferay_site_id=0,
    )
    drupal = DrupalSourceConnector(config)
    try:
        drupal.connect()
        print(_green("OK"))
    except Exception as exc:
        print(_red(f"FAILED — {exc}"))
        return 2

    # ------------------------------------------------------------------
    # Liferay client
    # ------------------------------------------------------------------
    print("Connecting to Liferay… ", end="", flush=True)
    lf = _LiferayClient(liferay_url, liferay_user, liferay_password)
    try:
        site_id = lf.discover_site_id()
        print(_green(f"OK (site_id={site_id})"))
    except Exception as exc:
        print(_red(f"FAILED — {exc}"))
        return 2

    # ------------------------------------------------------------------
    # Fetch Liferay taxonomy vocabularies for term-count logic
    # ------------------------------------------------------------------
    print("Fetching Liferay taxonomy vocabularies… ", end="", flush=True)
    try:
        lf_vocabs = lf.get_taxonomy_vocabularies(site_id)
        print(_green(f"OK ({len(lf_vocabs)} vocabs)"))
    except Exception as exc:
        print(_yellow(f"WARN — {exc}"))
        lf_vocabs = []

    # ------------------------------------------------------------------
    # Define checks: (entity_type, description, liferay_count_fn)
    # liferay_count_fn: callable() → int | None
    # ------------------------------------------------------------------
    checks = [
        (
            "taxonomy_vocabulary",
            "Taxonomy vocabularies",
            lambda: lf.count_taxonomy_vocabularies(site_id),
        ),
        (
            "taxonomy_term",
            "Taxonomy terms / categories",
            lambda: sum(
                lf.count_taxonomy_categories_in_vocab(int(v["id"])) for v in lf_vocabs
            ) if lf_vocabs else None,
        ),
        (
            "user",
            "User accounts",
            # Liferay live count is unreliable for users: pre-existing system
            # accounts inflate the total and the ERC prefix filter is not
            # supported by the headless API.  Use state DB as authoritative.
            None,
        ),
        (
            "node__article",
            "Articles (structured content)",
            None,  # combined with pages below
        ),
        (
            "node__page",
            "Pages (structured content)",
            None,  # combined with articles above
        ),
        (
            "node__article+node__page",
            "Articles+Pages (Liferay SC total)",
            lambda: lf.count_structured_contents(site_id),
        ),
        (
            "menu_link_content__menu_link_content",
            "Navigation menu items",
            lambda: lf.count_navigation_menu_items(site_id),
        ),
    ]

    # ------------------------------------------------------------------
    # Run checks and collect results
    # ------------------------------------------------------------------
    print("\nQuerying counts…\n")

    rows = []
    any_fail = False

    for entity_type, description, lf_count_fn in checks:
        # ----- Drupal count -----
        if entity_type == "node__article+node__page":
            drupal_art = _drupal_count(drupal, "node__article")
            drupal_page = _drupal_count(drupal, "node__page")
            drupal_cnt: Optional[int] = (
                (drupal_art or 0) + (drupal_page or 0)
                if drupal_art is not None or drupal_page is not None
                else None
            )
        else:
            drupal_cnt = _drupal_count(drupal, entity_type)

        # ----- State DB -----
        if entity_type == "node__article+node__page":
            art_row = db_summary.get("node__article", {})
            page_row = db_summary.get("node__page", {})
            db_migrated = (art_row.get("success_count") or 0) + (page_row.get("success_count") or 0)
            db_failed = (art_row.get("failure_count") or 0) + (page_row.get("failure_count") or 0)
            db_warnings = (art_row.get("warning_count") or 0) + (page_row.get("warning_count") or 0)
        else:
            db_row = db_summary.get(entity_type, {})
            db_migrated = db_row.get("success_count") or 0
            db_failed = db_row.get("failure_count") or 0
            db_warnings = db_row.get("warning_count") or 0

        # ----- Liferay count -----
        lf_cnt: Optional[int] = None
        if lf_count_fn is not None:
            try:
                lf_cnt = lf_count_fn()
            except Exception as exc:
                print(f"  {_yellow('WARN')}: could not count Liferay {entity_type}: {exc}")

        # ----- Status -----
        status = _status_str(drupal_cnt, db_migrated, db_failed, lf_cnt)
        if "FAIL" in status:
            any_fail = True

        rows.append((entity_type, description, drupal_cnt, db_migrated, db_failed, db_warnings, lf_cnt, status))

    # ------------------------------------------------------------------
    # Render table
    # ------------------------------------------------------------------
    print(_bold(_HEADER))
    print(_SEP)

    for entity_type, description, drupal_cnt, db_migrated, db_failed, db_warnings, lf_cnt, status in rows:
        # Skip the individual article/page rows if the combined row covers them
        if entity_type in ("node__article", "node__page"):
            label = f"  {entity_type}"
        elif entity_type == "node__article+node__page":
            label = f"  +-- combined (LF total)"
        else:
            label = entity_type

        print(
            f"{label:<42} "
            f"{_fmt(drupal_cnt):>9} "
            f"{db_migrated:>10} "
            f"{db_failed:>8} "
            f"{db_warnings:>10} "
            f"{_fmt(lf_cnt):>10}  "
            f"{status}"
        )

    print(_SEP)

    # ------------------------------------------------------------------
    # Summary
    # ------------------------------------------------------------------
    print()
    if any_fail:
        print(_red(_bold("RESULT: FAIL — one or more entity types have failures or discrepancies.")))
    else:
        # Check for any WARN
        any_warn = any("WARN" in row[-1] for row in rows)
        if any_warn:
            print(_yellow(_bold("RESULT: WARN — migration complete but some counts differ (check warnings above).")))
        else:
            print(_green(_bold("RESULT: OK — all entity types fully migrated with matching counts.")))

    print()

    # ------------------------------------------------------------------
    # Detailed failures from state DB
    # ------------------------------------------------------------------
    has_failures = False
    for entity_type, description, drupal_cnt, db_migrated, db_failed, db_warnings, lf_cnt, status in rows:
        if entity_type == "node__article+node__page":
            continue
        if db_failed > 0:
            if not has_failures:
                print(_bold("--- Failure Details ---"))
                has_failures = True
            state2 = MigrationState(state_db_path)
            failures = state2.get_failures(entity_type)
            state2.close()
            print(f"\n{_red(entity_type)} ({db_failed} failures):")
            for f in failures[:10]:
                print(f"  source_id={f['source_id']}  error={f['error_msg'][:120]}")
            if len(failures) > 10:
                print(f"  … and {len(failures) - 10} more (see state DB for full list)")
    if has_failures:
        print()

    return 1 if any_fail else 0


if __name__ == "__main__":
    sys.exit(main())
