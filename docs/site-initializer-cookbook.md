# Site Initializer Cookbook

End-to-end recipe for provisioning a Liferay 2026.Q1.1 LTS site with the
Drupal schema, from "I have a config file" to "the data pipeline can
start". Read this once when you onboard a new Drupal source; afterwards
keep it as a reference for the recurring schema-refresh loop.

This document **stitches together** three existing references — read
them as appendices when you need depth on a specific decision:

- [`docs/site-initializer-architecture.md`](site-initializer-architecture.md)
  — *why* the SI exists, ADRs, ERC strategy, layout invariants.
- [`docs/migration-execution-guide.md`](migration-execution-guide.md)
  — full migration runbook (Phases 0–7) with Site Initializer covered
  in **Step 5.7**.
- [`docs/final-validation-runbook.md`](final-validation-runbook.md) —
  pre-release sign-off checklist with negative paths.

---

## Table of Contents

1. [Mental model](#1-mental-model)
2. [Prerequisites](#2-prerequisites)
3. [Recipe A — First-time provisioning (manual deploy)](#3-recipe-a--first-time-provisioning-manual-deploy)
4. [Recipe B — Refresh after a schema change (auto-deploy)](#4-recipe-b--refresh-after-a-schema-change-auto-deploy)
5. [Recipe C — Cross-machine handoff (--zip)](#5-recipe-c--cross-machine-handoff---zip)
6. [Recipe D — Multilingual schema](#6-recipe-d--multilingual-schema)
7. [Verification cheatsheet](#7-verification-cheatsheet)
8. [Troubleshooting](#8-troubleshooting)
9. [What changes between runs](#9-what-changes-between-runs)

---

## 1. Mental model

The data pipeline (`migrator run`) **never** creates DDM Structures,
Object Definitions or Picklists at runtime. Liferay 2026.Q1's headless
APIs cannot reliably persist DDM field definitions, so the migrator
relies on a **Site Initializer Client Extension** that pre-creates all
schema artifacts. The CE registers them by `externalReferenceCode`; the
data pipeline resolves those ERCs and writes content into the
already-provisioned containers.

```
Drupal source                Site Initializer CE              Liferay DXP
────────────                 ──────────────────              ───────────
node_type   ──map──►   object-definitions/*.json   ──deploy──►  Object Defs
node_type   ──map──►   ddm-structures/*.xml        ──deploy──►  DDM Structs
list_*      ──map──►   list-type-definitions/*.json ──deploy──► Picklists
                                                                   ▲
                                                                   │
                                                              migrator run
                                                              writes data
                                                              into them
```

> **Why XML for DDM Structures and not JSON?** `BundleSiteInitializer` in
> 2026.Q1.1 LTS only ingests DDM Structures from the legacy
> `ddm-structures/{machine_name}.xml` format (a `<root><structure>…<definition><![CDATA[{json}]]></definition></structure></root>`
> envelope). The modern Headless Data Engine `contentStructureFields`
> JSON shape is what the *delivery* API returns when you read a
> structure, but **not** what the SI ingests — feeding it
> `journal/structures/*.json` was a real mistake we made in an early
> iteration; the SI silently skipped the folder and `verify-readiness`
> reported "not found". See *Troubleshooting → DDM Structure not found*.

Three commands form the loop:

| Command | What it does |
|---------|--------------|
| `generate-site-initializer` | Walks the Drupal schema and emits the CE folder. Deterministic — same source produces the same bytes. |
| `blade gw deploy` *(or auto-deploy via `liferay_bundles_path`)* | Drops the CE into `bundles/osgi/client-extensions/`, the SPI registers schema in Liferay. |
| `verify-readiness` | Resolves every ERC against Liferay; refuses to proceed if any are missing. |

If you only remember one rule: **regenerate + redeploy whenever the
Drupal schema changes** — new content type, new field, new allowed
value, new translation. The fingerprint-based picklist dedup (B4)
handles renamed enums automatically; everything else needs a fresh
deploy.

---

## 2. Prerequisites

| Item | Expected |
|------|----------|
| Liferay DXP | 2026.Q1.1 LTS, running, you can log in at `http://localhost:8080` |
| Drupal source | reachable, JSON:API enabled, ≥ 1 content type |
| Workspace | `bundles/` initialised (`blade init -v 2026.q1.1` + `blade server init`) |
| Python | 3.10+ with `pip install -e .` (or `pyyaml`, `requests` on `PYTHONPATH`) |
| Config | `config.yaml` populated from `config.example.yaml` |

For the absolute first run on a fresh workspace, see the README
[Quick Start](../README.md#quick-start) §1 and the
[Migration Execution Guide](migration-execution-guide.md) §3 *(Phase 1:
Environment Setup)*.

---

## 3. Recipe A — First-time provisioning (manual deploy)

The "I just want it to work" path. Use this the first time you wire a
new Drupal source to a Liferay environment.

### A.1 Generate the CE

```bash
python -m migrator.cli generate-site-initializer \
    --config config.yaml \
    --output client-extensions/
```

Output (canonical layout — see [architecture §3](site-initializer-architecture.md#3-client-extension-layout)):

```
client-extensions/drupal-schema-<slug>/
├── client-extension.yaml
└── site-initializer/
    ├── site-configuration.json
    ├── ddm-structures/             (one .xml per editorial bundle, legacy DDM format)
    ├── object-definitions/         (one .json per data bundle)
    └── list-type-definitions/      (one .json per unique allowed-values list)
```

Each `ddm-structures/{machine_name}.xml` looks like:

```xml
<?xml version="1.0"?>
<root>
    <structure>
        <name language-id="en_US">Article</name>
        <description language-id="en_US">Basic page</description>
        <definition><![CDATA[
{
  "availableLanguageIds": ["en_US"],
  "defaultLanguageId": "en_US",
  "fields": [
    { "type": "text", "dataType": "string", "name": "body", … },
    …
  ]
}
        ]]></definition>
    </structure>
</root>
```

Two non-obvious choices worth flagging:

- The `<name>` element holds the **machine_name capitalised**
  (`"Article"`, `"Page"`), *not* the Drupal display label
  (`"Basic page"`). Liferay's headless content-structures endpoint does
  not expose `ddmStructureKey` in this version, so the connector
  resolves DDM ERCs by normalising `name` (lowercase + non-alphanumeric
  → `_`) and matching it against the suffix of `drupal-ddm-{machine}`.
  Using the human-readable label here would make the matcher fall on
  its face. The original Drupal label is preserved in
  `<description>` so users still see it in the UI.
- The `type` of every field must be a value registered in
  `DDMFormFieldTypeServicesRegistry` for this DXP minor — most notably
  `text`, `select`, `checkbox`, `date`, `numeric`, `image`,
  `document_library`. **`text_area` is *not* registered** in
  2026.Q1.1 LTS; using it raises
  `DDMFormValidationException$MustSetValidType` during ingestion. The
  generator therefore maps Drupal's `string_long` / `text_long` /
  `text_with_summary` to plain `text` and lets the renderer decide.

The slug defaults to the hostname of `drupal_url` with non-alphanumerics
collapsed to `-`. Override with `--site-slug acme` if you want a
human-readable name.

> **Note on picklist dedup (B4)** — when two bundles share an
> `allowed_values` set (e.g. `status: draft|published|archived` on
> Article *and* Event), the generator emits **one** `list-type-definitions/*.json`
> and wires both Object Definitions to the same canonical ERC.
> Alphabetically-first `(bundle, field)` wins as canonical. Empty
> `allowed_values` are never deduped — they get a per-bundle ERC because
> "empty" usually means *unreachable*, not *intentionally empty*.

### A.2 Deploy with blade

```bash
cd client-extensions/drupal-schema-<slug>
blade gw deploy
```

`blade gw deploy` packages the folder into a ZIP at the workspace root
and copies it to `bundles/osgi/client-extensions/`. Liferay's hot-deploy
picks it up.

### A.3 Confirm registration

Tail `bundles/tomcat/logs/catalina.out` and wait for:

```
STARTED drupal-schema-<slug>_1.0.0
```

The OSGi line is the load-bearing signal. The *Site Initializers*
control panel (`Control Panel → Configuration → Site Initializers`) is
slower to refresh but should also list your CE.

### A.4 Pre-flight readiness check

```bash
python -m migrator.cli verify-readiness \
    --config config.yaml \
    --site-initializer client-extensions/drupal-schema-<slug>/site-initializer
```

Happy path — every ERC resolves to a live Liferay ID, exit code **0**:

```
Site Initializer readiness report
---------------------------------
[OK]   DDM Structure         drupal-ddm-article             → id=42301
[OK]   Object Definition     drupal-object-event            → id=40521
[OK]   Picklist              drupal-picklist-event-region   → id=40522

All 3 schema artifacts resolved. Phase 1 (data import) is safe to run.
```

Exit codes: **0** OK · **1** ERCs missing or folder invalid · **2**
cannot reach Liferay. Anything non-zero — stop, fix, retry. Don't run
`migrator run`. Details on remediation in
[final-validation-runbook §3](final-validation-runbook.md#3-pre-flight-readiness-check).

### A.5 Pin DDM Structure IDs in `config.yaml` *(temporary, see G6)*

The data pipeline's mapper resolves `contentStructureId` for each
migrated node by looking up `ddm_structure` ERCs in (a) an explicit
config map and (b) the state DB. Since the SI provisions the
structures out-of-band, they are never written to the state DB, and
without an explicit map the mapper omits the field — Liferay then
rejects the load with HTTP 400.

For now, copy the IDs from the `verify-readiness` output (the
`id=NNNN` column) into `config.yaml`:

```yaml
content_structure_ids:
  article: 35704
  page:    35700
```

The map keys are Drupal **machine names**; values are Liferay numeric
IDs. You only need to do this once per environment; the IDs are stable
across deploys of the same SI. (Backlog item **G6** wires the mapper
to the target connector so this step disappears.)

You're done with provisioning. The data pipeline is now safe to start
(see [migration-execution-guide §6 onward](migration-execution-guide.md#6-phase-4-dry-run--validate-before-you-commit)).

---

## 4. Recipe B — Refresh after a schema change (auto-deploy)

For Drupal sources you already migrated once and the schema drifted
(field added, enum extended, content type renamed). This is the path you
should automate in CI once you trust it.

### B.1 Configure auto-deploy once

In `config.yaml`:

```yaml
liferay_bundles_path: /opt/liferay/2026.q1.1/bundles
liferay_si_deploy_timeout: 180   # seconds, default 180
```

`liferay_bundles_path` is the absolute path to the `bundles/` directory
produced by `blade server init`. Once set, `migrator run` will:

1. Regenerate the SI from the live Drupal schema.
2. ZIP the CE.
3. Hash the ZIP contents and compare against the last-deployed digest in
   the state database (`migration_output/migration_state.db`,
   table `site_initializer_deploys`).
4. If unchanged → skip the deploy entirely (fast path).
5. If changed → copy the ZIP to
   `<liferay_bundles_path>/osgi/client-extensions/` and tail
   `catalina.out` for `STARTED <erc>` (with timeout
   `liferay_si_deploy_timeout`).

### B.2 Run the migration

```bash
python -m migrator.cli run --config config.yaml
```

Console output for a schema change:

```
[INFO] Regenerating Site Initializer from Drupal source...
[INFO] SI digest 4b3c…f1 not previously deployed; copying ZIP to
       /opt/liferay/.../osgi/client-extensions/drupal-schema-acme.zip
[INFO] Waiting for STARTED drupal-schema-acme_1.0.0 (timeout 180s)...
[INFO] STARTED line observed after 12.4s.
[INFO] Recorded SI deploy in state DB.
[INFO] Pre-flight readiness OK — 4/4 ERCs resolve. Starting data import.
```

Console output for a no-op refresh (same digest):

```
[INFO] Regenerating Site Initializer from Drupal source...
[INFO] SI digest 4b3c…f1 matches last recorded deploy 2026-04-22T08:11:03Z;
       skipping deploy.
[INFO] Pre-flight readiness OK — 4/4 ERCs resolve. Starting data import.
```

### B.3 Skip the auto-deploy on demand

When you've already deployed manually (Recipe A) or you're debugging:

```bash
python -m migrator.cli run --config config.yaml --skip-si-deploy
```

`--skip-si-deploy` is a one-shot flag; it doesn't change the YAML.
`--dry-run` also short-circuits the deploy step regardless of
`liferay_bundles_path`.

> Auto-deploy never runs when `liferay_bundles_path` is unset — you'll
> see one warning at startup and the pipeline proceeds, trusting that
> you have already deployed manually. The behaviour is covered by
> `tests/test_cli_si_deploy.py`.

---

## 5. Recipe C — Cross-machine handoff (`--zip`)

When the box that runs the migrator is **not** the box that hosts
Liferay (CI runner, SaaS Liferay, hardened test environment).

### C.1 Generate + ZIP in one shot

```bash
python -m migrator.cli generate-site-initializer \
    --config config.yaml \
    --output client-extensions/ \
    --zip
```

The CLI emits both the folder *and* `client-extensions/drupal-schema-<slug>.zip`.

### C.2 Hand the ZIP to the Liferay operator

The recipient drops the ZIP directly into
`<liferay_bundles>/osgi/client-extensions/`. No `blade` required, no
unpacking — Liferay's CE deployer handles ZIP archives natively.

### C.3 Verify from your side

The migrator host doesn't need filesystem access to the Liferay box;
only HTTPS/HTTP. Run the readiness check remotely:

```bash
python -m migrator.cli verify-readiness \
    --config config.yaml \
    --site-initializer client-extensions/drupal-schema-<slug>/site-initializer
```

The validator hits Liferay's headless APIs to resolve each ERC, so it
works fine across hosts as long as `liferay_url` and credentials are
correct.

---

## 6. Recipe D — Multilingual schema

When `translation_languages` is set in `config.yaml` the SI generator
emits **per-locale labels** (B3 / SI-i18n) on:

- DDM Structure field labels and structure names.
- Object Definition field labels and definition labels.
- Picklist names and individual entry labels.

### D.1 Configure source languages

```yaml
translation_languages:
  - es
  - fr
  - de
```

Drupal's default language is always migrated; only list the
**additional** locales here. The connector fetches each entity with
`Accept-Language: <code>` to retrieve translated labels. See
[architecture §4.3](site-initializer-architecture.md#43-drupal-list_string--list_integer--picklist-definition)
for the picklist locale wiring.

### D.2 Verify translated labels

After deployment, open any Object Definition in
*Control Panel → Custom Objects → ... → Edit* and switch the language
dropdown — translated labels should appear for every locale you listed.
Same for picklist entries: *Control Panel → Lists → ... → Items*.

If a label is missing in a target locale the connector either failed to
fetch the translation (rare — check logs) or that translation simply
doesn't exist in Drupal yet (expected — Liferay falls back to the
default locale at runtime).

### D.3 Drupal locale → Liferay locale mapping

The mapping lives in `mappers.default._drupal_to_liferay_locale` and
follows the predictable IETF→Liferay convention (`es` → `es_ES`,
`pt-br` → `pt_BR`, `zh-hans` → `zh_CN`). Override there if your Drupal
site uses non-standard codes; tests in `tests/test_si_i18n.py` lock the
default behaviour.

---

## 7. Verification cheatsheet

| Concern | Command / location | Pass signal |
|---------|--------------------|-------------|
| CE compiles | `blade gw deploy` | Build succeeds, no Gradle errors. |
| OSGi registers | `tail -f bundles/tomcat/logs/catalina.out` | `STARTED drupal-schema-<slug>_1.0.0`. |
| SI control panel | `http://localhost:8080/group/control_panel/manage?p_p_id=com_liferay_site_initializer_web` | Entry listed and active. |
| Schema visible | *Custom Objects* / *Web Content Structures* / *Lists* | Drupal bundles + picklists appear under the target site. |
| ERCs resolve | `python -m migrator.cli verify-readiness ...` | Exit 0, every line `[OK]`. |
| Picklist dedup fired | Inspect `list-type-definitions/` | Fewer files than `list_*` fields means dedup happened; `INFO` logs name the merged set. |
| Translations applied | UI language dropdown on any field/entry | Translated labels for every locale in `translation_languages`. |
| Auto-deploy idempotent | Run `migrator run` twice in a row | Second run logs `digest matches last recorded deploy`. |

---

## 8. Troubleshooting

### `verify-readiness` returns exit code 1

An ERC didn't resolve. Most common causes, in order:

1. **SI hasn't finished registering** — wait 10 s and retry; the SPI
   activation is asynchronous after `STARTED`.
2. **Deploy failed silently** — search `catalina.out` for stack traces
   from `BundleSiteInitializer` or `SiteInitializerExtender`. Liferay
   logs the offending JSON file path.
3. **Wrong site** — `liferay_site_id` in `config.yaml` points at a site
   without the SI applied. Each SI binds to one site (`siteExternalReferenceCode`
   in `client-extension.yaml`).
4. **Stale ZIP** — `client-extensions/<name>.zip` lingered from an
   earlier deploy with different ERCs. Delete it from
   `bundles/osgi/client-extensions/` and redeploy.

### `verify-readiness` returns exit code 2

Connectivity. Check `liferay_url`, credentials, firewall, and that
Liferay is actually up (`curl http://localhost:8080/o/headless-admin-user/v1.0/my-user-account`).

### Auto-deploy times out waiting for `STARTED`

Default 180 s is generous for a local 2026.Q1.1 bundle. If you hit it:

- Increase `liferay_si_deploy_timeout` for slow VMs.
- Check whether the bundle activator threw — the migrator never sees
  `STARTED` if the SI extender rejected the JSON. `catalina.out` will
  have the validation error.
- If the digest changed but the deploy doesn't fire, check the
  `site_initializer_deploys` table in `migration_output/migration_state.db`;
  a stale row with the new digest means an earlier successful deploy
  was recorded but the bundle never landed (rare — usually a manual `rm`
  on the ZIP without clearing state).

### Generator emits zero `object-definitions/`

The Drupal bundle list resolved empty for the *object* bucket. Either:

- `object_content_types:` in `config.yaml` is empty (everything routed
  to DDM by default), **or**
- the connector's `fetch_entities('object_definition')` raised — see
  the warning logged at INFO level.

### `RuntimeError: ... not found in Liferay` during data import

`liferay_strict_si: true` is doing its job. Either deploy the SI
properly (Recipe A or B) or, for a partial migration, set
`liferay_strict_si: false` and accept the legacy fallback (DDM only;
Object Definitions still raise — there is no soft fallback there).

### `BundleSiteInitializer` logs `addOrUpdateDDMStructures took 0 ms`

The SI couldn't find any DDM XML files in the bundle. Check the
folder is exactly `site-initializer/ddm-structures/` (kebab-case,
plural) and that each file is `<machine_name>.xml`. Earlier
iterations of this generator wrote `journal/structures/*.json` —
`BundleSiteInitializer` silently ignores that path.

### `DDMFormValidationException$MustSetValidType: Invalid type set for field type X`

The `<definition>` JSON references a field `type` that is not
registered as a `DDMFormFieldType` service in this DXP minor. The
canonical set in 2026.Q1.1 LTS includes `text`, `select`,
`checkbox`, `radio`, `date`, `numeric`, `decimal`, `image`,
`document_library`, `paragraph`, `rich_text`. Notably **not**
`text_area`. The generator's `_DRUPAL_TO_DDM_LEGACY` table is the
single source of truth for this mapping — extend it carefully if
you discover a Drupal field type that isn't covered, and verify the
target type exists in your DXP version before shipping.

### `Unable to get content field value for "content" for content structure NN`

The connector tried to push a field named `content` into a custom
DDM Structure that has no such field. This happens when
`liferay_strict_si: false` (legacy "Basic Web Content" mode) is
left on while the migration target is actually a custom DDM. Fix
by setting `liferay_strict_si: true` in `config.yaml` — the
connector then forwards `contentFields` verbatim instead of
renaming `body → content` and dropping the rest.

### `verify-readiness` says `not found` even though the SI deployed cleanly

The SI applied to a *different* site than the one
`liferay_site_id` in `config.yaml` points at. Each
`drupal-schema-<slug>` Site Initializer binds to one site (its
`siteExternalReferenceCode`); the data pipeline reads from
whichever site `liferay_site_id` names. Cross-check both:

```bash
curl --user "..." \
    "http://localhost:8080/o/headless-admin-user/v1.0/my-user-account" \
    | grep -A1 '"descriptiveName"'
```

Match the `id` of the descriptiveName matching your SI's
`siteName` to `liferay_site_id`. After fixing it, re-run
`verify-readiness`.

### `node__article` / `node__page` fail load with `contentStructureId not resolved`

The mapper couldn't find the DDM Structure ID. Two paths:

1. **Quick fix (current)** — pin the IDs in `config.yaml` under
   `content_structure_ids:` per Recipe A.5. The `verify-readiness`
   output gives you the IDs verbatim.
2. **Proper fix (backlog G6)** — wire the mapper to the target
   connector so it can call `resolve_id_by_erc('ddm_structure',
   'drupal-ddm-{bundle}')` as a fallback.

### SI re-deploys but the site is not re-initialised

Liferay tracks per-site initialisation flags. Once a site has been
provisioned by an SI, redeploying the bundle does **not** re-apply
the SI to the same site, even if you regenerated the XML / JSON
artefacts. To force a clean re-apply during development, delete the
site from the Site Administration UI (`http://localhost:8080/group/control_panel/manage?p_p_id=com_liferay_site_admin_web_portlet_SiteAdminPortlet`)
and redeploy the CE — the SI will create a fresh site (with a new
group ID, so update `liferay_site_id` in `config.yaml` accordingly).
For production, prefer schema migrations that update structures in
place rather than rebuilding the site.

### Picklist labels look wrong after a Drupal config change

The picklist dedup uses a content fingerprint of `(value, label, per-locale translations)`. Renaming a *value* changes the fingerprint and forces
a new ERC; renaming only the *display name* of the field does **not**
change the fingerprint and the canonical (alphabetically-first) member
keeps "winning". To force-promote a different bundle's name as the
canonical label, rename the bundle or the field on the Drupal side.

---

## 9. What changes between runs

A useful litmus test for "do I need to redeploy the SI?":

| Drupal-side change | Need to redeploy? | Why |
|--------------------|-------------------|-----|
| New content type | **Yes** | New ERC, new JSON file. |
| New field on existing type | **Yes** | DDM/Object payload changes. |
| New `allowed_value` on a `list_*` field | **Yes** | Picklist fingerprint changes → new entries. |
| Renamed field label (English) | **Yes** | Object/DDM payload changes (label is part of payload). |
| New translation for an existing label | **Yes** | `name_i18n` payload changes. |
| Drupal node added/edited (data only) | **No** | Data goes through the regular `migrator run` pipeline. |
| Drupal user added | **No** | Not part of the SI surface. |
| Drupal taxonomy term added | **No** | Vocabularies/terms migrate as data. |

Auto-deploy (Recipe B) makes the "Yes" rows costless — the digest check
turns redundant runs into a no-op. For "No" rows the pipeline still
regenerates the SI but the digest matches and nothing redeploys.

---

## Appendix A — End-to-end validation log (2026-04-29)

For posterity, the exact command sequence that took a Drupal local
sandbox (3 users, 2 vocabularies, 6 categories, 5 articles, 3 pages,
4 menu items) all the way to a populated Liferay site:

```bash
# Phase 0 — generate the SI from live Drupal
python -m migrator.cli generate-site-initializer --config config.yaml
# → client-extensions/drupal-schema-localhost/site-initializer/
#     ddm-structures/{article,page}.xml

# Phase 1 — package & deploy the CE
cd client-extensions/drupal-schema-localhost
blade gw clean deploy
cd ../..
# Tail bundles/logs/liferay.YYYY-MM-DD.log for:
#   [BundleSiteInitializer:536] Initializing Localhost for group N
#   [BundleSiteInitializer:5735] Invoking addOrUpdateDDMStructures took N ms
#   [BundleSiteInitializer:554] Initialized Localhost for group N in M ms

# Phase 2 — pre-flight readiness
python -m migrator.cli verify-readiness --config config.yaml \
    --site-initializer client-extensions/drupal-schema-localhost/site-initializer
# [OK] DDM Structure drupal-ddm-article → id=35704
# [OK] DDM Structure drupal-ddm-page    → id=35700

# Phase 3 — pin DDM IDs in config.yaml
#   content_structure_ids:
#     article: 35704
#     page:    35700
#   (also set liferay_site_id to the new group ID, e.g. 35632)

# Phase 4 — dry-run the data pipeline
python -m migrator.cli run --config config.yaml --dry-run
# → 23 created, 0 failed (placeholders only)

# Phase 5 — real run
del migration_output\migration_state.db   # clean state from dry-run
python -m migrator.cli run --config config.yaml --skip-si-deploy
# → 23 created, 0 failed (real data in Liferay)

# Phase 6 — REST spot checks
curl --user "..." "http://localhost:8080/o/headless-delivery/v1.0/sites/35632/structured-contents?fields=id,title,contentStructureId"
# → totalCount: 8, all with correct contentStructureId
curl --user "..." "http://localhost:8080/o/headless-delivery/v1.0/sites/35632/navigation-menus"
# → 1 menu with 4 items, hierarchy preserved
```

Three real bugs were closed during this run:

- **G1** — the SI now emits `ddm-structures/*.xml` (not
  `journal/structures/*.json`) and only uses field types registered
  in the DDM service registry (`text`, no `text_area`).
- **G2** — DDM ERC resolution matches by canonical name
  (`Article` / `Page`) against the connector's
  `_get_ddm_structure_id_by_erc`. The visible failure mode was
  actually `liferay_site_id` pointing at the wrong site.
- **`liferay_strict_si` honor in structured-content load** — the
  connector no longer rewrites `body → content` for custom DDMs,
  only for the legacy "Basic Web Content" fallback.

A handful of secondary papercuts remain in the backlog (`G3` deployer
log path, `G4` `comment` field type, `G5` role-assignment 404, `G6`
mapper auto-resolves `contentStructureId`). None block production
migrations on 2026.Q1.1 LTS once Recipe A is followed end to end.

---

## Appendix B — Where to read next

- For the **why** behind each ADR (CE form factor, ERC strategy,
  layout): [`site-initializer-architecture.md`](site-initializer-architecture.md).
- For the **full migration runbook** with this cookbook as Step 5.7:
  [`migration-execution-guide.md`](migration-execution-guide.md).
- For the **release sign-off** sequence (negative paths,
  soft-fallback): [`final-validation-runbook.md`](final-validation-runbook.md).
- For the **Drupal → Liferay field mapping table**:
  [`drupal-liferay-mapping-guide.md`](drupal-liferay-mapping-guide.md).
