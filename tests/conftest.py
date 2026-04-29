"""
tests/conftest.py
-----------------
Shared fixtures for the migration-tools test suite.

Live fixtures
~~~~~~~~~~~~~
The ``live_drupal`` fixture yields a connected DrupalSourceConnector pointing
at a real Drupal instance.  Tests that need it are marked ``@pytest.mark.live``
and are **skipped** unless the required environment variables are set:

  DRUPAL_URL       – base URL, e.g. http://localhost:8888
  DRUPAL_USER      – admin username   (default: admin)
  DRUPAL_PASSWORD  – admin password   (default: admin)

Run with:
  pytest -m live tests/test_drupal_live.py

E2E fixtures
~~~~~~~~~~~~
The ``e2e_result`` fixture runs the full migration pipeline and caches the
jobs list for the session.  Tests that need it are marked ``@pytest.mark.e2e``
and are **skipped** unless both DRUPAL_URL and LIFERAY_URL are set:

  DRUPAL_URL        – base URL of the Drupal sandbox
  DRUPAL_USER       – admin username   (default: admin)
  DRUPAL_PASSWORD   – admin password   (default: admin)
  LIFERAY_URL       – base URL of the Liferay instance (e.g. http://localhost:8080)
  LIFERAY_USER      – email            (default: test@liferay.com)
  LIFERAY_PASSWORD  – password         (default: test)
  LIFERAY_SITE_ID   – numeric site ID  (auto-discovered when omitted)

Run with:
  DRUPAL_URL=http://localhost:8888 LIFERAY_URL=http://localhost:8080 \\
      pytest -m e2e -v tests/test_e2e.py
"""

from __future__ import annotations

import os
import tempfile
from typing import Any

import pytest
import requests as _requests

from connectors.drupal import DrupalSourceConnector
from connectors.liferay import LiferayTargetConnector
from mappers.default import DefaultFieldMapper
from migrator.config import MigrationConfig
from migrator.pipeline import MigrationPipeline
from migrator.state import MigrationState


def pytest_configure(config):
    config.addinivalue_line("markers", "live: requires a running Drupal sandbox")
    config.addinivalue_line(
        "markers",
        "e2e: requires a running Drupal sandbox AND a local Liferay instance",
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _live_config() -> MigrationConfig:
    url = os.environ.get("DRUPAL_URL", "").rstrip("/")
    user = os.environ.get("DRUPAL_USER", "admin")
    password = os.environ.get("DRUPAL_PASSWORD", "admin")
    if not url:
        pytest.skip("DRUPAL_URL not set — skipping live test")
    return MigrationConfig(
        drupal_url=url,
        drupal_user=user,
        drupal_password=password,
        liferay_url="http://localhost:8080",
        liferay_user="test@liferay.com",
        liferay_password="test",
        liferay_site_id=0,
    )


def _e2e_vars() -> tuple[str, str, str, str, str, str]:
    """Return (drupal_url, drupal_user, drupal_pass, lf_url, lf_user, lf_pass)
    or skip the test if required env vars are missing."""
    drupal_url = os.environ.get("DRUPAL_URL", "").rstrip("/")
    liferay_url = os.environ.get("LIFERAY_URL", "").rstrip("/")
    if not drupal_url:
        pytest.skip("DRUPAL_URL not set — skipping e2e test")
    if not liferay_url:
        pytest.skip("LIFERAY_URL not set — skipping e2e test")
    return (
        drupal_url,
        os.environ.get("DRUPAL_USER", "admin"),
        os.environ.get("DRUPAL_PASSWORD", "admin"),
        liferay_url,
        os.environ.get("LIFERAY_USER", "test@liferay.com"),
        os.environ.get("LIFERAY_PASSWORD", "test"),
    )


def _discover_site_id(liferay_url: str, user: str, password: str) -> int:
    """Return the ID of the first non-admin site (guest site) in Liferay."""
    env_val = os.environ.get("LIFERAY_SITE_ID", "")
    if env_val:
        return int(env_val)
    resp = _requests.get(
        f"{liferay_url}/o/headless-admin-user/v1.0/my-user-account/sites",
        auth=(user, password),
        timeout=30,
    )
    resp.raise_for_status()
    sites: list[dict[str, Any]] = resp.json().get("items", [])
    # Prefer the guest site (typically named "Guest" or the first non-admin site).
    guest = next((s for s in sites if s.get("name") == "Guest"), None)
    if guest:
        return int(guest["id"])
    if sites:
        return int(sites[0]["id"])
    raise RuntimeError("No Liferay sites found — ensure a site exists before running e2e tests")


# ---------------------------------------------------------------------------
# Live Drupal fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def live_drupal() -> DrupalSourceConnector:
    """
    A fully connected DrupalSourceConnector against a real sandbox.
    Session-scoped so the single connect() round-trip is shared across all
    live tests in the session.
    """
    config = _live_config()
    connector = DrupalSourceConnector(config)
    connector.connect()
    return connector


# ---------------------------------------------------------------------------
# E2E fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def e2e_config() -> MigrationConfig:
    """Build a MigrationConfig for the e2e suite from environment variables."""
    drupal_url, drupal_user, drupal_pass, lf_url, lf_user, lf_pass = _e2e_vars()
    site_id = _discover_site_id(lf_url, lf_user, lf_pass)
    return MigrationConfig(
        drupal_url=drupal_url,
        drupal_user=drupal_user,
        drupal_password=drupal_pass,
        liferay_url=lf_url,
        liferay_user=lf_user,
        liferay_password=lf_pass,
        liferay_site_id=site_id,
        no_progress=True,
    )


@pytest.fixture(scope="session")
def e2e_result(e2e_config: MigrationConfig, tmp_path_factory) -> dict[str, Any]:
    """Run the full migration pipeline once for the session.

    Returns a dict with:
      ``jobs``   – list of MigrationJob objects
      ``config`` – the MigrationConfig used
      ``state``  – the MigrationState (for id-map queries)
    """
    tmp_dir = tmp_path_factory.mktemp("e2e_state")
    state_path = str(tmp_dir / "migration_state.db")

    entity_types = [
        "ddm_structure",          # must run before nodes
        "taxonomy_vocabulary",
        "taxonomy_term",
        "user",
        "node__article",
        "node__page",
        "menu_link_content__menu_link_content",
    ]

    with MigrationState(state_path) as state:
        source = DrupalSourceConnector(e2e_config)
        target = LiferayTargetConnector(e2e_config)
        mapper = DefaultFieldMapper(e2e_config, state)
        pipeline = MigrationPipeline(e2e_config, source, mapper, target, state)
        jobs = pipeline.run(entity_types=entity_types)

    # Re-open state read-only for test assertions.
    state_ro = MigrationState(state_path)
    return {"jobs": jobs, "config": e2e_config, "state": state_ro}


@pytest.fixture(scope="session")
def liferay_session(e2e_config: MigrationConfig):
    """A plain requests.Session authenticated against Liferay, for verification queries."""
    sess = _requests.Session()
    sess.auth = (e2e_config.liferay_user, e2e_config.liferay_password)
    sess.headers["Accept"] = "application/json"
    return sess
