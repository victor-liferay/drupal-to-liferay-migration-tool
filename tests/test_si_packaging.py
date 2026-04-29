"""
Tests for SiteInitializerGenerator.package_zip — the ``--zip`` packaging step.

Asserts ZIP layout invariants:
  * client-extension.yaml at the ZIP root (no wrapping directory).
  * site-initializer/ subtree preserved relative to the root.
  * __pycache__, .pyc and .DS_Store entries are excluded.
  * Compression is DEFLATED, not stored.

The generator under test is exercised in isolation (no Drupal connector),
so we build a pre-baked CE folder on disk and call package_zip directly.
"""
from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from migrator.generators.site_initializer import (
    SiteInitializerGenerator,
    SiteInitializerGeneratorConfig,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _build_ce(parent: Path, slug: str = "acme") -> Path:
    """Create a minimal but realistic CE folder tree on disk and return it.

    Mirrors the layout SiteInitializerGenerator.generate() produces.
    """
    ce_path = parent / f"drupal-schema-{slug}"
    si_path = ce_path / "site-initializer"
    (si_path / "object-definitions").mkdir(parents=True)
    (si_path / "list-type-definitions").mkdir()
    (si_path / "ddm-structures").mkdir()

    (ce_path / "client-extension.yaml").write_text(
        "drupal-schema:\n  type: siteInitializer\n",
        encoding="utf-8",
    )
    (si_path / "site-configuration.json").write_text("{}", encoding="utf-8")
    (si_path / "object-definitions" / "drupal-object-event.json").write_text(
        '{"externalReferenceCode": "drupal-object-event"}',
        encoding="utf-8",
    )
    (si_path / "list-type-definitions" / "drupal-picklist-event-region.json").write_text(
        '{"externalReferenceCode": "drupal-picklist-event-region"}',
        encoding="utf-8",
    )
    # Post-G1: DDM Structures live in ddm-structures/{machine_name}.xml as
    # legacy DDM XML (no externalReferenceCode field).
    (si_path / "ddm-structures" / "article.xml").write_text(
        '<?xml version="1.0"?>\n'
        '<root>\n'
        '\t<structure>\n'
        '\t\t<name language-id="en_US">Article</name>\n'
        '\t\t<description language-id="en_US"></description>\n'
        '\t\t<definition><![CDATA[{"availableLanguageIds":["en_US"],'
        '"defaultLanguageId":"en_US","fields":[]}]]></definition>\n'
        '\t</structure>\n'
        '</root>\n',
        encoding="utf-8",
    )
    return ce_path


def _make_generator() -> SiteInitializerGenerator:
    """Build a generator we can call package_zip on without a real config.

    package_zip does not touch self.config / self.source / self.mapper, so
    None placeholders are safe.
    """
    return SiteInitializerGenerator(
        config=None,  # type: ignore[arg-type]
        source=None,
        mapper=None,
        options=SiteInitializerGeneratorConfig(),
    )


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


class TestPackageZipLayout:
    def test_zip_is_created_next_to_ce_folder(self, tmp_path: Path):
        ce_path = _build_ce(tmp_path)
        gen = _make_generator()

        zip_path = gen.package_zip(ce_path)

        assert zip_path.parent == ce_path.parent.resolve()
        assert zip_path.name == "drupal-schema-acme.zip"
        assert zip_path.is_file()

    def test_client_extension_yaml_is_at_zip_root(self, tmp_path: Path):
        ce_path = _build_ce(tmp_path)
        gen = _make_generator()

        zip_path = gen.package_zip(ce_path)

        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
        # Must be present, must NOT be nested under drupal-schema-acme/.
        assert "client-extension.yaml" in names
        assert all(not n.startswith("drupal-schema-acme/") for n in names)

    def test_site_initializer_subtree_is_preserved(self, tmp_path: Path):
        ce_path = _build_ce(tmp_path)
        gen = _make_generator()

        zip_path = gen.package_zip(ce_path)

        with zipfile.ZipFile(zip_path) as zf:
            names = set(zf.namelist())
        assert "site-initializer/site-configuration.json" in names
        assert (
            "site-initializer/object-definitions/drupal-object-event.json"
            in names
        )
        assert (
            "site-initializer/list-type-definitions/"
            "drupal-picklist-event-region.json"
            in names
        )
        assert (
            "site-initializer/ddm-structures/article.xml"
            in names
        )

    def test_uses_deflate_compression(self, tmp_path: Path):
        ce_path = _build_ce(tmp_path)
        gen = _make_generator()

        zip_path = gen.package_zip(ce_path)

        with zipfile.ZipFile(zip_path) as zf:
            for info in zf.infolist():
                assert info.compress_type == zipfile.ZIP_DEFLATED, (
                    f"{info.filename} is stored without DEFLATE compression"
                )


# ---------------------------------------------------------------------------
# Exclusions
# ---------------------------------------------------------------------------


class TestPackageZipExcludes:
    def test_pycache_directories_are_skipped(self, tmp_path: Path):
        ce_path = _build_ce(tmp_path)
        # Sprinkle dev artefacts the operator should not ship.
        (ce_path / "__pycache__").mkdir()
        (ce_path / "__pycache__" / "garbage.pyc").write_bytes(b"\x00\x00")
        (ce_path / "site-initializer" / "__pycache__").mkdir()
        (ce_path / "site-initializer" / "__pycache__" / "x.pyc").write_bytes(b"")

        gen = _make_generator()
        zip_path = gen.package_zip(ce_path)

        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
        assert not any("__pycache__" in n for n in names)

    def test_loose_pyc_files_are_skipped(self, tmp_path: Path):
        ce_path = _build_ce(tmp_path)
        (ce_path / "stray.pyc").write_bytes(b"")

        gen = _make_generator()
        zip_path = gen.package_zip(ce_path)

        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
        assert "stray.pyc" not in names

    def test_ds_store_files_are_skipped(self, tmp_path: Path):
        ce_path = _build_ce(tmp_path)
        (ce_path / ".DS_Store").write_bytes(b"")
        (ce_path / "site-initializer" / ".DS_Store").write_bytes(b"")

        gen = _make_generator()
        zip_path = gen.package_zip(ce_path)

        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
        assert not any(n.endswith(".DS_Store") for n in names)


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


class TestPackageZipErrors:
    def test_missing_directory_raises(self, tmp_path: Path):
        gen = _make_generator()
        with pytest.raises(FileNotFoundError):
            gen.package_zip(tmp_path / "does-not-exist")

    def test_directory_without_yaml_raises(self, tmp_path: Path):
        ce_path = tmp_path / "drupal-schema-empty"
        ce_path.mkdir()
        # No client-extension.yaml on purpose.
        gen = _make_generator()
        with pytest.raises(ValueError, match="client-extension.yaml"):
            gen.package_zip(ce_path)

    def test_idempotent_overwrites_existing_zip(self, tmp_path: Path):
        ce_path = _build_ce(tmp_path)
        gen = _make_generator()

        first = gen.package_zip(ce_path)
        # Mutate the source so we can detect whether the second run rewrote it.
        (ce_path / "client-extension.yaml").write_text(
            "drupal-schema:\n  type: siteInitializer\n  bumped: true\n",
            encoding="utf-8",
        )
        second = gen.package_zip(ce_path)

        assert first == second
        with zipfile.ZipFile(second) as zf:
            yaml = zf.read("client-extension.yaml").decode("utf-8")
        assert "bumped: true" in yaml
