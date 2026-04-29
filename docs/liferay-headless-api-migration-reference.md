# Liferay DXP 2026.Q1 LTS — Headless API Migration Reference

> **Workspace:** `dxp-2026.q1.1-lts`  
> **Base URL:** `http://localhost:8080`  
> **Authentication:** HTTP Basic — `Authorization: Basic dGVzdEBsaWZlcmF5LmNvbTp0ZXN0`  
> (encodes `test@liferay.com:test`; replace with your credentials)

---

## Table of Contents

1. [Authentication Overview](#1-authentication-overview)
2. [Web Content — Headless Delivery API](#2-web-content--headless-delivery-api)
3. [Documents & Media — Headless Delivery API](#3-documents--media--headless-delivery-api)
4. [Taxonomy — Vocabularies & Categories](#4-taxonomy--vocabularies--categories)
5. [Users — Headless Admin User API](#5-users--headless-admin-user-api)
6. [Navigation Menus — Headless Delivery API](#6-navigation-menus--headless-delivery-api)
7. [Liferay Objects — Object Admin REST API](#7-liferay-objects--object-admin-rest-api)
8. [Batch Engine API](#8-batch-engine-api)
9. [Common Query Parameters & Conventions](#9-common-query-parameters--conventions)
10. [OpenAPI Spec URLs](#10-openapi-spec-urls)

---

## 1. Authentication Overview

All headless APIs accept **HTTP Basic Auth** and **OAuth 2.0 Bearer tokens**.

```
Authorization: Basic <base64(email:password)>
# or
Authorization: Bearer <access_token>
```

For migration scripts using service-account-level access, use Basic Auth. For deployed Client Extensions making API calls on behalf of users, use OAuth 2.0 with the `oAuthApplicationHeadlessServer` type.

**Content-Type** for JSON requests: `application/json`  
**Content-Type** for multipart (file upload): `multipart/form-data`

---

## 2. Web Content — Headless Delivery API

**Base path:** `/o/headless-delivery/v1.0`

Web Content (Journal Articles) maps to the **StructuredContent** resource. Content structure definitions (DDM Structures) map to the **ContentStructure** resource (read-only via this API — see limitations below).

### 2.1 Content Structures (DDM Structures)

> **Important limitation:** The Headless Delivery API exposes ContentStructure as **read-only**. You cannot create or update DDM Structures via this API. To create structures programmatically during migration, use the **Batch Engine API** with the `com.liferay.dynamic.data.mapping.model.DDMStructure` class name, or use the **Object Admin REST API** to create equivalent Liferay Objects instead.

**Read endpoints (useful to discover existing structure IDs):**

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/sites/{siteId}/content-structures` | List all structures for a site |
| GET | `/content-structures/{contentStructureId}` | Get a single structure |

**ContentStructure fields (reference):**

| Field | Type | Notes |
|-------|------|-------|
| `id` | Long | Read-only |
| `name` | String | Structure name |
| `description` | String | |
| `description_i18n` | Map\<String, String\> | Localized descriptions |
| `contentStructureFields` | ContentStructureField[] | Field definitions |
| `availableLanguages` | String[] | Read-only |

### 2.2 Structured Content (Web Content Articles)

#### Create article under a site

```
POST /o/headless-delivery/v1.0/sites/{siteId}/structured-contents
Content-Type: application/json
Authorization: Basic <token>
```

#### Create article inside a folder

```
POST /o/headless-delivery/v1.0/structured-content-folders/{folderId}/structured-contents
```

#### Upsert by external reference code

```
PUT /o/headless-delivery/v1.0/sites/{siteId}/structured-contents/by-external-reference-code/{externalReferenceCode}
```

#### Request body

```json
{
  "externalReferenceCode": "drupal-node-1234",
  "title": "My Article Title",
  "description": "Article description",
  "contentStructureId": 12345,
  "friendlyUrlPath": "my-article-title",
  "datePublished": "2024-01-15T10:00:00Z",
  "keywords": ["tag1", "tag2"],
  "taxonomyCategoryIds": [67890, 67891],
  "structuredContentFolderId": 0,
  "contentFields": [
    {
      "name": "content",
      "contentFieldValue": {
        "data": "<p>HTML content here</p>"
      }
    },
    {
      "name": "summary",
      "contentFieldValue": {
        "data": "Plain text summary"
      }
    },
    {
      "name": "image",
      "contentFieldValue": {
        "image": {
          "id": 99999
        }
      }
    }
  ]
}
```

#### StructuredContent key fields

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `title` | String | Yes | Article title |
| `contentStructureId` | Long | Yes | DDM Structure ID — use GET to discover |
| `contentFields` | ContentField[] | Yes | Array of field values |
| `externalReferenceCode` | String | Recommended | Set to Drupal node ID for idempotent upserts |
| `datePublished` | Date (ISO 8601) | No | Defaults to now |
| `description` | String | No | |
| `friendlyUrlPath` | String | No | Auto-generated from title if omitted |
| `taxonomyCategoryIds` | Long[] | No | Assign taxonomy categories |
| `keywords` | String[] | No | Tags |
| `siteId` | Long | No | Inferred from path parameter |
| `structuredContentFolderId` | Long | No | 0 = root |

#### ContentField structure

```json
{
  "name": "fieldInternalName",
  "contentFieldValue": {
    "data": "plain text or HTML string",
    "document": { "id": 12345 },
    "image":    { "id": 12345 },
    "link":     "/web/guest/page-path",
    "structuredContentLink": { "id": 12345 }
  }
}
```

#### Structured Content Folders

```
POST /o/headless-delivery/v1.0/sites/{siteId}/structured-content-folders
```

```json
{
  "name": "Folder Name",
  "description": "Optional description",
  "externalReferenceCode": "drupal-vocab-folder-1"
}
```

---

## 3. Documents & Media — Headless Delivery API

**Base path:** `/o/headless-delivery/v1.0`

Documents use `multipart/form-data`. The binary file is sent as a form part; the metadata JSON is sent as a separate form part.

### 3.1 Create Document Folder

```
POST /o/headless-delivery/v1.0/sites/{siteId}/document-folders
Content-Type: application/json
```

Nested folders:

```
POST /o/headless-delivery/v1.0/document-folders/{parentDocumentFolderId}/document-folders
```

```json
{
  "name": "Images",
  "description": "Imported from Drupal",
  "externalReferenceCode": "drupal-media-folder-1"
}
```

### 3.2 Upload a Document

```
POST /o/headless-delivery/v1.0/sites/{siteId}/documents
Content-Type: multipart/form-data
```

Upload into a folder:

```
POST /o/headless-delivery/v1.0/document-folders/{documentFolderId}/documents
```

**Multipart body parts:**

| Part name | Content-Type | Description |
|-----------|-------------|-------------|
| `file` | (file's MIME type) | The binary file data |
| `document` | `application/json` | Document metadata JSON |

**Document metadata JSON:**

```json
{
  "title": "hero-image.jpg",
  "description": "Hero image for homepage",
  "externalReferenceCode": "drupal-file-uuid-abc123",
  "fileName": "hero-image.jpg",
  "keywords": ["hero", "homepage"],
  "taxonomyCategoryIds": [67890],
  "documentFolderId": 11111,
  "viewableBy": "Anyone"
}
```

**Example curl:**

```bash
curl -u test@liferay.com:test \
  -X POST "http://localhost:8080/o/headless-delivery/v1.0/sites/{siteId}/documents" \
  -F "file=@/path/to/file.jpg;type=image/jpeg" \
  -F 'document={"title":"hero-image.jpg","externalReferenceCode":"drupal-file-abc"};type=application/json'
```

#### Document key fields

| Field | Type | Notes |
|-------|------|-------|
| `title` | String | Display title |
| `fileName` | String | Actual filename with extension |
| `description` | String | |
| `externalReferenceCode` | String | Set to Drupal file UUID for idempotency |
| `documentFolderId` | Long | 0 or omit = root |
| `taxonomyCategoryIds` | Long[] | |
| `keywords` | String[] | |
| `viewableBy` | Enum | `Anyone`, `Members`, `Owner` |
| `encodingFormat` | String | MIME type (read-only after upload) |
| `sizeInBytes` | Long | Read-only |

### 3.3 Upsert Document by External Reference Code

```
PUT /o/headless-delivery/v1.0/sites/{siteId}/documents/by-external-reference-code/{externalReferenceCode}
Content-Type: multipart/form-data
```

---

## 4. Taxonomy — Vocabularies & Categories

**Base path:** `/o/headless-admin-taxonomy/v1.0`

### 4.1 Create Taxonomy Vocabulary

```
POST /o/headless-admin-taxonomy/v1.0/sites/{siteId}/taxonomy-vocabularies
Content-Type: application/json
```

```json
{
  "name": "Content Type",
  "description": "Drupal content type taxonomy",
  "externalReferenceCode": "drupal-vocab-content-type",
  "multiValued": true,
  "viewableBy": "Anyone"
}
```

**Upsert by external reference code:**

```
PUT /o/headless-admin-taxonomy/v1.0/sites/{siteId}/taxonomy-vocabularies/by-external-reference-code/{externalReferenceCode}
```

#### TaxonomyVocabulary key fields

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `name` | String | Yes | Vocabulary name |
| `externalReferenceCode` | String | Recommended | For idempotent upserts |
| `description` | String | No | |
| `multiValued` | Boolean | No | Allow multiple categories per asset |
| `viewableBy` | Enum | No | `Anyone`, `Members`, `Owner` |
| `name_i18n` | Map\<String, String\> | No | e.g. `{"en_US": "Content Type"}` |

### 4.2 Create Taxonomy Category

```
POST /o/headless-admin-taxonomy/v1.0/taxonomy-vocabularies/{taxonomyVocabularyId}/taxonomy-categories
Content-Type: application/json
```

**Create child/nested category under a parent category:**

```
POST /o/headless-admin-taxonomy/v1.0/taxonomy-categories/{parentTaxonomyCategoryId}/taxonomy-categories
```

```json
{
  "name": "News",
  "description": "News articles",
  "externalReferenceCode": "drupal-term-42",
  "taxonomyVocabularyId": 12345
}
```

**Upsert:**

```
PUT /o/headless-admin-taxonomy/v1.0/taxonomy-vocabularies/{taxonomyVocabularyId}/taxonomy-categories/by-external-reference-code/{externalReferenceCode}
```

#### TaxonomyCategory key fields

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `name` | String | Yes | Category name |
| `externalReferenceCode` | String | Recommended | Map to Drupal term ID |
| `description` | String | No | |
| `parentTaxonomyCategory` | Object | No | `{"id": parentId}` for hierarchy |
| `taxonomyVocabularyId` | Long | No | Inferred from path |
| `name_i18n` | Map\<String, String\> | No | |

**Hierarchy pattern for Drupal term trees:**

```
1. Create root category → note returned ID
2. Create child: POST to /taxonomy-categories/{rootId}/taxonomy-categories
3. Create grandchild: POST to /taxonomy-categories/{childId}/taxonomy-categories
```

---

## 5. Users — Headless Admin User API

**Base path:** `/o/headless-admin-user/v1.0`

### 5.1 Create User Account

```
POST /o/headless-admin-user/v1.0/user-accounts
Content-Type: application/json
```

> **Note:** The API has an optional CAPTCHA challenge. When called server-side with Basic Auth, CAPTCHA is not enforced.

```json
{
  "givenName": "Jane",
  "familyName": "Doe",
  "emailAddress": "jane.doe@example.com",
  "alternateName": "jdoe",
  "password": "ChangeMe1!",
  "externalReferenceCode": "drupal-uid-101",
  "jobTitle": "Content Editor",
  "languageId": "en_US",
  "birthDate": "1990-01-15T00:00:00Z"
}
```

**Upsert:**

```
PUT /o/headless-admin-user/v1.0/user-accounts/by-external-reference-code/{externalReferenceCode}
```

#### UserAccount key fields

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `givenName` | String | Yes | First name |
| `familyName` | String | Yes | Last name |
| `emailAddress` | String | Yes | Must be unique |
| `password` | String | Yes (on create) | Plaintext; Liferay hashes it |
| `alternateName` | String | No | Screen name / username |
| `externalReferenceCode` | String | Recommended | Set to Drupal UID |
| `jobTitle` | String | No | |
| `languageId` | String | No | e.g. `en_US` |
| `birthDate` | Date (ISO 8601) | No | |

### 5.2 Add User to Account

```
POST /o/headless-admin-user/v1.0/accounts/{accountId}/user-accounts
```

### 5.3 Role Assignment

Role assignment is not directly supported via the Headless Admin User API. Assign roles after creation via:

- **Control Panel → Users → Roles** (UI)
- **Headless Admin User** `GET /user-accounts/{id}/roles` (read)
- Or use the **Batch Engine** to import `com.liferay.portal.kernel.model.UserGroupRole`

---

## 6. Navigation Menus — Headless Delivery API

**Base path:** `/o/headless-delivery/v1.0`

### 6.1 Create Navigation Menu

```
POST /o/headless-delivery/v1.0/sites/{siteId}/navigation-menus
Content-Type: application/json
```

```json
{
  "name": "Main Navigation",
  "externalReferenceCode": "drupal-menu-main",
  "navigationType": "primary",
  "navigationMenuItems": [
    {
      "name": "Home",
      "externalReferenceCode": "drupal-menu-item-1"
    },
    {
      "name": "About",
      "externalReferenceCode": "drupal-menu-item-2"
    }
  ]
}
```

#### NavigationMenu key fields

| Field | Type | Notes |
|-------|------|-------|
| `name` | String | Required |
| `externalReferenceCode` | String | For idempotent upserts |
| `navigationType` | String | `primary`, `secondary`, `social` |
| `navigationMenuItems` | NavigationMenuItem[] | Menu items array |

#### NavigationMenuItem key fields

| Field | Type | Notes |
|-------|------|-------|
| `name` | String | Display label |
| `externalReferenceCode` | String | |
| `name_i18n` | Map\<String, String\> | Localized labels |

> **Limitation:** Navigation menu item link types (URL, page, structured content) require additional configuration via the UI after import, or via the Site API. Complex menu hierarchies (nested items) should be verified after import.

---

## 7. Liferay Objects — Object Admin REST API

**Base path:** `/o/object-admin/v1.0`

Use this API to create custom Object definitions (equivalent to custom entity types) and then create Object Entries via the dynamically-generated Object REST APIs.

### 7.1 Create Object Definition

```
POST /o/object-admin/v1.0/object-definitions
Content-Type: application/json
```

```json
{
  "name": "DrupalEvent",
  "label": {
    "en_US": "Drupal Event"
  },
  "pluralLabel": {
    "en_US": "Drupal Events"
  },
  "scope": "site",
  "defaultLanguageId": "en_US",
  "active": true,
  "enableCategorization": true,
  "enableComments": false,
  "externalReferenceCode": "drupal-event-object",
  "objectFields": [
    {
      "name": "eventDate",
      "label": { "en_US": "Event Date" },
      "businessType": "DateTime",
      "DBType": "DateTime",
      "required": false,
      "indexed": true,
      "indexedAsKeyword": false,
      "objectFieldSettings": [
        { "name": "timeStorage", "value": "convertToUTC" }
      ]
    },
    {
      "name": "location",
      "label": { "en_US": "Location" },
      "businessType": "Text",
      "DBType": "String",
      "required": false,
      "indexed": true,
      "indexedAsKeyword": true
    },
    {
      "name": "description",
      "label": { "en_US": "Description" },
      "businessType": "RichText",
      "DBType": "Clob",
      "required": false,
      "indexed": false
    }
  ]
}
```

### 7.2 Publish the Object Definition

After creation, publish to make it active:

```
POST /o/object-admin/v1.0/object-definitions/{objectDefinitionId}/publish
```

### 7.3 ObjectDefinition key fields

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `name` | String | Yes | PascalCase, no spaces; becomes class name |
| `label` | Map\<String, String\> | Yes | Localized display name |
| `pluralLabel` | Map\<String, String\> | Yes | |
| `scope` | String | Yes | `site` or `company` |
| `defaultLanguageId` | String | Yes | e.g. `en_US` |
| `active` | Boolean | No | `true` to activate |
| `enableCategorization` | Boolean | No | Allows taxonomy assignment |
| `externalReferenceCode` | String | Recommended | |
| `objectFields` | ObjectField[] | No | Field definitions (can add after) |

### 7.4 ObjectField key fields

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `name` | String | Yes | camelCase |
| `label` | Map\<String, String\> | Yes | |
| `businessType` | String | Yes | See types below |
| `DBType` | String | Yes | Must match businessType |
| `required` | Boolean | No | |
| `indexed` | Boolean | No | Enable search |
| `indexedLanguageId` | String | No | Only valid for `String`/`Clob` DBTypes |
| `objectFieldSettings` | ObjectFieldSetting[] | Conditional | Required for DateTime (`timeStorage`) |

**Common businessType → DBType mappings:**

| businessType | DBType | Notes |
|-------------|--------|-------|
| `Text` | `String` | Short text |
| `LongText` | `Clob` | Long plain text |
| `RichText` | `Clob` | HTML content |
| `Integer` | `Integer` | |
| `LongInteger` | `Long` | |
| `Decimal` | `Double` | |
| `Boolean` | `Boolean` | |
| `Date` | `Date` | Requires `timeStorage` setting |
| `DateTime` | `DateTime` | Requires `timeStorage` setting |
| `Picklist` | `String` | Requires `listTypeDefinitionId` |

### 7.5 Create Object Entries

Once an Object is published, Liferay auto-generates a REST API at:

```
/o/c/{pluralObjectNameLowercase}/v1.0/
```

For the `DrupalEvent` example above (plural: `DrupalEvents`):

```
POST /o/c/drupalevents/
Content-Type: application/json
```

```json
{
  "eventDate": "2024-03-15T09:00:00Z",
  "location": "Portland, OR",
  "description": "<p>Annual Drupal summit</p>",
  "externalReferenceCode": "drupal-event-node-555"
}
```

> **Note:** Discover the exact REST context path from the Object Definition response (`restContextPath` field) or from the OpenAPI spec at `/o/c/{objectname}/openapi.json`.

---

## 8. Batch Engine API

**Base path:** `/o/headless-batch-engine/v1.0`

The Batch Engine is the recommended approach for **bulk migration imports**. It supports asynchronous processing with progress tracking.

### 8.1 How It Works

1. POST a batch import task with a JSON (or CSV) payload
2. Liferay returns an `ImportTask` with `id` and `executeStatus: INITIAL`
3. Poll the task status until `executeStatus` is `COMPLETED` or `FAILED`
4. Check `failedItems` for individual record errors

### 8.2 Supported Entity Classes

Any headless DTO class that implements `EntityModel` is batchable. Key classes for migration:

| Entity | className |
|--------|-----------|
| Web Content Articles | `com.liferay.headless.delivery.dto.v1_0.StructuredContent` |
| Documents | `com.liferay.headless.delivery.dto.v1_0.Document` |
| Document Folders | `com.liferay.headless.delivery.dto.v1_0.DocumentFolder` |
| Taxonomy Vocabularies | `com.liferay.headless.admin.taxonomy.dto.v1_0.TaxonomyVocabulary` |
| Taxonomy Categories | `com.liferay.headless.admin.taxonomy.dto.v1_0.TaxonomyCategory` |
| User Accounts | `com.liferay.headless.admin.user.dto.v1_0.UserAccount` |
| Navigation Menus | `com.liferay.headless.delivery.dto.v1_0.NavigationMenu` |
| Object Definitions | `com.liferay.object.admin.rest.dto.v1_0.ObjectDefinition` |
| DDM Structures | `com.liferay.dynamic.data.mapping.model.DDMStructure` |

### 8.3 Create an Import Task

```
POST /o/headless-batch-engine/v1.0/import-task/{className}
Content-Type: application/json
Authorization: Basic <token>
```

**Query parameters:**

| Parameter | Values | Description |
|-----------|--------|-------------|
| `importStrategy` | `ON_ERROR_CONTINUE`, `ON_ERROR_FAIL` | Behavior on individual record failure |
| `createStrategy` | `INSERT`, `UPSERT` | `UPSERT` matches on `externalReferenceCode` |
| `callbackURL` | URL string | Optional webhook for completion notification |

**Request body — array of entity objects:**

```json
[
  {
    "externalReferenceCode": "drupal-node-1",
    "title": "Article One",
    "contentStructureId": 12345,
    "siteId": 20121,
    "contentFields": [
      {
        "name": "content",
        "contentFieldValue": { "data": "<p>Content one</p>" }
      }
    ]
  },
  {
    "externalReferenceCode": "drupal-node-2",
    "title": "Article Two",
    "contentStructureId": 12345,
    "siteId": 20121,
    "contentFields": [
      {
        "name": "content",
        "contentFieldValue": { "data": "<p>Content two</p>" }
      }
    ]
  }
]
```

**Full example curl:**

```bash
curl -u test@liferay.com:test \
  -X POST \
  "http://localhost:8080/o/headless-batch-engine/v1.0/import-task/com.liferay.headless.delivery.dto.v1_0.StructuredContent?importStrategy=ON_ERROR_CONTINUE&createStrategy=UPSERT" \
  -H "Content-Type: application/json" \
  -d @articles.json
```

### 8.4 Poll Task Status

```
GET /o/headless-batch-engine/v1.0/import-task/{importTaskId}
```

**Response:**

```json
{
  "id": 999,
  "className": "com.liferay.headless.delivery.dto.v1_0.StructuredContent",
  "executeStatus": "COMPLETED",
  "processedItemsCount": 150,
  "totalItemsCount": 150,
  "failedItems": [],
  "startTime": "2024-01-15T10:00:00Z",
  "endTime": "2024-01-15T10:00:45Z"
}
```

**executeStatus values:** `INITIAL`, `STARTED`, `COMPLETED`, `FAILED`

### 8.5 ImportTask key fields

| Field | Type | Notes |
|-------|------|-------|
| `id` | Long | Task ID for polling |
| `className` | String | Entity class being imported |
| `executeStatus` | Enum | `INITIAL`, `STARTED`, `COMPLETED`, `FAILED` |
| `importStrategy` | Enum | `ON_ERROR_CONTINUE`, `ON_ERROR_FAIL` |
| `operation` | Enum | `CREATE`, `UPDATE`, `DELETE` |
| `processedItemsCount` | Integer | |
| `totalItemsCount` | Integer | |
| `failedItems` | FailedItem[] | Details of individual failures |
| `errorMessage` | String | Overall error if task itself failed |

### 8.6 Batch Client Extension (for automated deployment)

For scheduled/automated imports deployed as Client Extensions, use the `batch` type in `client-extension.yaml`:

```yaml
assemble:
  - from: batch
    into: batch

my-migration-batch:
  name: My Migration Batch
  oAuthApplicationHeadlessServer: my-migration-batch-oahs
  type: batch

my-migration-batch-oahs:
  .serviceAddress: localhost:8080
  .serviceScheme: http
  name: My Migration OAuth Application Headless Server
  scopes:
    - Liferay.Headless.Batch.Engine.everything
    - Liferay.Object.Admin.REST.everything
    - Liferay.Headless.Delivery.everything
    - Liferay.Headless.Admin.Taxonomy.everything
    - Liferay.Headless.Admin.User.everything
  type: oAuthApplicationHeadlessServer
```

Place `*.batch-engine-data.json` files in `client-extensions/my-migration-batch/batch/`. They are imported automatically on deployment.

**Batch data file naming convention:**

```
batch/
  001-TaxonomyVocabulary.batch-engine-data.json
  002-TaxonomyCategory.batch-engine-data.json
  003-StructuredContent.batch-engine-data.json
```

**Batch data file format:**

```json
{
  "configuration": {
    "className": "com.liferay.headless.admin.taxonomy.dto.v1_0.TaxonomyVocabulary",
    "createStrategy": "UPSERT",
    "importStrategy": "ON_ERROR_CONTINUE"
  },
  "items": [
    {
      "externalReferenceCode": "vocab-content-type",
      "name": "Content Type",
      "siteKey": "guest"
    }
  ]
}
```

---

## 9. Common Query Parameters & Conventions

### Pagination

```
GET /o/headless-delivery/v1.0/sites/{siteId}/structured-contents?page=1&pageSize=20
```

### Filtering (OData syntax)

```
GET /o/.../structured-contents?filter=title eq 'My Article'
GET /o/.../structured-contents?filter=dateCreated gt 2024-01-01T00:00:00Z
```

### Sorting

```
GET /o/.../structured-contents?sort=datePublished:desc
```

### Field projection

```
GET /o/.../structured-contents?fields=id,title,externalReferenceCode
```

### External Reference Codes (ERC)

Set `externalReferenceCode` on every entity to the Drupal source ID. This enables:
- **Idempotent upserts** using `PUT .../by-external-reference-code/{erc}` — safe to re-run migrations
- **Cross-reference resolution** (e.g., link articles to categories using ERC before IDs are known)
- **Audit trail** back to source system

### Site ID Discovery

```
GET /o/headless-admin-user/v1.0/my-user-account/sites
```

or

```
GET /o/headless-admin-site/v1.0/sites
```

---

## 10. OpenAPI Spec URLs

Interactive API explorers are available at:

| API | OpenAPI JSON | Swagger UI |
|-----|-------------|-----------|
| Headless Delivery | `http://localhost:8080/o/headless-delivery/v1.0/openapi.json` | `http://localhost:8080/o/api?endpoint=/o/headless-delivery/v1.0/openapi.json` |
| Headless Admin Taxonomy | `http://localhost:8080/o/headless-admin-taxonomy/v1.0/openapi.json` | `http://localhost:8080/o/api?endpoint=/o/headless-admin-taxonomy/v1.0/openapi.json` |
| Headless Admin User | `http://localhost:8080/o/headless-admin-user/v1.0/openapi.json` | `http://localhost:8080/o/api?endpoint=/o/headless-admin-user/v1.0/openapi.json` |
| Batch Engine | `http://localhost:8080/o/headless-batch-engine/v1.0/openapi.json` | `http://localhost:8080/o/api?endpoint=/o/headless-batch-engine/v1.0/openapi.json` |
| Object Admin | `http://localhost:8080/o/object-admin/v1.0/openapi.json` | `http://localhost:8080/o/api?endpoint=/o/object-admin/v1.0/openapi.json` |
| Dynamic Object (per Object) | `http://localhost:8080/o/c/{objectname}/openapi.json` | Varies per object |

The portal-level API catalog is at: `http://localhost:8080/o/api`

---

## Known Limitations & Migration Notes

| Area | Limitation |
|------|------------|
| Content Structures | Cannot create DDM Structures via Headless Delivery; use Batch Engine with `com.liferay.dynamic.data.mapping.model.DDMStructure` or create equivalent Liferay Objects |
| Role Assignment | No headless endpoint to assign roles to users; use UI or scripting via Groovy console |
| Navigation Menu items | Link type configuration (URL/page/content) requires UI or additional API calls post-import |
| File upload via Batch | Binary files cannot be uploaded via Batch Engine; use `multipart/form-data` POST per file |
| Object publishing | After creating an Object Definition via API, it must be explicitly published before entries can be created |
| DateTime fields | Always include `objectFieldSettings: [{name: "timeStorage", value: "convertToUTC"}]` — omitting it causes batch import failure |
| `indexedLanguageId` | Only valid on `String` and `Clob` DBTypes — do not set on `Date`/`DateTime` fields |
| CSRF token | Headless APIs called server-side (Basic Auth) do not require CSRF tokens; they are only needed for browser session-based calls |
