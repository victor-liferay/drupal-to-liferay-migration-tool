# Final Validation Runbook — Site Initializer + Data Pipeline

End-to-end test plan to exercise the full **Drupal → Liferay** flow before
tagging a release of the migration tool.  Run this whenever you change the
Site Initializer generator, the Liferay connector, or the schema-resolution
contract between them.

The steps below assume a developer machine with both services running
locally — Drupal sandbox reachable via JSON:API and Liferay DXP 2026.Q1.1
LTS at `http://localhost:8080`.

> For a recipe-style operator walkthrough (first-time deploy,
> auto-deploy from `migrator run`, cross-machine handoff, multilingual
> schemas, troubleshooting), see
> [`site-initializer-cookbook.md`](site-initializer-cookbook.md).
> This runbook is the **release sign-off** path — it includes negative
> tests the cookbook does not cover.

---

## 0. Prerequisites

| Item | Expected |
|------|----------|
| Liferay DXP | 2026.Q1.1 LTS, running on `http://localhost:8080` |
| Drupal sandbox | reachable URL with JSON:API enabled, ≥ 1 content type, ≥ 1 vocabulary |
| Workspace | `bundles/` initialised, `blade server start` is running |
| Python | 3.10+ with `pip install -e .` (or `pyyaml`, `requests` in PYTHONPATH) |
| Config | `config.yaml` populated from `config.example.yaml` |

Ensure `liferay_strict_si: true` (default).  We want the strict path tested.

---

## 1. Generate the Site Initializer from the Drupal schema

```bash
python -m migrator.cli generate-site-initializer \
    --config config.yaml \
    --output client-extensions/drupal-schema/ \
    --extension-name drupal-schema
```

**Expected output** — the command prints a tree like:

```
client-extensions/drupal-schema/
├── client-extension.yaml
└── site-initializer/
    ├── site-configuration.json
    ├── content-structures/
    │   └── *.json                ← one DDM Structure per editorial bundle
    ├── object-definitions/
    │   └── *.json                ← one Object Def per data bundle
    └── list-type-definitions/
        └── *.json                ← one Picklist per allowed-values list field
```

**Sanity checks**

* Every JSON has a top-level `externalReferenceCode` (machine-readable, no
  whitespace).
* No `id` fields appear (IDs are assigned by the portal at deploy time).
* `client-extension.yaml` uses `type: siteInitializer`.

---

## 2. Deploy the SI Client Extension

```bash
cd client-extensions/drupal-schema
blade gw deploy
```

Watch `bundles/tomcat/logs/catalina.out` for:

```
STARTED com.liferay.client.extension.type.site.initializer ...drupal-schema...
```

Then check in the portal UI that the SI is registered:

`Control Panel → Configuration → Site Initializers → drupal-schema`

---

## 3. Pre-flight readiness check

```bash
python -m migrator.cli verify-readiness \
    --config config.yaml \
    --site-initializer client-extensions/drupal-schema/site-initializer
```

**Expected (happy path)**

```
Site Initializer readiness report
---------------------------------
folder: client-extensions/drupal-schema/site-initializer

[OK]   DDM Structure      drupal-ddm-article            → id=42301
[OK]   DDM Structure      drupal-ddm-page               → id=42302
[OK]   Object Definition  drupal-object-event           → id=40521
[OK]   Picklist           drupal-picklist-event-region  → id=40522

All 4 schema artifacts resolved. Phase 1 (data import) is safe to run.
```

Exit code **0**.

**If it returns 1**: an ERC didn't resolve.  Likely causes:

1. SI hasn't finished deploying — wait 10 s and retry.
2. SI deployment failed silently — check `catalina.out` for stack traces.
3. The site you target (`liferay_site_id` in config) doesn't have the bundle
   installed.

**If it returns 2**: connectivity to Liferay is broken — check URL, creds,
firewall.

---

## 4. Dry-run the data pipeline

```bash
python -m migrator.cli run --config config.yaml --dry-run
```

The pipeline reads from Drupal, transforms, but writes **nothing** to Liferay.
Confirm the report (HTML in `migration_output/migration_report.html`):

* `Object Definition` and `DDM Structure` resolutions all hit existing IDs
  (count of "created" should be 0; count of "resolved-by-erc" should match the
  number of bundles).
* No errors of the form `RuntimeError: Object Definition with externalReferenceCode=... not found`.

---

## 5. Real run

```bash
python -m migrator.cli run --config config.yaml
```

Spot-checks afterwards in the Liferay UI:

1. **Web Content** — your Drupal nodes mapped to editorial bundles appear
   under the configured site, with the correct DDM Structure.
2. **Custom Objects** — bundles routed via `object_content_types:` show up in
   `Control Panel → Custom Objects` with entries matching Drupal counts.
3. **Picklists** — list-type definitions populated with the allowed-values
   options that came from Drupal field config.
4. **Categories / Vocabularies** — taxonomies imported.
5. **Documents & Media** — files uploaded and referenced from content.
6. **Users** — ported with the role mapping in `user_role_map`.
7. **Menus** — navigation tree intact, parent/child preserved.

---

## 6. Negative path — confirm strict mode bites

Edit `config.yaml` and set:

```yaml
liferay_strict_si: true
```

Then **manually delete** one Object Definition from Liferay
(`Control Panel → Custom Objects → ... → Delete`) and rerun:

```bash
python -m migrator.cli run --config config.yaml --only event
```

Expected: pipeline aborts immediately with

```
RuntimeError: Object Definition with externalReferenceCode='drupal-object-event'
not found in Liferay. Deploy the Site Initializer client extension before
running the data migration.
```

This proves the connector no longer creates schema on the fly.

Restore the schema (`blade gw deploy` → re-run readiness check) before continuing.

---

## 7. Soft-fallback path (legacy compatibility)

> **Legacy escape hatch.** Strict SI is the supported production path —
> this section exists to confirm the legacy fallback still works for
> early pilots that haven't yet deployed an SI. Do not steer users
> here for new migrations.

Set `liferay_strict_si: false` and rerun the migration with one DDM Structure
removed.  Confirm:

* The migration completes.
* Affected Web Content uses the pre-installed **Basic Web Content** structure.
* `migration_output/migration_report.html` flags the affected content with a
  warning.

Note: the soft fallback covers DDM only. Object Definitions always raise
when their ERC fails to resolve — there is no legacy path for objects.

---

## 8. Sign-off

When all sections above pass, the release is ready to tag.  The Site
Initializer generator plus the connector's ERC-based schema resolution
replace the legacy runtime schema-creation code with a read-only
resolution layer keyed on `externalReferenceCode`.
