"""
tests/test_cli_si_deploy.py
---------------------------
Integration tests for the Site Initializer auto-deploy step wired into
``migrator.cli._auto_deploy_si``.

These tests exercise the *control flow* — when does the helper deploy,
when does it skip, when does it raise — without spinning up a real
Drupal source or a real Liferay.  The deployer itself and the SI
generator are stubbed via :mod:`unittest.mock.patch`.

What we cover
~~~~~~~~~~~~~
* ``skip_si_deploy=True`` short-circuits even when bundles_path is set.
* ``dry_run=True`` short-circuits without calling the deployer.
* ``liferay_bundles_path is None`` short-circuits with a warning.
* When the digest of the freshly generated ZIP matches a prior deploy
  recorded in :class:`MigrationState`, the deployer is NOT called.
* When the digest is new, the deployer IS called and the digest is
  recorded so the next ``migrator run`` sees it as up-to-date.
"""

from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from migrator.cli import _auto_deploy_si
from migrator.config import MigrationConfig
from migrator.deployer import DeployResult
from migrator.state import MigrationState


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_config(
    tmp_path: Path,
    *,
    bundles_path: Path | None = None,
    skip: bool = False,
    dry_run: bool = False,
) -> MigrationConfig:
    return MigrationConfig(
        drupal_url="http://drupal.test",
        drupal_user="u",
        drupal_password="p",
        liferay_url="http://liferay.test",
        liferay_user="test@liferay.com",
        liferay_password="test",
        liferay_site_id=42,
        output_dir=str(tmp_path / "out"),
        liferay_bundles_path=str(bundles_path) if bundles_path else None,
        skip_si_deploy=skip,
        dry_run=dry_run,
    )


def _make_zip(path: Path, content_marker: str = "v1") -> Path:
    """Build a tiny ZIP with a single file whose contents drive the digest."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("payload.txt", content_marker)
    return path


@pytest.fixture
def state(tmp_path: Path) -> MigrationState:
    s = MigrationState(tmp_path / "state.db")
    yield s
    s.close()


def _patched_generator(zip_path: Path, ce_path: Path):
    """Return a MagicMock that mimics SiteInitializerGenerator.

    ``generate()`` returns a summary dict with ``ce_path`` set to *ce_path*;
    ``package_zip()`` returns the prepared *zip_path* unchanged.  The CE
    folder name is what becomes the ERC.
    """
    gen = MagicMock()
    gen.generate.return_value = {"ce_path": str(ce_path)}
    gen.package_zip.return_value = zip_path
    return gen


# ---------------------------------------------------------------------------
# Short-circuit cases
# ---------------------------------------------------------------------------

class TestAutoDeploySkips:
    def test_skip_flag_skips_even_with_bundles_path(
        self, tmp_path: Path, state: MigrationState
    ):
        bundles = tmp_path / "bundles"
        bundles.mkdir()
        cfg = _make_config(tmp_path, bundles_path=bundles, skip=True)

        with patch("migrator.generators.SiteInitializerGenerator") as gen_cls, \
             patch("migrator.deployer.deploy_site_initializer") as dep:
            result = _auto_deploy_si(cfg, state)

        assert result is None
        gen_cls.assert_not_called()
        dep.assert_not_called()

    def test_dry_run_skips(self, tmp_path: Path, state: MigrationState):
        bundles = tmp_path / "bundles"
        bundles.mkdir()
        cfg = _make_config(tmp_path, bundles_path=bundles, dry_run=True)

        with patch("migrator.generators.SiteInitializerGenerator") as gen_cls, \
             patch("migrator.deployer.deploy_site_initializer") as dep:
            result = _auto_deploy_si(cfg, state)

        assert result is None
        gen_cls.assert_not_called()
        dep.assert_not_called()

    def test_no_bundles_path_skips_with_warning(
        self, tmp_path: Path, state: MigrationState, caplog
    ):
        cfg = _make_config(tmp_path, bundles_path=None)

        with patch("migrator.generators.SiteInitializerGenerator") as gen_cls, \
             patch("migrator.deployer.deploy_site_initializer") as dep:
            result = _auto_deploy_si(cfg, state)

        assert result is None
        gen_cls.assert_not_called()
        dep.assert_not_called()
        assert any(
            "liferay_bundles_path not configured" in rec.message
            for rec in caplog.records
        )


# ---------------------------------------------------------------------------
# Deploy path — digest idempotency
# ---------------------------------------------------------------------------

class TestAutoDeployIdempotency:
    def test_unknown_digest_triggers_deploy_and_records(
        self, tmp_path: Path, state: MigrationState
    ):
        bundles = tmp_path / "bundles"
        bundles.mkdir()
        cfg = _make_config(tmp_path, bundles_path=bundles)

        ce_path = tmp_path / "out" / "site-initializer" / "drupal-schema-acme"
        ce_path.mkdir(parents=True)
        zip_path = _make_zip(ce_path.parent / "drupal-schema-acme.zip", "v1")

        gen = _patched_generator(zip_path, ce_path)
        deploy_mock = MagicMock(
            return_value=DeployResult(
                erc="drupal-schema-acme",
                digest="DIGEST_NOT_USED_HERE",
                target_zip=bundles / "osgi" / "client-extensions" / zip_path.name,
                started_line="STARTED drupal-schema-acme_1.0.0",
                elapsed_s=1.2,
            )
        )

        with patch(
            "migrator.generators.SiteInitializerGenerator", return_value=gen
        ), patch(
            "migrator.deployer.deploy_site_initializer", deploy_mock
        ), patch(
            "connectors.drupal.DrupalSourceConnector"
        ), patch(
            "mappers.default.DefaultFieldMapper"
        ):
            result = _auto_deploy_si(cfg, state)

        assert result is not None
        assert result["deployed"] is True
        assert result["erc"] == "drupal-schema-acme"
        deploy_mock.assert_called_once()
        # Digest persisted in state DB
        assert state.was_si_deployed(result["digest"])
        last = state.last_si_deploy()
        assert last is not None
        assert last["erc"] == "drupal-schema-acme"

    def test_known_digest_skips_deploy(
        self, tmp_path: Path, state: MigrationState
    ):
        bundles = tmp_path / "bundles"
        bundles.mkdir()
        cfg = _make_config(tmp_path, bundles_path=bundles)

        ce_path = tmp_path / "out" / "site-initializer" / "drupal-schema-acme"
        ce_path.mkdir(parents=True)
        zip_path = _make_zip(ce_path.parent / "drupal-schema-acme.zip", "v1")

        # Pre-record the digest so the second invocation finds it.
        from migrator.deployer import compute_si_digest
        digest = compute_si_digest(zip_path)
        state.record_si_deploy(digest, "drupal-schema-acme", str(zip_path))

        gen = _patched_generator(zip_path, ce_path)
        deploy_mock = MagicMock()

        with patch(
            "migrator.generators.SiteInitializerGenerator", return_value=gen
        ), patch(
            "migrator.deployer.deploy_site_initializer", deploy_mock
        ), patch(
            "connectors.drupal.DrupalSourceConnector"
        ), patch(
            "mappers.default.DefaultFieldMapper"
        ):
            result = _auto_deploy_si(cfg, state)

        assert result is not None
        assert result["deployed"] is False
        deploy_mock.assert_not_called()

    def test_changed_zip_triggers_redeploy(
        self, tmp_path: Path, state: MigrationState
    ):
        """If the SI contents change (different ZIP bytes) the digest changes
        and the deployer is called again."""
        bundles = tmp_path / "bundles"
        bundles.mkdir()
        cfg = _make_config(tmp_path, bundles_path=bundles)

        ce_path = tmp_path / "out" / "site-initializer" / "drupal-schema-acme"
        ce_path.mkdir(parents=True)

        zip_path = ce_path.parent / "drupal-schema-acme.zip"
        _make_zip(zip_path, "v1")

        # First run — digest "v1" recorded.
        from migrator.deployer import compute_si_digest
        v1_digest = compute_si_digest(zip_path)
        state.record_si_deploy(v1_digest, "drupal-schema-acme", str(zip_path))

        # Second run: schema changed, ZIP rebuilt with different content.
        _make_zip(zip_path, "v2-with-extra-fields")
        v2_digest = compute_si_digest(zip_path)
        assert v1_digest != v2_digest

        gen = _patched_generator(zip_path, ce_path)
        deploy_mock = MagicMock(
            return_value=DeployResult(
                erc="drupal-schema-acme",
                digest=v2_digest,
                target_zip=bundles / "osgi" / "client-extensions" / zip_path.name,
                started_line="STARTED drupal-schema-acme_1.0.0",
                elapsed_s=0.9,
            )
        )

        with patch(
            "migrator.generators.SiteInitializerGenerator", return_value=gen
        ), patch(
            "migrator.deployer.deploy_site_initializer", deploy_mock
        ), patch(
            "connectors.drupal.DrupalSourceConnector"
        ), patch(
            "mappers.default.DefaultFieldMapper"
        ):
            result = _auto_deploy_si(cfg, state)

        assert result is not None
        assert result["deployed"] is True
        assert result["digest"] == v2_digest
        deploy_mock.assert_called_once()


# ---------------------------------------------------------------------------
# Config loader — new YAML keys
# ---------------------------------------------------------------------------

class TestConfigLoadsBundlesKeys:
    def test_loader_picks_up_bundles_path(self, tmp_path: Path):
        from migrator.config import load_config

        cfg_yaml = tmp_path / "c.yaml"
        cfg_yaml.write_text(
            "drupal_url: http://drupal\n"
            "drupal_user: u\n"
            "drupal_password: p\n"
            "liferay_url: http://liferay\n"
            "liferay_user: test@liferay.com\n"
            "liferay_password: test\n"
            "liferay_site_id: 1\n"
            "liferay_bundles_path: /opt/liferay/bundles\n"
            "liferay_si_deploy_timeout: 60\n"
            "skip_si_deploy: true\n",
            encoding="utf-8",
        )
        cfg = load_config(cfg_yaml)
        assert cfg.liferay_bundles_path == "/opt/liferay/bundles"
        assert cfg.liferay_si_deploy_timeout == 60
        assert cfg.skip_si_deploy is True

    def test_loader_defaults_when_missing(self, tmp_path: Path):
        from migrator.config import load_config

        cfg_yaml = tmp_path / "c.yaml"
        cfg_yaml.write_text(
            "drupal_url: http://drupal\n"
            "drupal_user: u\n"
            "drupal_password: p\n"
            "liferay_url: http://liferay\n"
            "liferay_user: test@liferay.com\n"
            "liferay_password: test\n"
            "liferay_site_id: 1\n",
            encoding="utf-8",
        )
        cfg = load_config(cfg_yaml)
        assert cfg.liferay_bundles_path is None
        assert cfg.liferay_si_deploy_timeout == 180
        assert cfg.skip_si_deploy is False
