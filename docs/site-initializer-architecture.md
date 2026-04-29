# Site Initializer Architecture

> Reference for the **Drupal schema → Liferay Site Initializer** flow used by
> the migration tool. Read this when you need to understand *how* schema is
> provisioned in Liferay before the data import runs, or when you need to
> customise the generated Site Initializer for your own site.

---

## 1. Why a Site Initializer?

Liferay DXP 2026.Q1 LTS does not expose a working Headless API to create
schema objects in bulk:

| Operation | Endpoint | Result on 2026.Q1 |
|---|---|---|
| Create DDM Structure | `POST /o/headless-batch-engine/v1.0/import-task/com.liferay.dynamic.data.mapping.model.DDMStructure` | HTTP 200 but *"this method needs to be implemented"* |
| Create DDM Structure | `POST /o/data-engine/v2.0/data-definitions/by-content-type/journal` | Fields are *transient* — values cannot persist |
| Create Object Definition | `POST /o/object-admin/v1.0/object-definitions` | Works |
| Create Picklist Definition | `POST /o/headless-admin-list-type/v1.0/list-type-definitions` | Works |

Because the DDM endpoints don't actually persist structures, the migration
tool cannot create Web Content schema at runtime. Liferay's **Site
Initializer SPI** solves this: it provisions DDM Structures, Object
Definitions and Picklist Definitions through the same internal code paths
the product uses for its sample sites — bypassing the broken Headless
entry points.

The tool therefore generates a **Client Extension of type
`siteInitializer`** that you deploy *once per environment*. After deploy,
the data pipeline becomes ERC-only: it never tries to invent a structure
on the fly.

---

## 2. Architectural Decisions

### ADR-01 · Form factor: Client Extension of type `siteInitializer`

The generator emits a **Client Extension** (CE), not an OSGi bundle. The
CE carries `client-extension.yaml` plus a `site-initializer/` tree of
JSON files.

DXP 2026.Q1 has first-class CE support for `siteInitializer`, including
UI registration under *Control Panel → Sites → Site Initializers*. CEs
are declarative (JSON only), which fits a generator pipeline perfectly —
no Java compilation, no Gradle step in the output. OSGi bundles would
require shipping `build.gradle` and a Java class implementing
`com.liferay.site.initializer.SiteInitializer`. That's strictly more
work for no gain here.

The generator output is a plain folder. Packaging to `.zip` happens via a
minimal wrapper — no Blade/Gradle required on the generator side. Users
who prefer the Liferay workspace flow can drop the folder under
`client-extensions/` and deploy with `blade gw deploy`.

### ADR-02 · Scope: schema only

The Site Initializer contains **only** schema artifacts:

| In the Site Initializer | Left to the Headless pipeline |
|---|---|
| DDM Structures (Web Content templates) | Structured Content (articles, pages) |
| Object Definitions (+ publish state) | Object Entries |
| Picklist (List Type) Definitions | Taxonomy Vocabularies |
| | Taxonomy Categories |
| | User Accounts |
| | Documents / Media |
| | Navigation Menus / Items |

Schema is static per Drupal site; data changes every run. Mixing them in
the same artifact would break incremental re-runs (reinitialising the
site would reset migrated content) and couple two release cadences that
have no reason to move together.

The Site Initializer can be deployed **once** per target environment;
subsequent `migrator run` invocations never redeploy it unless the
Drupal schema itself changed (new content type, new field, new allowed
values on a `list_string`). Vocabularies stay in the Headless path
because categories (data) live under them.

### ADR-03 · Deployment

The current release ships **manual deployment**: you run
`migrator generate-site-initializer`, then `blade gw deploy`, then
`migrator verify-readiness` before launching the data import.

Auto-deploy from the pipeline (copy `.zip` to
`bundles/osgi/client-extensions/`, tail `catalina.out` until
`STARTED {erc}`) is on the roadmap; see [`TODO.md`](../TODO.md). For now
the pipeline aborts cleanly if pre-flight cannot resolve every ERC.

---

## 3. Client Extension layout

The generator produces this tree. Paths in **bold** are always present;
the rest appear only when the Drupal schema needs them.

```
drupal-schema-{site_slug}/
├── client-extension.yaml                          ← CE descriptor (siteInitializer + OAuth companion)
└── site-initializer/
    ├── site-configuration.json                    ← site metadata (membership, type)
    ├── object-definitions/
    │   ├── drupal-object-event.json               ← one file per data bundle
    │   └── drupal-object-product.json
    ├── list-type-definitions/
    │   └── drupal-picklist-{bundle}-{field}.json  ← one per list_string/list_integer
    └── journal/
        └── structures/
            ├── drupal-ddm-article.json            ← one file per editorial bundle
            └── drupal-ddm-page.json
```

> **Important — folder layout rule.**
> For `list-type-definitions/` and `object-definitions/` the JSON files
> must live **directly under the type folder**, NOT inside a scope
> subfolder (`group/`, `company/`, `asset-libraries/`). The
> `BundleSiteInitializer` extender iterates all children of the type
> folder and passes each entry to `FileInputStream`; encountering a
> directory throws `FileNotFoundException: ... (Access denied)` on
> Windows and aborts the whole initializer. Some Liferay Learn docs
> show the scope subfolder — that pattern does not apply to these two
> entity types on 2026.Q1.1 LTS.

### `client-extension.yaml`

Minimum viable descriptor — **two entries** are required: the
`siteInitializer` itself plus its companion
`oAuthApplicationHeadlessServer`. The validator
(`validateClientExtensions` Gradle task) rejects a siteInitializer
without this OAuth pairing.

```yaml
assemble:
  - from: site-initializer
    into: site-initializer

drupal-schema-{site_slug}:
  name: "Drupal Schema — {Site Name}"
  description: "Provisions Object Definitions, Picklists and DDM Structures migrated from Drupal."
  oAuthApplicationHeadlessServer: drupal-schema-{site_slug}-oauth-headless-server
  siteExternalReferenceCode: drupal-schema-{site_slug}-site
  siteFriendlyURL: /drupal-schema-{site_slug}
  siteName: "Drupal Schema — {Site Name}"
  type: siteInitializer

drupal-schema-{site_slug}-oauth-headless-server:
  description: "OAuth application used by the Drupal Schema Site Initializer to call headless APIs."
  homePageURL: http://localhost:8080           # MUST have a valid http/https scheme
  name: "Drupal Schema OAuth Headless Server — {Site Name}"
  oAuthActions:
    - "Liferay.Headless.Admin.Content.everything"
    - "Liferay.Headless.Admin.List.Type.everything"
    - "Liferay.Headless.Admin.Taxonomy.everything"
    - "Liferay.Headless.Admin.User.everything"
    - "Liferay.Headless.Batch.Engine.everything"
    - "Liferay.Headless.Delivery.everything"
    - "Liferay.Object.Admin.REST.everything"
  type: oAuthApplicationHeadlessServer
```

**Validator rules** (fail-fast, one per `blade gw deploy`):

1. `oAuthApplicationHeadlessServer` — siteInitializer requires a paired
   OAuth app by ID.
2. `siteExternalReferenceCode` — stable ERC for the site; without it
   `blade gw deploy` refuses the build.
3. `siteName` — top-level property (NOT inside
   `typeSettings: ["siteName=..."]`).
4. `homePageURL` — required on the companion OAuth app with a valid
   scheme, else `OAuth2ApplicationHomePageURLSchemeException: null` at
   activate time.

The ERC of the CE itself is `drupal-schema-{site_slug}` where
`{site_slug}` is derived from `drupal_url` (host, lowercased,
non-alphanumerics replaced by `-`). This ERC is **not** used by the
data pipeline — it only identifies the CE for registration / replacement
in Liferay.

---

## 4. Drupal → Site Initializer entity mapping

### 4.1 Drupal `node_type` (editorial) → DDM Structure

One JSON file per bundle under `site-initializer/journal/structures/`.
File name matches the ERC: `drupal-ddm-{bundle}.json`.

**Input** (from `DrupalSourceConnector.fetch_entity_types`):

```jsonc
{
  "type": "node_type--node_type",
  "attributes": {
    "drupal_internal__type": "article",
    "name": "Article",
    "_fields": [
      {"field_name": "title",     "field_type": "string",            "label": "Title", "required": true},
      {"field_name": "body",      "field_type": "text_with_summary", "label": "Body"},
      {"field_name": "field_image", "field_type": "image",           "label": "Image"}
    ]
  }
}
```

**Output shape** (matches `DDMStructure` JSON as Liferay serialises it
in SI exports):

```jsonc
{
  "externalReferenceCode": "drupal-ddm-article",
  "name": {"en_US": "Article"},
  "defaultLanguageId": "en_US",
  "availableLanguageIds": ["en_US"],
  "contentType": "journal",
  "structureFields": [
    {"name": "title",       "dataType": "string", "type": "text",       "indexType": "keyword", "label": {"en_US": "Title"}, "required": true},
    {"name": "body",        "dataType": "html",   "type": "text_area",  "indexType": "text",    "label": {"en_US": "Body"}},
    {"name": "field_image", "dataType": "image",  "type": "image",      "indexType": "none",    "label": {"en_US": "Image"}}
  ]
}
```

Field-level mapping reuses the `_DRUPAL_TO_DDM_FIELD` table in
`mappers/default.py`. The Site Initializer generator imports it — it
does not duplicate the table.

### 4.2 Drupal `node_type` (data-centric) → Object Definition

One JSON file per bundle listed in `config.object_content_types` under
`site-initializer/object-definitions/`. File name:
`drupal-object-{bundle}.json`.

**Output shape** mirrors what `mappers/default.py::_map_object_definition`
already produces for the Headless API — the SI consumes the exact same
JSON payload, plus one extra key:

```jsonc
{
  "externalReferenceCode": "drupal-object-event",
  "name": "Event",
  "label": {"en_US": "Event"},
  "pluralLabel": {"en_US": "Events"},
  "scope": "site",
  "portlet": false,
  "panelCategoryKey": "control_panel.objects",
  "active": true,                              // ← installs the definition as published
  "objectFields": [
    {
      "name": "title",
      "businessType": "Text",
      "DBType": "String",
      "required": true,
      "indexed": true,
      "indexedAsKeyword": false,
      "indexedLanguageId": "en_US",
      "label": {"en_US": "Title"},
      "system": false
    }
  ]
}
```

`active: true` replaces the two-step *create-then-publish* flow that the
pre-SI connector used.

### 4.3 Drupal `list_string` / `list_integer` → Picklist Definition

Picklists appear in Drupal as the `allowed_values` of a `list_string` or
`list_integer` field. Crucially, `allowed_values` is **not** stored on
the per-bundle `field_config` — it lives on the global
`field_storage_config`. The connector therefore makes **two** JSON:API
calls per list field:

1. `GET /jsonapi/field_config/field_config?filter[entity_type]=node&filter[bundle]={bundle}` —
   the per-bundle field record. Tells us a field is a `list_string` and
   gives us its label.
2. `GET /jsonapi/field_storage_config/field_storage_config?filter[entity_type]=node&filter[field_name]={field_name}` —
   the global storage record. Carries `attributes.settings.allowed_values`
   as either a list of `{value, label}` dicts or a flat `{value: label}`
   map (Drupal 8 vs 9/10).

`DrupalSourceConnector._fetch_field_allowed_values` performs the second
call lazily (only for `list_*` fields), normalises both shapes, and
attaches the result to the field dict as `allowed_values`. If the call
fails (auth, missing endpoint, etc.) the connector returns `[]` and the
generator emits the picklist with no entries plus a warning — schema
files are still generated.

The generator emits one picklist per unique `(bundle, field_name)` pair.

File: `site-initializer/list-type-definitions/drupal-picklist-{bundle}-{field}.json`

ERC convention: `drupal-picklist-{bundle}-{field}`.

**Output shape**:

```jsonc
{
  "externalReferenceCode": "drupal-picklist-event-field-region",
  "name": "Region",
  "name_i18n": {"en_US": "Region"},
  "listTypeEntries": [
    {"externalReferenceCode": "drupal-picklist-event-field-region-eu", "key": "eu", "name": "EU", "name_i18n": {"en_US": "EU"}},
    {"externalReferenceCode": "drupal-picklist-event-field-region-us", "key": "us", "name": "US", "name_i18n": {"en_US": "US"}}
  ]
}
```

**Wiring to Object Definitions.** When `_map_object_definition`
encounters a `list_*` field, it emits a `Picklist` field whose
`objectFieldSettings` include
`listTypeDefinitionExternalReferenceCode = drupal-picklist-...`. Liferay
resolves the reference at SI-install time.

---

## 5. ERC strategy

All ERCs follow the pattern documented in the
[mapping guide](drupal-liferay-mapping-guide.md), §4.

| Entity | ERC pattern | Provided by | Consumed by |
|---|---|---|---|
| DDM Structure | `drupal-ddm-{bundle}` | Site Initializer | `_map_node_as_structured_content` |
| Object Definition | `drupal-object-{bundle}` | Site Initializer | `_map_node_as_object` |
| Picklist Definition | `drupal-picklist-{bundle}-{field}` | Site Initializer | Object Definition `objectFieldSettings` |
| Site Initializer CE itself | `drupal-schema-{site_slug}` | Generator | Liferay CE registry |

The data-pipeline ERCs (`drupal-vocab-*`, `drupal-term-*`,
`drupal-user-*`, `drupal-file-*`, `drupal-media-*`, `drupal-node-*`,
`drupal-menu-*`) are unchanged from earlier releases.

---

## 6. Pipeline integration

### 6.1 Phase 0 — generate · deploy · verify

```
┌───────────────────┐    ┌──────────────────┐    ┌────────────────┐
│ generate-         │───▶│  blade gw deploy │───▶│ verify-        │
│ site-initializer  │    │  (manual today)  │    │ readiness      │
│ (reads Drupal)    │    │                  │    │                │
└───────────────────┘    └──────────────────┘    └────────────────┘
        │                        │                       │
        ▼                        ▼                       ▼
   client-extensions/      bundles/osgi/             resolves every
   drupal-schema-*/        client-extensions/        drupal-ddm-* /
                           (STARTED logged)          drupal-object-* /
                                                     drupal-picklist-*
                                                     via Headless
```

Phase 0 runs before `taxonomy_vocabulary` (the first data entity).

1. **Generate** — `migrator generate-site-initializer` walks the Drupal
   schema and emits the CE folder + `client-extension.yaml`.
2. **Deploy** — `blade gw deploy` from the CE folder (Liferay workspace
   flow). Wait for `STARTED {erc}` in `bundles/tomcat/logs/catalina.out`.
3. **Verify** — `migrator verify-readiness` issues
   `GET …/by-external-reference-code/{erc}` for every expected ERC and
   asserts a 2xx. Any missing ERC aborts with a clear diagnostic.

### 6.2 LiferayConnector behaviour

The connector resolves SI-managed schema by ERC instead of trying to
create it via the Headless API:

- `_create_object_definition(data)` calls
  `_get_object_definition_id_by_erc(erc)` and either returns the
  resolved ID or raises a `RuntimeError` whose message points the user
  at this doc.
- `_create_ddm_structure(data)` calls
  `_get_id_by_erc("ddm_structure", erc)` first; only when
  `config.liferay_strict_si is False` does it fall back to Basic Web
  Content (with a warning). With strict mode on (the default), a missing
  ERC raises.

A public method gives any caller — pipeline, mapper, or the readiness
validator — a single entry point for ERC → ID resolution:

```python
def resolve_id_by_erc(
    self,
    entity_type: str,    # "object_definition" | "ddm_structure" | "picklist"
    external_ref: str,
) -> Optional[str]:
    """Translate a known ERC into the Liferay numeric ID assigned by the SI.

    Returns None on miss (caller decides whether that's fatal). Network
    errors are swallowed and reported as None.
    """
```

The set of SI-managed types is exposed as `_SI_MANAGED_TYPES`
(`object_definition`, `ddm_structure`, `picklist`). The picklist endpoint
`/o/headless-admin-list-type/v1.0/list-type-definitions` is registered
in `_LIST_ENDPOINTS` so `entity_exists("picklist", erc)` works out of
the box (used by the readiness validator).

**Strict-vs-soft toggle.** `MigrationConfig.liferay_strict_si`
(default `True`) controls fallback behaviour. In strict mode every
SI-managed ERC must resolve or the run fails fast — what production
deployments want. Set it to `False` in your YAML config for partial
migrations and demos where the SI hasn't been deployed for every bundle
yet; in that mode DDM lookups fall back to Basic Web Content.

### 6.3 Pre-flight readiness validation

`scripts/verify_readiness.py` is a standalone script callable as
`migrator verify-readiness`. Inputs:

- Generated SI folder (to know which ERCs to check).
- Liferay base URL + credentials (from `config.yaml`).

Outputs: structured report on stdout, exit code 0 on full resolution,
1 if any ERC is missing, 2 on connectivity error.

```
Site Initializer readiness report
---------------------------------
[OK]   DDM Structure         drupal-ddm-article          → id=42301
[OK]   DDM Structure         drupal-ddm-page             → id=42302
[OK]   Object Definition     drupal-object-event         → id=40117
[FAIL] Picklist Definition   drupal-picklist-article-field_region  → not found

1 of 4 schema artifacts missing. The Site Initializer may not have
finished registering. Retry in a few seconds or check catalina.out.
```

---

## 7. Invariants

These invariants must hold across releases. Break any one and the
pipeline silently produces wrong data.

1. **ERC stability.** DDM Structure, Object Definition and Picklist
   ERCs emitted by the SI are **exactly** `drupal-ddm-{bundle}`,
   `drupal-object-{bundle}` and `drupal-picklist-{bundle}-{field}`.
2. **Mapper stability.** `mappers/default.py::_map_object_definition`
   emits the same field-level JSON for both the Headless code path and
   the Site Initializer generator — the SI generator wraps the mapper,
   it doesn't rewrite it.
3. **State DB additivity.** Any future Site Initializer state table
   (e.g. for tracking deploy digests) is additive only. Existing tables
   (`migrations`, `checkpoints`, …) are untouched.
4. **Dry-run honesty.** `migrator run --dry-run` performs no writes to
   `bundles/`. Pre-flight verification still runs and reports what is
   missing.
5. **Single source of truth for field types.** The
   `_DRUPAL_TO_DDM_FIELD` and `_DRUPAL_TO_OBJECT_FIELD` tables stay in
   `mappers/default.py`. The SI generator *imports* them — it does not
   copy them.

---

## 8. Known limitations and gotchas

1. **DDM Structure JSON schema.** `structureFields` vs `rootElements` vs
   the XML `definition` string: Liferay has used different
   serialisations across versions. The current generator targets 2026.Q1
   SI reader expectations. Reverse-engineering via *export a site as
   SI* from the UI is the fastest way to nail down format changes if
   you upgrade.
2. **Picklist referenced from Object.** The link between an Object
   Field of type `Picklist` and a `list-type-definitions/*.json` file
   in the same SI relies on `listTypeDefinitionExternalReferenceCode`.
   Earlier Liferay versions required numeric IDs only; 2026.Q1 accepts
   ERCs.
3. **CE ZIP packaging.** Liferay expects `client-extension.yaml` at the
   root of the ZIP with no wrapping folder.
4. **Auto-deploy timing window.** `STARTED {erc}` can appear slightly
   before `/by-external-reference-code` queries return 2xx
   (registration is async). Budget ~5s, retry up to 30s per ERC.
5. **i18n.** The generator emits `{"en_US": "..."}` everywhere. If you
   need translated structure labels, populate `name_i18n` from Drupal's
   `configurable_language` entities (not implemented today).

---

## Appendix — Glossary

- **Site Initializer (SI)** — Liferay's mechanism for bootstrapping a
  site's schema, taxonomy, content and layouts in one declarative
  bundle.
- **Client Extension (CE)** — Since DXP 7.4, the recommended way to
  extend Liferay without OSGi modules.
- **DDM** — Dynamic Data Mapping. The subsystem that stores Web Content
  structures and templates.
- **ERC** — `externalReferenceCode`. Stable cross-system identifier
  for Liferay entities, used as the migration tool's idempotency key.
- **Picklist** — Liferay's term for an enumerated list of values. API
  name is `list-type-definition`.

## Appendix — References

- [`drupal-liferay-mapping-guide.md`](drupal-liferay-mapping-guide.md) — field-level mapping and 2026.Q1 quirks.
- [`liferay-headless-api-migration-reference.md`](liferay-headless-api-migration-reference.md) — API endpoints consumed by the data pipeline.
- [`migration-execution-guide.md`](migration-execution-guide.md) — operational runbook.
- [`final-validation-runbook.md`](final-validation-runbook.md) — end-to-end validation checklist.
- `connectors/liferay.py` — ERC-based schema resolution.
- `mappers/default.py::_map_object_definition`, `::_map_ddm_structure` — mappers reused by the SI generator.
- Liferay upstream:
  `liferay-portal/workspaces/liferay-sample-workspace/client-extensions/liferay-sample-site-initializer-*` — canonical CE layout.
