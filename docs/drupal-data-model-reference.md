# Drupal Data Model Reference — Migration Extraction Guide

> Scope: Drupal 9 and 10 (JSON:API era, i.e., JSON:API in core from D8.7+).
> Audience: Field mapping engine design for a Drupal → Liferay DXP migration tool.
> Last updated: 2026-04-06

---

## Table of Contents

1. [JSON:API Fundamentals](#1-jsonapi-fundamentals)
2. [Content Types (Nodes)](#2-content-types-nodes)
3. [Field Types Reference](#3-field-types-reference)
4. [Taxonomy](#4-taxonomy)
5. [Users](#5-users)
6. [Files and Media](#6-files-and-media)
7. [Menus](#7-menus)
8. [Blocks and Paragraphs](#8-blocks-and-paragraphs)
9. [Multilingual / Translations](#9-multilingual--translations)
10. [Pagination, Filtering, and Bulk Extraction Patterns](#10-pagination-filtering-and-bulk-extraction-patterns)
11. [Migration Gotchas Summary](#11-migration-gotchas-summary)

---

## 1. JSON:API Fundamentals

### URL Pattern

```
/jsonapi/{entity_type_id}/{bundle_id}
/jsonapi/{entity_type_id}/{bundle_id}/{uuid}
```

Examples:
```
/jsonapi/node/article
/jsonapi/node/article/a1b2c3d4-...
/jsonapi/taxonomy_term/tags
/jsonapi/user/user
/jsonapi/file/file
/jsonapi/media/image
/jsonapi/block_content/basic
/jsonapi/menu_link_content/menu_link_content
/jsonapi/paragraph/text_block
```

### Resource Type Naming

JSON:API uses `{entity_type}--{bundle}` as the `type` string inside the response payload. Examples:
- `node--article`
- `taxonomy_term--tags`
- `user--user`
- `file--file`
- `media--image`
- `block_content--basic`
- `paragraph--text_block`

### Response Structure

Every JSON:API response wraps payload in the standard envelope:

```json
{
  "data": [ /* or single object */ ],
  "included": [ /* side-loaded related resources via ?include= */ ],
  "links": {
    "self": "...",
    "next": "...",   /* pagination */
    "prev": "..."
  },
  "meta": {
    "count": 250    /* total record count */
  }
}
```

### Attributes vs. Relationships

- **Attributes**: scalar and structured fields (string, integer, date, body text, etc.)
- **Relationships**: entity reference fields. These appear under `relationships` in the response, NOT under `attributes`. They contain a `data` block with `type` and `id` (UUID), plus a `links.related` URL to fetch the referenced entity.

**Critical for extraction:** to get the values of related entities (e.g., taxonomy terms on a node, the file behind an image field), the migration tool must either:
1. Follow the `links.related` URL per relationship, or
2. Use `?include=field_name,field_name.sub_field` to side-load them in the same request.

### Authentication

- Anonymous read access is enabled by default for published content.
- Drafts, private content, and certain fields (user email) require an authenticated session (Basic Auth, OAuth2 via `simple_oauth` module, or cookie-based session).
- For full migration extraction, use an administrator account with Basic Auth or OAuth2.

---

## 2. Content Types (Nodes)

### Entity Machine Name

`node`

### Bundle Pattern

Each content type (e.g., `article`, `page`, `blog_post`) is a bundle. The bundle machine name appears in the content type admin UI.

### Base Fields (Always Present on Every Node)

| Field key | JSON:API location | Type | Notes |
|---|---|---|---|
| `nid` | `attributes.drupal_internal__nid` | integer | Internal database ID. Not UUID. Use UUID for cross-system references. |
| `uuid` | `id` (top-level) | string | Globally unique, stable across imports. Primary key for migration. |
| `vid` | `attributes.drupal_internal__vid` | integer | Revision ID. |
| `langcode` | `attributes.langcode` | string | Language code, e.g. `en`, `fr`. |
| `type` | `relationships.node_type.data.id` | UUID | The content type UUID. |
| `status` | `attributes.status` | boolean | `true` = published. |
| `title` | `attributes.title` | string | Node title. |
| `created` | `attributes.created` | string (ISO 8601) | e.g. `2024-01-15T10:30:00+00:00` |
| `changed` | `attributes.changed` | string (ISO 8601) | Last modified timestamp. |
| `promote` | `attributes.promote` | boolean | Promoted to front page. |
| `sticky` | `attributes.sticky` | boolean | Sticky at top of lists. |
| `default_langcode` | `attributes.default_langcode` | boolean | `true` if this is the default language version. |
| `revision_translation_affected` | `attributes.revision_translation_affected` | boolean | Whether this revision has translation changes. |
| `path` | `attributes.path` | object | `{ "alias": "/my-article", "pid": 5, "langcode": "en" }`. May be null if no alias. |
| `body` | `attributes.body` | object | `{ "value": "...", "format": "full_html", "processed": "...", "summary": "..." }` |

### Common Bundle-Specific Fields

Bundle-specific fields appear as `field_{machine_name}` under `attributes` (scalars) or `relationships` (entity references).

| Drupal field type | Example key | JSON:API location |
|---|---|---|
| Text (plain) | `field_subtitle` | `attributes.field_subtitle` |
| Text (formatted/body) | `field_intro_text` | `attributes.field_intro_text` (same structure as body) |
| Image | `field_image` | `relationships.field_image` → side-load file/media |
| File | `field_attachment` | `relationships.field_attachment` |
| Date | `field_event_date` | `attributes.field_event_date` (ISO 8601 string) |
| Date range | `field_date_range` | `attributes.field_date_range` → `{ "value": "...", "end_value": "..." }` |
| Boolean | `field_featured` | `attributes.field_featured` |
| Link | `field_external_url` | `attributes.field_external_url` → `{ "uri": "https://...", "title": "...", "options": {} }` |
| Integer | `field_count` | `attributes.field_count` |
| Decimal/Float | `field_price` | `attributes.field_price` |
| Email | `field_contact_email` | `attributes.field_contact_email` |
| Telephone | `field_phone` | `attributes.field_phone` |
| Entity reference (term) | `field_tags` | `relationships.field_tags` |
| Entity reference (node) | `field_related_articles` | `relationships.field_related_articles` |
| Entity reference (user) | `field_author` | `relationships.field_author` |
| List (text) | `field_category` | `attributes.field_category` (stored as the key value, e.g. `"blog"`) |
| Paragraphs | `field_sections` | `relationships.field_sections` (see Section 8) |

### Discovering All Content Types

```
GET /jsonapi/node_type/node_type
```

Returns all content type config entities. Each has `drupal_internal__type` = machine name, `attributes.name` = human label.

### Discovering Fields on a Content Type

Drupal does not expose field definitions via JSON:API by default. Use one of:
1. `GET /jsonapi/field_config/field_config?filter[entity_type]=node&filter[bundle]=article` — returns field config entities.
2. Drupal REST endpoint: `GET /entity/field_config?_format=json` (requires REST module).
3. Look at actual node response and introspect `attributes` and `relationships` keys.

---

## 3. Field Types Reference

### Text and Body Fields

| Drupal type | Module | JSON:API attribute shape |
|---|---|---|
| `string` | core | `"plain string value"` |
| `string_long` | core | `"plain long text"` |
| `text` | core | `{ "value": "raw", "format": "basic_html", "processed": "<p>rendered</p>" }` |
| `text_long` | core | Same as `text` |
| `text_with_summary` | core | `{ "value": "...", "format": "...", "processed": "...", "summary": "..." }` |

**Body field** is always `text_with_summary` type with field name `body`.

### Image Fields

Image fields point to a **file** entity (not a media entity unless using the Media module).

Attributes on the relationship data item when using `?include=field_image`:

```json
{
  "type": "file--file",
  "id": "<uuid>",
  "attributes": {
    "filename": "photo.jpg",
    "uri": {
      "value": "public://2024-01/photo.jpg",
      "url": "/sites/default/files/2024-01/photo.jpg"
    },
    "filemime": "image/jpeg",
    "filesize": 204800,
    "status": true
  }
}
```

If using a Media reference (Drupal 8.8+ Media Library), the relationship points to a `media--image` entity, which in turn has a `field_media_image` relationship pointing to the actual `file--file`. Two hops required.

**Image alt/title** text is stored on the image field itself, not on the file entity. When using `?include`, check the relationship `meta` object:

```json
"relationships": {
  "field_image": {
    "data": {
      "type": "file--file",
      "id": "<uuid>",
      "meta": {
        "alt": "A descriptive alt text",
        "title": "Image title",
        "width": 1200,
        "height": 800
      }
    }
  }
}
```

### Date Fields

| Drupal type | Storage | JSON:API output |
|---|---|---|
| `datetime` (date only) | `YYYY-MM-DD` | `"2024-06-15"` |
| `datetime` (date+time) | UTC datetime | `"2024-06-15T14:30:00+00:00"` |
| `daterange` | start + end | `{ "value": "2024-06-15", "end_value": "2024-06-20" }` |
| `timestamp` (base fields) | Unix epoch | ISO 8601 string in JSON:API |

### Boolean Fields

Stored and returned as JSON boolean: `true` or `false`.

### Link Fields

```json
{
  "uri": "https://example.com",
  "title": "Click here",
  "options": {
    "attributes": { "target": "_blank" }
  }
}
```

Internal links use `internal:/node/42` or `entity:node/42` as the URI scheme.

### Entity Reference Fields

Always appear under `relationships`, not `attributes`. Two sub-types:

1. **Single value**: `"data": { "type": "...", "id": "<uuid>" }`
2. **Multi-value (cardinality > 1)**: `"data": [ { "type": "...", "id": "<uuid>" }, ... ]`

### List Fields (Allowed Values)

Stored as the raw key value (not the human-readable label). The allowed values list is part of the field config, not the field data. You must fetch field config to resolve key → label mapping.

Types: `list_string`, `list_integer`, `list_float`.

### Geolocation / Address

Not core. Contributed modules (`geofield`, `address`) add custom field types. Their JSON:API attribute shapes vary by module version.

---

## 4. Taxonomy

### Entity Machine Name

`taxonomy_term` (terms), `taxonomy_vocabulary` (vocabularies)

### JSON:API Endpoints

```
GET /jsonapi/taxonomy_vocabulary/taxonomy_vocabulary          # list all vocabularies
GET /jsonapi/taxonomy_term/{vocabulary_machine_name}          # all terms in vocab
GET /jsonapi/taxonomy_term/{vocabulary_machine_name}/{uuid}   # single term
```

Example: `/jsonapi/taxonomy_term/tags`

### Vocabulary Fields

| Field | Location | Notes |
|---|---|---|
| `vid` | `attributes.drupal_internal__vid` | Internal integer ID |
| `uuid` | `id` | Stable UUID |
| Machine name | `attributes.drupal_internal__type` on vocabulary entity | e.g. `tags`, `categories` |
| Human label | `attributes.name` on vocabulary entity | |

### Taxonomy Term Base Fields

| Field | JSON:API location | Notes |
|---|---|---|
| `tid` | `attributes.drupal_internal__tid` | Internal integer ID |
| `uuid` | `id` | Use this as migration key |
| `vid` | `relationships.vid.data` | Reference to vocabulary; use `meta.drupal_internal__target_id` for machine name |
| `name` | `attributes.name` | Term label |
| `description` | `attributes.description` | `{ "value": "...", "format": "...", "processed": "..." }` |
| `weight` | `attributes.weight` | Integer, for ordering siblings |
| `langcode` | `attributes.langcode` | |
| `status` | `attributes.status` | Published/unpublished (D9+) |
| `path` | `attributes.path` | Alias object, may be null |
| `parent` | `relationships.parent.data` | **See hierarchy section below** |

### Taxonomy Hierarchy

Drupal stores taxonomy hierarchy via an `entity_reference` field named `parent`. As of Drupal 8.6+, this uses the standard entity reference field storage (table: `taxonomy_term__parent`).

**Root-level terms** (no parent) have:
```json
"relationships": {
  "parent": {
    "data": [
      {
        "type": "taxonomy_term--{vocab}",
        "id": "virtual",
        "meta": { "links": { "help": { ... } } }
      }
    ]
  }
}
```

The `id: "virtual"` is a sentinel value representing the tree root. It does not correspond to a real entity.

**Child terms** have the parent term UUID in `relationships.parent.data[0].id`.

**Multi-level hierarchy**: Drupal supports unlimited depth but exposes only the direct parent. To reconstruct the full tree, iterate all terms and build the parent-child map using UUIDs.

**Filtering top-level terms:**
```
GET /jsonapi/taxonomy_term/tags?filter[parent.id][value]=virtual
```

Or fetch all terms and filter programmatically where `parent.data[0].id === "virtual"`.

### Multilingual Terms

Taxonomy terms support translation via `content_translation` module. Fetch translations using language prefix (see Section 9).

---

## 5. Users

### Entity Machine Name

`user`

### JSON:API Endpoint

```
GET /jsonapi/user/user
GET /jsonapi/user/user/{uuid}
```

Type string: `user--user`

### User Base Fields

| Field | JSON:API location | Notes |
|---|---|---|
| `uid` | `attributes.drupal_internal__uid` | Integer. UID 0 = anonymous, UID 1 = superadmin |
| `uuid` | `id` | |
| `name` | `attributes.name` | Username. Publicly visible by default. |
| `mail` | `attributes.mail` | Email. **Only visible to authenticated users with permission.** Not in anonymous requests. |
| `created` | `attributes.created` | Registration date (ISO 8601) |
| `changed` | `attributes.changed` | Last modified |
| `access` | `attributes.access` | Last access timestamp |
| `login` | `attributes.login` | Last login timestamp |
| `status` | `attributes.status` | `true` = active, `false` = blocked |
| `langcode` | `attributes.langcode` | Preferred language |
| `timezone` | `attributes.timezone` | e.g. `"America/New_York"` |
| `default_langcode` | `attributes.default_langcode` | |
| `roles` | `relationships.roles.data` | Array of role references — see note below |

### Roles

Roles are config entities (not content entities). JSON:API does expose them:

```
GET /jsonapi/user_role/user_role
```

Type: `user_role--user_role`

On a user, `relationships.roles.data` is an array of `{ "type": "user_role--user_role", "id": "<uuid>" }` entries. The role machine name (e.g., `editor`, `administrator`) is in `attributes.drupal_internal__id` when the role entity is fetched or included.

**Access restriction:** The `roles` relationship is only returned if the requesting user has the "View own account details" permission or is an administrator. Anonymous extraction will NOT see roles.

### Permissions Model

Drupal uses a role-based permission system:

- **Roles** are config entities: `anonymous`, `authenticated`, and custom roles.
- **Permissions** are strings (e.g., `"edit any article content"`) assigned to roles.
- Permission assignments are NOT exposed via JSON:API. Extract via:
  - `GET /admin/config/people/permissions` (HTML admin UI, not suitable for programmatic use)
  - Drush: `drush role:list --format=json`
  - Configuration export: `config/sync/user.role.{role_name}.yml`

### Profile / Custom Fields on Users

Custom fields on users (added via Field UI) appear in `attributes` under `field_{machine_name}` or as relationships, identical to node field behavior.

---

## 6. Files and Media

### 6a. File Entities

#### Entity Machine Name: `file`

#### JSON:API Endpoint

```
GET /jsonapi/file/file
GET /jsonapi/file/file/{uuid}
```

Type: `file--file`

#### File Entity Fields

| Field | JSON:API location | Notes |
|---|---|---|
| `fid` | `attributes.drupal_internal__fid` | Internal integer ID |
| `uuid` | `id` | |
| `filename` | `attributes.filename` | Original filename |
| `uri.value` | `attributes.uri.value` | Stream wrapper URI, e.g. `public://2024-01/photo.jpg` |
| `uri.url` | `attributes.uri.url` | Root-relative URL, e.g. `/sites/default/files/2024-01/photo.jpg` |
| `filemime` | `attributes.filemime` | MIME type, e.g. `image/jpeg` |
| `filesize` | `attributes.filesize` | Bytes |
| `status` | `attributes.status` | `true` = permanent, `false` = temporary |
| `created` | `attributes.created` | Upload timestamp |
| `changed` | `attributes.changed` | |
| `uid` | `relationships.uid.data` | Uploading user UUID |

#### URI Schemes

| Scheme | Meaning | Typical disk path |
|---|---|---|
| `public://` | Publicly accessible | `{docroot}/sites/default/files/` |
| `private://` | Requires Drupal access check | `{private_files_path}/` (outside docroot) |
| `temporary://` | Temporary uploads | OS temp dir |

**For migration:** to download the actual file, convert the URI:
- `public://path/file.jpg` → `{base_url}/sites/default/files/path/file.jpg`
- `private://path/file.jpg` → `{base_url}/system/files/path/file.jpg` (or `/sites/default/private/path/file.jpg` depending on config). Requires authenticated request.

The `uri.url` property in JSON:API already contains the resolved root-relative URL for public files.

### 6b. Media Entities (Drupal 8.8+ / Media Module in core)

Media is a separate entity type wrapping file (or remote) sources.

#### Entity Machine Name: `media`

#### JSON:API Endpoint

```
GET /jsonapi/media/{media_type_bundle}
GET /jsonapi/media/{media_type_bundle}/{uuid}
```

Examples:
```
GET /jsonapi/media/image
GET /jsonapi/media/document
GET /jsonapi/media/video
GET /jsonapi/media/remote_video
```

Type: `media--image`, `media--document`, etc.

#### Media Entity Base Fields

| Field | JSON:API location | Notes |
|---|---|---|
| `mid` | `attributes.drupal_internal__mid` | Internal integer ID |
| `uuid` | `id` | |
| `name` | `attributes.name` | Media name/label |
| `bundle` | `relationships.bundle.data` | Media type UUID |
| `status` | `attributes.status` | Published |
| `created` | `attributes.created` | |
| `changed` | `attributes.changed` | |
| `langcode` | `attributes.langcode` | |
| `uid` | `relationships.uid.data` | Author |

#### Media Source Fields (Bundle-Specific)

Every media type has exactly one **source field** — the field that holds the actual media asset:

| Media type | Source field | Points to |
|---|---|---|
| `image` | `field_media_image` | `file--file` entity |
| `document` / `file` | `field_media_document` | `file--file` entity |
| `video` (local) | `field_media_video_file` | `file--file` entity |
| `audio` | `field_media_audio_file` | `file--file` entity |
| `remote_video` | `field_media_oembed_video` | Plain URL attribute (string), NOT a file entity |
| `image` (oEmbed) | varies | URL attribute |

**Two-hop extraction for media + file:**

```
GET /jsonapi/media/image/{uuid}?include=field_media_image
```

This returns the media entity with the referenced `file--file` side-loaded in `included`. Alt text and dimensions are in the relationship `meta`:

```json
"relationships": {
  "field_media_image": {
    "data": {
      "type": "file--file",
      "id": "<file-uuid>",
      "meta": {
        "alt": "Alt text here",
        "title": "",
        "width": 1920,
        "height": 1080
      }
    }
  }
}
```

#### Discovering All Media Types

```
GET /jsonapi/media_type/media_type
```

Returns all media type config entities with `drupal_internal__id` = machine name.

#### Managed vs. Unmanaged Files

- **Managed files**: tracked in the `file_managed` database table, have a `file--file` entity, accessible via JSON:API.
- **Unmanaged files**: files on disk not tracked by Drupal (e.g., files uploaded directly to the server, or files in themes/modules). NOT accessible via JSON:API. Must be extracted via direct filesystem or FTP access.

---

## 7. Menus

### Entity Machine Name

`menu_link_content` (user-created menu items)

Note: System-provided menu links (from modules like Views, core paths) are config-based (`menu_link_config`) and are **not content entities**. They do not appear in JSON:API by default.

### JSON:API Endpoint (User-Created Links Only)

```
GET /jsonapi/menu_link_content/menu_link_content
GET /jsonapi/menu_link_content/menu_link_content/{uuid}
```

Type: `menu_link_content--menu_link_content`

### menu_link_content Fields

| Field | JSON:API location | Notes |
|---|---|---|
| `id` (internal) | `attributes.drupal_internal__id` | Integer |
| `uuid` | `id` | |
| `title` | `attributes.title` | Display label |
| `menu_name` | `attributes.menu_name` | Machine name of the menu (e.g. `main`, `footer`) |
| `link` | `attributes.link` | `{ "uri": "internal:/node/42", "title": "", "options": {} }` |
| `description` | `attributes.description` | Tooltip / description |
| `enabled` | `attributes.enabled` | `true` = visible |
| `expanded` | `attributes.expanded` | Expand children by default |
| `weight` | `attributes.weight` | Integer ordering within siblings |
| `langcode` | `attributes.langcode` | |
| `parent` | `attributes.parent` | Plugin ID of parent link, e.g. `menu_link_content:abc123-uuid` or empty string for root |

### Filtering by Menu

```
GET /jsonapi/menu_link_content/menu_link_content?filter[menu_name]=main
```

### Reconstructing Hierarchy

The `parent` attribute contains the plugin ID, not a UUID. For `menu_link_content` items, the format is `menu_link_content:{uuid}`. Parse the UUID out of this string to match against other items' `id` field.

Root-level items have `parent` = `""` (empty string).

Sort by `weight` within the same `parent` to get the correct display order.

### Drupal 10.1+ Linkset Endpoint

Drupal 10.1 introduced a built-in endpoint that returns the full menu tree including system links:

```
GET /system/menu/{menu_name}/linkset
```

Returns an RFC 9264 Linkset JSON response with all menu items in hierarchical order. This is simpler for tree reconstruction than the JSON:API `menu_link_content` endpoint.

### Available Menus

Common system menus: `main`, `footer`, `admin`, `account`, `tools`. Custom menus have user-defined machine names. To list all menus (as config entities):

```
GET /jsonapi/menu/menu
```

---

## 8. Blocks and Paragraphs

### 8a. Custom Blocks (block_content)

#### Entity Machine Name: `block_content`

Custom blocks are reusable content blocks created via Structure > Block Layout > Custom block library.

#### JSON:API Endpoint

```
GET /jsonapi/block_content/{block_type_bundle}
GET /jsonapi/block_content/{block_type_bundle}/{uuid}
```

Example: `/jsonapi/block_content/basic`

Type: `block_content--basic`

#### block_content Base Fields

| Field | JSON:API location | Notes |
|---|---|---|
| `id` | `attributes.drupal_internal__id` | Integer |
| `uuid` | `id` | |
| `info` | `attributes.info` | Block admin label/description |
| `type` (bundle) | `relationships.type.data` | Block type UUID |
| `status` | `attributes.status` | Published |
| `reusable` | `attributes.reusable` | `true` = reusable block (D8.7+) |
| `langcode` | `attributes.langcode` | |
| `body` | `attributes.body` | Standard text_with_summary if present |

Custom fields on block types follow the same `field_{machine_name}` convention.

**Migration note:** Block placement (which page/region a block appears in) is stored in `block` config entities, not in `block_content`. Placement is NOT exposed via JSON:API. Extract via `config/sync/block.block.*.yml` files.

### 8b. Paragraphs (paragraphs module — contributed)

Paragraphs is the most widely used Drupal contributed module for structured content. Not in core.

#### Entity Machine Name: `paragraph`

#### JSON:API Endpoint

```
GET /jsonapi/paragraph/{paragraph_type}
GET /jsonapi/paragraph/{paragraph_type}/{uuid}
```

Examples: `/jsonapi/paragraph/text_block`, `/jsonapi/paragraph/image_with_caption`

Type: `paragraph--text_block`

#### Paragraph Base Fields

| Field | JSON:API location | Notes |
|---|---|---|
| `id` | `attributes.drupal_internal__id` | Integer |
| `uuid` | `id` | |
| `type` | `relationships.paragraph_type.data` | Paragraph type reference |
| `status` | `attributes.status` | |
| `langcode` | `attributes.langcode` | |
| `parent_id` | `attributes.drupal_internal__parent_id` | Parent entity integer ID |
| `parent_type` | `attributes.parent_type` | Entity type of parent, e.g. `node` |
| `parent_field_name` | `attributes.parent_field_name` | Field name on parent, e.g. `field_sections` |
| `behavior_settings` | `attributes.behavior_settings` | Serialized behavior plugin data |

Custom fields on each paragraph type follow standard `field_{machine_name}` convention.

#### Extracting Paragraphs via Node

The recommended extraction approach is top-down from the node:

```
GET /jsonapi/node/article/{uuid}?include=field_sections,field_sections.field_image
```

This side-loads paragraph entities and any nested media in a single request.

#### Paragraphs Access Control Gotcha

Paragraphs use `ParagraphAccessControlHandler`. Direct `POST` to a paragraph endpoint via JSON:API returns 403 because create access only allows the `html` format. For extraction (GET), this is not an issue. For migration import into a Drupal target, paragraphs must be created as nested data under the parent node.

#### Nested Paragraphs

Paragraphs can contain other paragraph reference fields (nested paragraphs). This requires recursive `?include=` chains:

```
?include=field_sections,field_sections.field_sub_sections,field_sections.field_sub_sections.field_image
```

#### Discovering All Paragraph Types

```
GET /jsonapi/paragraphs_type/paragraphs_type
```

---

## 9. Multilingual / Translations

### Modules Involved

| Module | Role |
|---|---|
| `language` | Defines site languages |
| `content_translation` | Enables translation of content entities |
| `config_translation` | Enables translation of configuration |
| `locale` | Interface translation |

### How Drupal Stores Translations

Translations are stored as separate rows in the entity data tables. Each translation is identified by `(entity_id, langcode)`. The `content_translation` module adds these fields to every translatable entity:

| Field | Notes |
|---|---|
| `langcode` | Language code of this translation (`en`, `fr`, `de`, etc.) |
| `default_langcode` | `true` on the default language version |
| `content_translation_source` | The language this was translated from |
| `content_translation_outdated` | `true` if the source has changed since this translation |
| `content_translation_uid` | User who created this translation |
| `content_translation_created` | When this translation was created |
| `content_translation_status` | Published state of this translation |

### Fetching Translations via JSON:API

JSON:API in Drupal core uses **language negotiation** to serve translations. It does NOT natively expose all translations of a resource in a single request.

**Method 1 — Language prefix URL:**
```
GET /fr/jsonapi/node/article/{uuid}
```
Returns the French translation if it exists, falls back to default language if not.

**Method 2 — Content-Language request header:**
```
GET /jsonapi/node/article/{uuid}
Content-Language: fr
```
Same effect as the language prefix approach.

**Method 3 — Loop over languages:**
For full migration, fetch each entity once per configured language:
```
GET /{langcode}/jsonapi/node/article
```

**Important limitations:**
- JSON:API does NOT return all translations in a single request.
- JSON:API does NOT support DELETE of a single translation (only the whole entity).
- The `langcode` attribute in the response tells you which language you received.
- If a translation does not exist, Drupal returns the fallback language version. You must detect this by checking `attributes.langcode` and `attributes.default_langcode` on the response.

### Detecting Available Languages

```
GET /jsonapi/configurable_language/configurable_language
```

Returns all configured languages with `drupal_internal__id` = language code (`en`, `fr`, etc.).

### Language Field Per Entity

Every translatable entity has `langcode` as a base field. Untranslated fields (fields not enabled for translation in `content_translation` config) share the same value across all translation rows in the database.

### Migration Extraction Strategy for Multilingual Content

1. Fetch all configured site languages from `/jsonapi/configurable_language/configurable_language`.
2. For each entity type, loop pages using the default language.
3. For each entity UUID, request each non-default language via `/{langcode}/jsonapi/{type}/{bundle}/{uuid}`.
4. Check `attributes.default_langcode` — if `true` on a non-default language request, the translation does not exist (fallback was served). Skip it.
5. Map translation fields separately per language.

---

## 10. Pagination, Filtering, and Bulk Extraction Patterns

### Pagination

Drupal JSON:API uses **offset pagination** by default:

```
GET /jsonapi/node/article?page[limit]=50&page[offset]=0
```

- Default `page[limit]` = 50. Maximum is configurable (default max: 50 in core, can be raised via `jsonapi.settings`).
- `meta.count` in the response gives the total record count.
- `links.next` provides the pre-built URL for the next page.
- Iterate until `links.next` is absent.

### Filtering

```
GET /jsonapi/node/article?filter[status]=1
GET /jsonapi/node/article?filter[langcode]=en
GET /jsonapi/node/article?filter[changed][condition][path]=changed&filter[changed][condition][operator]=%3E&filter[changed][condition][value]=1700000000
```

Filter operators: `=`, `<>`, `>`, `>=`, `<`, `<=`, `STARTS_WITH`, `CONTAINS`, `ENDS_WITH`, `IN`, `NOT IN`, `BETWEEN`, `NOT BETWEEN`, `IS NULL`, `IS NOT NULL`.

Filter groups (AND/OR):
```
?filter[group-1][group][conjunction]=OR
&filter[cond-a][condition][path]=title&filter[cond-a][condition][operator]=STARTS_WITH&filter[cond-a][condition][value]=Hello&filter[cond-a][condition][memberOf]=group-1
&filter[cond-b][condition][path]=title&filter[cond-b][condition][operator]=STARTS_WITH&filter[cond-b][condition][value]=World&filter[cond-b][condition][memberOf]=group-1
```

### Sorting

```
GET /jsonapi/node/article?sort=created           # ascending
GET /jsonapi/node/article?sort=-changed          # descending (minus prefix)
GET /jsonapi/node/article?sort=created,-changed  # multi-field
```

### Include (Side-Loading Related Entities)

```
GET /jsonapi/node/article?include=field_image,field_tags,uid
GET /jsonapi/node/article?include=field_sections,field_sections.field_media,field_sections.field_media.field_media_image
```

Side-loaded entities appear in `included[]`. Match them to relationship `data.id` fields.

**Include depth limitation:** Drupal limits include depth (default: 3 levels). Very deep include chains may be rejected with a 400 error.

### Sparse Fieldsets

Reduce payload for large extractions:

```
GET /jsonapi/node/article?fields[node--article]=title,body,field_tags&fields[taxonomy_term--tags]=name
```

Only the listed attributes/relationships are returned. Useful when extracting metadata-only passes.

### Recommended Bulk Extraction Order

For a full migration extraction:

1. `GET /jsonapi/configurable_language/configurable_language` — languages
2. `GET /jsonapi/node_type/node_type` — content type inventory
3. `GET /jsonapi/field_config/field_config?filter[entity_type]=node` — field definitions per type
4. `GET /jsonapi/taxonomy_vocabulary/taxonomy_vocabulary` — vocabulary inventory
5. `GET /jsonapi/taxonomy_term/{vocab}` (paginated, all vocabs) — all terms
6. `GET /jsonapi/media_type/media_type` — media type inventory
7. `GET /jsonapi/file/file` (paginated) — all files
8. `GET /jsonapi/media/{type}?include=field_media_image` (paginated, per type) — all media
9. `GET /jsonapi/user/user` (paginated, authenticated) — all users
10. `GET /jsonapi/node/{type}?include=...` (paginated, per content type, per language) — all nodes
11. `GET /jsonapi/block_content/{type}` (paginated, per type) — all custom blocks
12. `GET /jsonapi/menu_link_content/menu_link_content` (paginated) — menu links
13. `GET /system/menu/{name}/linkset` (per menu, D10.1+) — menu trees

---

## 11. Migration Gotchas Summary

### Entity References Return UUIDs, Not IDs

JSON:API relationships use UUIDs as identifiers. The internal integer IDs (`nid`, `tid`, `fid`, etc.) are exposed as `drupal_internal__{field}` attributes. Build your migration ID map around UUIDs, not integer IDs.

### Image Alt Text Lives on the Field, Not the File

Alt text and dimensions are in the relationship `meta` block on the referencing entity, not on the `file--file` entity itself. Side-loading the file entity alone loses the alt text.

### Media Requires Two Hops from Node to File

`node → (relationships) → media entity → (relationships) → file entity`. Use `?include=field_image.field_media_image` to resolve in one request.

### Paragraphs Are Not Ordered by Default

The order of paragraphs within a field is defined by the `delta` (array index) in the relationship `data` array on the parent node, not by any field on the paragraph itself. The order in `relationships.field_sections.data[]` IS the display order.

### Taxonomy Root Uses "virtual" Sentinel

Top-level terms have `parent.data[0].id = "virtual"`. This is not a real UUID and must be treated as NULL/root in your migration map.

### JSON:API Does Not Expose Config Entities Uniformly

Some config entities (roles, vocabularies, content types, menu definitions) are accessible via JSON:API but are read-only. Permission assignments, field storage config, and display modes are best extracted from Drupal's configuration export (`config/sync/*.yml`) or via Drush, not via JSON:API.

### Private Files Require Authentication

`private://` URIs serve through Drupal's access control. The JSON:API response includes a `uri.url` pointing to `/system/files/...`. Downloading these requires an authenticated HTTP session, not just the JSON:API token.

### Translations Are Not Bundled Per Resource

Each language version is a separate API call. Detect missing translations by comparing `attributes.langcode` against the requested language. A response with `default_langcode: true` on a non-default language request means no translation exists — do not import it as a translation.

### Link Field Internal URIs

The `link` field type stores internal links as `internal:/node/42` or `entity:node/42` (using internal integer IDs). These must be re-resolved post-migration using the UUID→new-ID map.

### User Email Is Not Publicly Accessible

`attributes.mail` is null for anonymous requests. All user extraction must be authenticated. Even authenticated non-admin users can only see their own email. Use an administrator account for user extraction.

### Roles on Users Require "View own account details" Permission

The `relationships.roles` field on a user is only populated if the requesting user has appropriate permissions. Always extract users with an admin account.

### File Status: Temporary vs. Permanent

Files with `status: false` are temporary orphans scheduled for cleanup. Only migrate files with `status: true` (permanent). Filter: `?filter[status]=1`.

### Revision Support

JSON:API exposes the current revision by default. To access revision history, the `jsonapi_extras` module or a custom route is needed. Core JSON:API does not enumerate all revisions of an entity.

### Paragraphs Access via JSON:API

The `paragraph` entity type IS exposed via JSON:API for GET requests. Direct POST/PATCH for standalone paragraph creation returns 403 (relevant only if migrating INTO Drupal, not extracting from it).

### page[limit] Maximum

The default maximum for `page[limit]` is 50 items per request. This can be changed site-wide in `jsonapi.settings.yml` (`read_only: false` must also be set for write operations). For extraction, plan pagination loops accordingly.

### Entrypoint Discovery

The JSON:API entrypoint at `/jsonapi` (GET with no path) returns a JSON document listing all available resource types and their links. Use this to discover custom entity types, contrib module entities (paragraphs, etc.), and verify which bundles are exposed before beginning extraction.

---

## Sources

- [JSON:API module overview — Drupal.org](https://www.drupal.org/docs/core-modules-and-themes/core-modules/jsonapi-module)
- [API Overview — JSON:API module — Drupal.org](https://www.drupal.org/docs/core-modules-and-themes/core-modules/jsonapi-module/api-overview)
- [Fetching resources (GET) — JSON:API module — Drupal.org](https://www.drupal.org/docs/core-modules-and-themes/core-modules/jsonapi-module/fetching-resources-get)
- [Filtering — JSON:API module — Drupal.org](https://www.drupal.org/docs/core-modules-and-themes/core-modules/jsonapi-module/filtering)
- [Pagination — JSON:API module — Drupal.org](https://www.drupal.org/docs/core-modules-and-themes/core-modules/jsonapi-module/pagination)
- [Translations — JSON:API module — Drupal.org](https://www.drupal.org/docs/core-modules-and-themes/core-modules/jsonapi-module/translations)
- [Term entity type's parent field is now a standard Entity Reference field — Drupal.org](https://www.drupal.org/node/2936675)
- [Decoupled Menus in Drupal 10.1 — ImageX Media](https://imagexmedia.com/blog/decoupled-menus-drupal-10-1)
- [JSON:API Menu Items module — Drupal.org](https://www.drupal.org/project/jsonapi_menu_items)
- [JSON API no longer adds a custom "url" field to File entities — Drupal.org](https://www.drupal.org/node/2982209)
- [Fix normalization of File entities — Drupal.org issue](https://www.drupal.org/project/drupal/issues/2825487)
- [Allow creation of paragraphs through JSON:API — Drupal.org issue](https://www.drupal.org/project/paragraphs/issues/3047678)
- [Content Translation module overview — Drupal.org](https://www.drupal.org/docs/8/core/modules/content-translation/overview)
- [Block content reusable field — Drupal.org](https://www.drupal.org/project/jsonapi/issues/2986383)
- [User roles in JSON:API — Drupal.org issue](https://www.drupal.org/project/drupal/issues/3031391)
- [JSON:API entrypoint meta.links.me — Drupal.org](https://www.drupal.org/node/2984034)
