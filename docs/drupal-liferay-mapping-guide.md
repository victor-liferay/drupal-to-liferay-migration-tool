# Drupal → Liferay DXP Mapping Guide

> **Systems:** Drupal 9 / 10 (JSON:API) → Liferay DXP 2026.Q1 LTS

Practical reference for equivalences between Drupal and Liferay entities
and fields.  Reflects real behaviour on 2026.Q1 — including API quirks
and limitations encountered during end-to-end validation.

---

## Table of Contents

1. [Entity Equivalence Table](#1-entity-equivalence-table)
2. [Field Type Mapping](#2-field-type-mapping)
3. [Role Mapping](#3-role-mapping)
4. [ERC Patterns (externalReferenceCode)](#4-erc-patterns)
5. [Liferay 2026.Q1-Specific Behaviours](#5-liferay-2026q1-specific-behaviours)
6. [Known Limitations and Special Cases](#6-known-limitations-and-special-cases)
7. [Migration Order](#7-migration-order)

---

## 1. Entity Equivalence Table

| Drupal Entity | JSON:API Type | Liferay Equivalent | Liferay API | Notes |
|---|---|---|---|---|
| **Content Type** (config) | `node_type--node_type` | DDM Structure **or** Object Definition | See §5.1 — do not create via Batch Engine in 2026.Q1 | Editorial types → DDM Structure; data types → Object |
| **Node (article/page)** | `node--{bundle}` | Structured Content (Web Content) | `POST /o/headless-delivery/v1.0/sites/{id}/structured-contents` + `PATCH` | See §5.2 — POST does not persist `contentFields`, requires subsequent PATCH |
| **Node (data)** | `node--{bundle}` | Object Entry | `POST /o/c/{pluralObjectName}/` | Only for bundles listed in `object_content_types` in config |
| **Taxonomy Vocabulary** | `taxonomy_vocabulary--taxonomy_vocabulary` | Taxonomy Vocabulary | `POST /o/headless-admin-taxonomy/v1.0/sites/{id}/taxonomy-vocabularies` | 409 on re-run → resolve by ERC |
| **Taxonomy Term** | `taxonomy_term--{vocab}` | Taxonomy Category | `POST /o/headless-admin-taxonomy/v1.0/taxonomy-vocabularies/{id}/taxonomy-categories` | Roots first; children via `/taxonomy-categories/{parentId}/taxonomy-categories` |
| **User** | `user--user` | User Account | `POST /o/headless-admin-user/v1.0/user-accounts` | `familyName` cannot be empty (400). Temporary password, force reset. |
| **File** (managed) | `file--file` | Document & Media | `POST /o/headless-delivery/v1.0/sites/{id}/documents` (multipart) | Only files with `status=true`. Batch Engine does not support binaries. |
| **Media Image** | `media--image` | Document & Media | `POST /o/headless-delivery/v1.0/sites/{id}/documents` (multipart) | Requires two hops: media → `file--file`. Include `?include=field_media_image`. |
| **Media Document** | `media--document` | Document & Media | `POST /o/headless-delivery/v1.0/sites/{id}/documents` (multipart) | Same as Media Image. |
| **Menu** (config) | `menu--menu` | Navigation Menu | `POST /o/headless-delivery/v1.0/sites/{id}/navigation-menus` | Menu shell; items are managed via PUT (see §5.3) |
| **Menu Link** | `menu_link_content--menu_link_content` | Navigation Menu Item | `PUT /o/headless-delivery/v1.0/navigation-menus/{id}` (full tree) | See §5.3 — endpoint `/navigation-menu-items` does not exist in 2026.Q1 |
| **Custom Block** | `block_content--{bundle}` | Structured Content (in a "Blocks" folder) | `POST /o/headless-delivery/v1.0/sites/{id}/structured-contents` | Block *placement* (region/page) is not exposed by JSON:API; requires manual migration. |
| **Paragraphs** | `paragraph--{bundle}` | No direct equivalent | N/A | See §6.1 for migration strategies. |
| **Role** (config) | `user_role--user_role` | Role | UI or Groovy console only | There is no headless API to create roles or assign permissions. |

---

## 2. Field Type Mapping

### 2.1 Drupal → Web Content (DDM)

| Drupal Type | Liferay DDM Type | Transformation Notes |
|---|---|---|
| `string` | `text` | Copy directly. Max 255 chars; use multiline `text` if longer. |
| `string_long` | `text` (multiline) | No HTML. |
| `text` / `text_long` | `text` (HTML) | Use `processed` (rendered HTML), not `value` (raw markup with Drupal tokens). |
| `text_with_summary` | `text` (HTML) + optional `summary` field | `processed` → HTML body; `summary` → separate text field. |
| `integer` | `integer` | Direct copy. |
| `decimal` / `float` | `decimal` | Direct copy. Avoid for monetary values (floating-point precision). |
| `boolean` | `checkbox` | Direct `true`/`false`. |
| `datetime` | `date` | Normalise to ISO 8601 UTC. |
| `link` | `link` | Store `uri` + `title`. Internal URIs (`internal:/node/42`) require post-migration resolution. |
| `email` / `telephone` | `text` | No dedicated email/phone type in DDM. |
| `image` | `image` | Upload to D&M first; use `{ "image": { "id": docId } }` in `contentFieldValue`. |
| `file` | `document_library` | Upload to D&M; use `{ "document": { "id": docId } }` in `contentFieldValue`. |
| `entity_reference` → taxonomy | `taxonomyCategoryIds[]` in the article payload | Resolve Drupal UUID → Liferay category ID using the state ID map. |
| `list_string` / `list_integer` | `select` | Create options with `predefinedValue` in the DDM structure. |

### 2.2 Drupal → Liferay Object Field

| Drupal Type | `businessType` | `DBType` | Required `objectFieldSettings` |
|---|---|---|---|
| `string` | `Text` | `String` | — |
| `string_long` | `LongText` | `Clob` | — |
| `text` / `text_long` / `text_with_summary` | `RichText` | `Clob` | — |
| `integer` | `Integer` | `Integer` | — |
| `decimal` / `float` | `Decimal` | `Double` | — |
| `boolean` | `Boolean` | `Boolean` | — |
| `datetime` (date only) | `Date` | `Date` | `[{name:"timeStorage",value:"convertToUTC"}]` |
| `datetime` (date+time) | `DateTime` | `DateTime` | `[{name:"timeStorage",value:"convertToUTC"}]` |
| `list_string` / `list_integer` | `Picklist` | `String` | `listTypeDefinitionId` required |
| `email` / `telephone` / `link` | `Text` | `String` | — |
| `entity_reference` → taxonomy | — | — | Use `taxonomyCategoryIds[]` in the entry, not an Object field |
| `entity_reference` → user | `LongInteger` | `Long` | Store the resolved Liferay `userId` |
| `entity_reference` → node | `LongInteger` / Object Relationship | `Long` | Prefer Object Relationship for typed references |
| `image` / `file` | `LongInteger` | `Long` | Store the D&M document ID |

> **Critical rule:** `indexedLanguageId` is **only** valid for `DBType` `String` and `Clob`.
> Never add it to `Date`, `DateTime`, `Integer`, `Double`, `Boolean`, or `Long` fields.

### 2.3 `contentFieldValue` Shapes (Web Content)

| DDM Field Type | Value shape in `contentFieldValue` |
|---|---|
| Text / HTML / TextArea | `{ "data": "text or HTML" }` |
| Image | `{ "image": { "id": documentId } }` |
| Document | `{ "document": { "id": documentId } }` |
| Link | `{ "link": "/web/guest/path" }` |
| Structured Content Link | `{ "structuredContentLink": { "id": contentId } }` |
| Date | `{ "data": "2024-06-15T00:00:00Z" }` |
| Select / Radio | `{ "data": "option_key" }` |

---

## 3. Role Mapping

| Drupal Role | Liferay Role | Notes |
|---|---|---|
| `administrator` | `Administrator` | |
| `editor` / `content_editor` / `reviewer` | `Content Reviewer` | |
| `author` / `content_author` / `publisher` | `Power User` | |
| `authenticated` | — | Do not migrate; this is the default role in Liferay. |
| `anonymous` | — | Do not migrate; equivalent to Guest in Liferay. |
| Any other custom role | Define in `user_role_map` in config | If no mapping exists, a warning is logged and the role is skipped. |

Roles are attached to the user payload under the internal key `_roles` and the
connector assigns them after creating the account.  There is no headless API to
create new roles — they must be pre-created in Liferay before running the migration.

---

## 4. ERC Patterns

`externalReferenceCode` values enable idempotent re-runs and prevent duplicates.
All patterns use the Drupal UUID (more stable than the numeric ID across exports).

| Entity | ERC Pattern | Example |
|---|---|---|
| Taxonomy Vocabulary | `drupal-vocab-{uuid}` | `drupal-vocab-3a4b5c6d-...` |
| Taxonomy Category | `drupal-term-{uuid}` | `drupal-term-7e8f9a0b-...` |
| User Account | `drupal-user-{uuid}` | `drupal-user-1c2d3e4f-...` |
| File / D&M Document | `drupal-file-{uuid}` | `drupal-file-a1b2c3d4-...` |
| Media | `drupal-media-{uuid}` | `drupal-media-e5f6a7b8-...` |
| Structured Content (node) | `drupal-node-{uuid}` | `drupal-node-f9a0b1c2-...` |
| Object Entry (node) | `drupal-node-{uuid}` | `drupal-node-d3e4f5a6-...` |
| Navigation Menu (shell) | `drupal-menu-{uuid}` | `drupal-menu-b7c8d9e0-...` |
| Navigation Menu Item | `drupal-menu-{uuid}` | same as the link content UUID |
| Object Definition | `drupal-object-{bundle}` | `drupal-object-event` |
| DDM Structure | `drupal-ddm-{bundle}` | `drupal-ddm-article` |

> **Upsert by ERC:**  
> `PUT /o/headless-delivery/v1.0/sites/{siteId}/structured-contents/by-external-reference-code/{erc}`  
> Works for all entities supported by the Headless Delivery/Admin APIs.

---

## 5. Liferay 2026.Q1-Specific Behaviours

This section documents the incompatibilities and API changes discovered during
E2E tests on Liferay `dxp-2026.q1.1-lts`.  These are differences from prior
documentation or earlier versions.

### 5.1 DDM Structures: Batch Engine non-functional → use a Site Initializer

**Symptom:** `POST /o/headless-batch-engine/v1.0/import-task/com.liferay.dynamic.data.mapping.model.DDMStructure`
returns `"This method needs to be implemented"`.

**Also affected:** The Data Engine API (`/o/data-engine/v2.0/data-definitions/by-content-type/journal`)
accepts the request but all created fields are *transient* (not storable)
in Structured Content.

**Solution: Site Initializer Client Extension.** Schema (DDM Structures, Object
Definitions, Picklist Definitions) is provisioned through Liferay's Site
Initializer SPI, which uses the same internal code paths as Liferay's bundled
sample sites and bypasses the broken Headless entry points entirely. The
migration tool generates the CE for you with `migrator generate-site-initializer`;
you deploy it once per environment with `blade gw deploy`. After that, the
data pipeline resolves DDM / Object / Picklist IDs **by ERC** and never tries
to create schema at runtime. Full details in
[`site-initializer-architecture.md`](site-initializer-architecture.md) and
the operational runbook in
[`migration-execution-guide.md`](migration-execution-guide.md), Step 5.7.

**Soft-fallback (legacy compatibility).** If you set
`liferay_strict_si: false` in `config.yaml`, the connector falls back to the
pre-installed **"Basic Web Content"** structure for any DDM ERC that doesn't
resolve. This keeps partial migrations and demos working without a deployed
Site Initializer, at the cost of losing per-bundle fields beyond `body`.
Strict mode (the default) is the supported path for production.

---

### 5.2 POST to structured-contents does not persist `contentFields`

**Symptom:** `POST /o/headless-delivery/v1.0/sites/{id}/structured-contents` with
`contentFields` in the body returns HTTP 200 and the article is created, but a
subsequent `GET` of the article returns empty `contentFields`.

**Implemented workaround:** Two-step call: POST to create the article, then PATCH
to write the content.

```python
# 1. Create the article (contentFields are ignored on POST)
response = POST /o/headless-delivery/v1.0/sites/{id}/structured-contents
content_id = response["id"]

# 2. Persist content fields with PATCH
PATCH /o/headless-delivery/v1.0/structured-contents/{content_id}
Body: { "contentFields": [ { "name": "content", "contentFieldValue": { "data": "<p>...</p>" } } ] }
```

---

### 5.3 Navigation Menu Items: endpoint `/navigation-menu-items` does not exist

**Symptom:** `POST /o/headless-delivery/v1.0/navigation-menus/{id}/navigation-menu-items`
returns HTTP 404.

**Implemented workaround:** Items are managed as a nested tree inside the menu
via `PUT /o/headless-delivery/v1.0/navigation-menus/{id}`.

```python
# Fetch the current menu state including its items
GET /o/headless-delivery/v1.0/navigation-menus/{id}?nestedFields=navigationMenuItems

# Append the new item to the tree and PUT the full menu
PUT /o/headless-delivery/v1.0/navigation-menus/{id}
Body: {
  "name": "Main Menu",
  "navigationMenuItems": [
    {
      "name": "Home",
      "type": "url",
      "typeSettings": { "url": "https://example.com" },
      "useCustomName": true,
      "navigationMenuItems": []          # children
    }
  ]
}
```

**Additional note:** The `GET` response for a menu **does not include `externalReferenceCode`**
in the items.  To identify a newly created item, search by `typeSettings.url`.

---

### 5.4 ERC filter not supported on structured-contents

**Symptom:** `GET /o/headless-delivery/v1.0/sites/{id}/structured-contents?filter=externalReferenceCode eq 'drupal-node-xxx'`
returns HTTP 400.

**Solution:** Use the site-scoped direct-by-ERC endpoint instead:

```
GET /o/headless-delivery/v1.0/sites/{siteId}/structured-contents/by-external-reference-code/{erc}
```

---

### 5.5 Taxonomy Categories: vocabulary endpoint returns only root categories

**Behaviour:** `GET /o/headless-admin-taxonomy/v1.0/taxonomy-vocabularies/{id}/taxonomy-categories`
returns **only** root-level categories, not subcategories.

To fetch the children of a category:
```
GET /o/headless-admin-taxonomy/v1.0/taxonomy-categories/{parentId}/taxonomy-categories
```

The `totalCount` from the vocabulary endpoint reflects only roots; for a full
count you must iterate recursively or use the integrity check script
(`scripts/integrity_check.py`).

---

### 5.6 User Account: `familyName` is required

**Symptom:** `POST /o/headless-admin-user/v1.0/user-accounts` with `familyName: ""`
returns HTTP 400.

**Solution:** If `field_last_name` is empty and the display name is a single word,
copy `givenName` as `familyName`.

```python
if not family_name:
    family_name = given_name   # Liferay requires a non-empty value
```

---

### 5.7 Vocabulary 409 on re-run

**Symptom:** A second run throws `409 Conflict` when creating vocabularies that already exist.

**Solution:** Catch the 409, `GET` by ERC, and return the existing ID:

```python
except _ConflictError:
    existing = GET /o/headless-admin-taxonomy/v1.0/sites/{id}/taxonomy-vocabularies
               ?filter=externalReferenceCode eq '{erc}'
    return existing["items"][0]["id"]
```

The same pattern applies to categories and users.

---

## 6. Known Limitations and Special Cases

### 6.1 Paragraphs — No direct equivalent

**Situation:** Drupal's Paragraphs module allows composing nodes from typed, nested
components (`paragraph--text`, `paragraph--image`, `paragraph--cta`, …).
Liferay has no direct equivalent in the headless API.

**Strategies by content complexity:**

| Strategy | When to use | How to implement |
|---|---|---|
| **A. Serialise into a RichText field** | Paragraphs are primarily text/image with no need for structured queries | Render each paragraph as HTML during extraction; concatenate into the Basic Web Content `content` field |
| **B. Flatten into Object fields** | Paragraph types have a fixed, known structure | Create fields in the Object Definition for each paragraph field; migrate the first value or a delimited set |
| **C. JSON in LongText** | Transitional migration; data will be processed later | Serialise the paragraph tree to JSON; store in a `Clob` field for later processing |
| **D. Rebuild as Fragments** | Paragraphs compose the visual page layout | Export the structure as Fragment JSON; import via Liferay Fragment Toolkit. Requires manual reconstruction. |

**Extraction note:** Paragraphs live in `relationships.field_sections.data[]` of
the parent node, ordered by `delta` (array position), not by any field on the
`paragraph--*` entity itself.  Use `?include=field_sections,...` and preserve
the array order.

---

### 6.2 Custom Blocks — Placement cannot be migrated automatically

The content of `block_content` can be migrated as Structured Content in a
"Blocks" folder.  However, the *placement* of the block (which region, on which
page) lives in config entities (`block.block.*.yml`) and is not exposed by JSON:API.

**Process:**
1. Export config with `drush config:export` and read the `.yml` files for `block.block.*`.
2. Migrate the content as Web Content articles.
3. Re-place manually in the Liferay Page Editor.

---

### 6.3 Roles and permissions — No write API

The `headless-admin-user` API is **read-only for roles**.  There is no endpoint
to create roles or assign permissions programmatically.

**Alternatives:**
- **Batch Engine** with `com.liferay.portal.kernel.model.UserGroupRole` to assign users to site roles.
- **Groovy Console** (Control Panel → Server Administration → Script) with `RoleLocalService`.
- **UI** for small sets of users.

Roles must be pre-created in Liferay before running the user migration.

---

### 6.4 Revision history cannot be migrated

Drupal stores the full revision history; JSON:API exposes only the current
revision.  Liferay Web Content supports versions, but the Headless Delivery API
can only create new versions — it cannot import history with original timestamps.

**Workaround:** Migrate only the current (latest published) revision.  If revision
history is critical, attach a JSON export of the revisions as a document in the
corresponding article folder in D&M.

---

### 6.5 Private files (`private://`)

Files with the `private://` scheme in Drupal require an authenticated session
(cookie or OAuth2), not just Basic Auth, to download.  JSON:API returns a
`/system/files/...` URL that goes through Drupal's access control.

**Workaround:** Use an HTTP session with admin credentials during extraction.
After uploading to D&M in Liferay, set `viewableBy` appropriately (`Members` or
`Owner`) to preserve the access restrictions.

---

### 6.6 `address` field (Address module)

No equivalent in Liferay Objects or DDM.  Break down into individual fields:

| Drupal sub-field | Recommended Liferay field |
|---|---|
| `address_line1`, `address_line2` | `Text` / `String` |
| `locality` (city) | `Text` / `String` |
| `administrative_area` (state/province) | `Text` / `String` |
| `postal_code` | `Text` / `String` |
| `country_code` (ISO 2-letter) | `Text` / `String` with `indexedAsKeyword: true` |
| `organization` | `Text` / `String` |

---

### 6.7 `daterange` field

There is no date-range field type in Liferay.  Split into two `Date`/`DateTime`
fields (e.g. `startDate`, `endDate`) with the setting `timeStorage: convertToUTC`.

---

### 6.8 `geofield` field (Geofield module)

No geolocation type in Liferay Objects or DDM.  Store latitude and longitude as
two separate `Decimal` / `Double` fields.  To display maps, use a Custom Element
Client Extension that consumes the stored coordinates.

---

### 6.9 Multilingual content

Drupal serves one translation per request.  The current pipeline migrates
**the default language only**.

For multilingual migrations:
1. Extract each language with a prefixed request: `GET /{langcode}/jsonapi/node/article/{uuid}`
2. Detect missing translations: if `attributes.default_langcode = true` in a
   non-default language request, that translation does not exist — skip it.
3. Create with the default language first (POST), then PATCH with `title_i18n` and
   localised `contentFields` for each additional language.

---

### 6.10 Object Definition — Must be published before creating entries

After creating an Object Definition via the API it is in *draft* state.  Attempting
to create Object Entries before publishing it returns an error.

```
POST /o/object-admin/v1.0/object-definitions/{id}/publish
```

This step must complete before any `POST /o/c/{pluralObjectName}/`.

---

## 7. Migration Order

Entities must be migrated in this order to avoid broken references.

```
Phase 0 — Schema / Structure
  01. Discover site_id
  02. Object Definitions (data types)
  03. Publish Object Definitions
  04. DDM Structures (editorial types)  ← provisioned by the Site Initializer (deployed before Phase 1)
  05. Taxonomy Vocabularies
  06. Picklist Definitions (list_string / list_integer fields)

Phase 1 — Reference data
  07. Taxonomy Terms  (roots before children — BFS)
  08. Users
  09. Files  (individual multipart upload, not Batch)
  10. Media  (Image + Document)

Phase 2 — Primary content
  11. Structured Content / Web Content Articles  (node → editorial)
  12. Object Entries  (node → data)

Phase 3 — Reference resolution
  13. taxonomyCategoryIds on articles  (from term ID map)
  14. Image/document IDs  (from file ID map)
  15. Referenced user IDs  (from user ID map)
  16. Cross-links between nodes  (from content ID map)

Phase 4 — Navigation
  17. Navigation Menus (shells)
  18. Navigation Menu Items (tree via PUT)

Phase 5 — Manual post-migration steps
  19. Create roles in Liferay (UI)
  20. Assign roles to users (Batch Engine or UI)
  21. Configure menu link targets (UI)
  22. Block placement / page layout (Page Editor)
  23. Paragraph reconstruction  (Fragments or manual layout)
  24. Verify private file permissions in D&M
```

### Dependency diagram

```
Vocabularies ──────────────────────────┐
Object Definitions (published) ────────┤
DDM Structures ────────────────────────┤
Picklists ─────────────────────────────┤
                                        ▼
                          Terms  (roots → children, BFS)
                                        │
Files / Media ─────────────────────────┤
Users ─────────────────────────────────┤
                                        ▼
                  Content (Structured Content / Object Entries)
                                        │
                         Reference resolution
                                        │
                         Menus / Navigation Items
                                        │
                         Roles / Permissions  (manual)
```

---

## Appendix A: Quick endpoint reference

| Entity | Creation endpoint | Upsert-by-ERC endpoint |
|---|---|---|
| Taxonomy Vocabulary | `POST .../sites/{id}/taxonomy-vocabularies` | `PUT .../taxonomy-vocabularies/by-external-reference-code/{erc}` |
| Taxonomy Category (root) | `POST .../taxonomy-vocabularies/{vocabId}/taxonomy-categories` | `PUT .../taxonomy-categories/by-external-reference-code/{erc}` |
| Taxonomy Category (child) | `POST .../taxonomy-categories/{parentId}/taxonomy-categories` | — |
| User Account | `POST /o/headless-admin-user/v1.0/user-accounts` | `PUT .../user-accounts/by-external-reference-code/{erc}` |
| Document | `POST .../sites/{id}/documents` (multipart) | `PUT .../documents/by-external-reference-code/{erc}` (multipart) |
| Structured Content | `POST .../sites/{id}/structured-contents` | `GET .../sites/{id}/structured-contents/by-external-reference-code/{erc}` ¹ |
| Object Definition | `POST /o/object-admin/v1.0/object-definitions` | — |
| Publish Object | `POST /o/object-admin/v1.0/object-definitions/{id}/publish` | — |
| Object Entry | `POST /o/c/{pluralName}/` | `PUT /o/c/{pluralName}/by-external-reference-code/{erc}` |
| Navigation Menu | `POST .../sites/{id}/navigation-menus` | — |
| Navigation Menu Items | `PUT .../navigation-menus/{id}` (full tree) ² | — |

¹ The OData filter `?filter=externalReferenceCode eq '...'` **does not work** in 2026.Q1.  
² The endpoint `POST .../navigation-menus/{id}/navigation-menu-items` does not exist in 2026.Q1.
