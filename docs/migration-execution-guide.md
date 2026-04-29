# Drupal → Liferay DXP Migration: Step-by-Step Execution Guide

> **Tool version:** validated against Liferay DXP `dxp-2026.q1.1-lts`  
> **Audience:** migration engineer with administrator access to both Drupal and Liferay  
> **Estimated time:** 2–8 hours depending on dataset size and number of issues found

---

## Table of Contents

1. [Before You Begin — Questions to Answer First](#1-before-you-begin--questions-to-answer-first)
2. [Phase 0: Pre-Migration Assessment](#2-phase-0-pre-migration-assessment)
3. [Phase 1: Environment Setup](#3-phase-1-environment-setup)
4. [Phase 2: Liferay Preparation](#4-phase-2-liferay-preparation)
5. [Phase 3: Build Your Configuration File](#5-phase-3-build-your-configuration-file)
6. [Phase 4: Dry Run — Validate Before You Commit](#6-phase-4-dry-run--validate-before-you-commit)
7. [Phase 5: Execute the Migration](#7-phase-5-execute-the-migration)
8. [Phase 6: Post-Migration Validation](#8-phase-6-post-migration-validation)
9. [Phase 7: Manual Post-Migration Steps](#9-phase-7-manual-post-migration-steps)
10. [Known Limits of the Current Tool](#10-known-limits-of-the-current-tool)
11. [Troubleshooting Reference](#11-troubleshooting-reference)

---

## 1. Before You Begin — Questions to Answer First

Stop here and answer each question before touching any configuration or running any
command.  The answers directly determine how you configure the tool and what manual
work remains after migration.

### 1.1 About Your Drupal Content

**A. What content types exist, and what is each type's purpose?**

Run this on the Drupal site to list all content types:
```bash
drush ev "foreach (\Drupal\node\Entity\NodeType::loadMultiple() as \$t) { print \$t->id().': '.\$t->label().'\n'; }"
```
or visit `/admin/structure/types`.

For each content type, decide:
- Is it **editorial** (articles, pages, blog posts, news — authors write in a rich editor, content has a public URL)? → Goes to **Web Content / Structured Content**.
- Is it **data-centric** (events, products, job listings, registrations — structured records, may need API access)? → Goes to a **Liferay Object**.

> ⚠️ **Current tool limitation:** In Liferay 2026.Q1, the Batch Engine for custom
> DDM Structures is broken ("This method needs to be implemented").  All editorial
> content is currently migrated using the **pre-installed "Basic Web Content" structure**,
> which has a single `content` (rich text) field.  Custom field metadata from Drupal
> content types (subtitles, teasers, custom fields) is **not automatically migrated**
> to separate Liferay structure fields.  See §10.1 for details.

**B. How many nodes exist per content type?**
```bash
drush ev "foreach (array_keys(\Drupal\node\Entity\NodeType::loadMultiple()) as \$t) { \$c = \Drupal::entityQuery('node')->condition('type',\$t)->count()->execute(); print \$t.': '.\$c.'\n'; }"
```
Keep this number for post-migration validation.

**C. Do you use the Paragraphs module?**

Check with `drush pm:list --status=enabled | grep paragraphs`.

If yes: the tool **cannot automatically migrate Paragraphs to distinct Liferay components**.
All paragraph content is serialized into the single `content` field of Basic Web Content.
Decide before the migration whether this is acceptable or whether you need a custom
Fragments-based approach (manual post-migration work).

**D. Do you have multilingual content?**
```bash
drush language-info
```
The current tool migrates **the default language only**.  If you need additional
languages in Liferay, plan a separate PATCH pass per language after the initial run.

**E. Do you use private files (`private://`)?**

Visit `/admin/config/media/file-system` in Drupal. If Private file system is configured,
private file downloads require an authenticated Drupal session — not just HTTP Basic Auth.
The tool uses Basic Auth and will fail silently on private file downloads.

**F. What custom roles exist in Drupal?**

Visit `/admin/people/roles` or run `drush role:list`.  Map each role to a Liferay
equivalent.  Liferay built-in roles: `Administrator`, `Power User`, `Site Member`, `User`.
Custom roles must be **created manually in Liferay before** the migration starts.

**G. Do your content types use `entity_reference_revisions` (Paragraphs)?**

Visit each content type's field list at `/admin/structure/types/manage/{type}/fields`.
Fields of type `entity_reference_revisions` point to paragraph entities and require
special handling (see §10.1).

---

### 1.2 About Your Target Liferay Instance

**A. Is the "Basic Web Content" structure available?**

All migrated articles and pages will use this pre-installed structure.  Verify:
```bash
curl -s -u "test@liferay.com:yourpassword" \
  "http://your-liferay:8080/o/data-engine/v2.0/data-definitions/by-content-type/journal?pageSize=100" \
  | python -m json.tool | grep -i "basic"
```
You should see an item whose `name` contains `"basic"`.  If not, the structure has been
deleted and must be recreated via Control Panel → Web Content → Structures before
proceeding.

**B. What is your Liferay site ID?**
```bash
curl -s -u "admin@example.com:password" \
  "http://your-liferay:8080/o/headless-admin-user/v1.0/my-user-account/sites" \
  | python -m json.tool
```
Note the `id` of the site you are migrating into.  You will need this in the config file.

**C. Is the target site empty or does it already have content?**

If the site already has vocabulary, users, or content:
- The tool's ERC-based deduplication will skip records that share an ERC with
  an existing Liferay entity.
- Pre-existing records **not** originating from Drupal (e.g. manually created vocabs
  with the same name) will **not** be touched unless they accidentally share an ERC.
- Be aware that the `totalCount` in post-migration validation will include pre-existing
  content, inflating the comparison numbers.

**D. Have the target Liferay roles been pre-created?**

The tool can assign users to roles during migration, but it **cannot create roles**.
Every Drupal role that appears in `user_role_map` must already exist in Liferay before
the user migration phase runs.

---

### 1.3 About Acceptable Data Loss / Transformation

Before starting, confirm with the project stakeholder:

| Question | Your answer |
|---|---|
| Is it acceptable that all content uses Basic Web Content (single rich text field)? | |
| What happens to Drupal `body.summary`? (Currently mapped to a separate `summary` contentField; if the target structure lacks it, it is dropped silently.) | |
| What happens to Paragraphs content? (Currently flattened into the body HTML.) | |
| Are user passwords being reset? (Yes — the tool sets a temporary password; users must set a new one.) | |
| Is revision history required? (No — only the latest published revision is migrated.) | |
| Are private files accessible? (Only if the Drupal Basic Auth user has access.) | |
| Are internal Drupal links (`internal:/node/42`) resolved in content? (No — they are migrated as-is and will be broken until manually corrected.) | |

---

## 2. Phase 0: Pre-Migration Assessment

### Step 2.1 — Count all source entities

Run these commands against the Drupal instance and record the results.  You will need
them for post-migration validation in Phase 6.

```bash
# Taxonomy vocabularies
drush ev "print count(\Drupal\taxonomy\Entity\Vocabulary::loadMultiple()).'\n';"

# Taxonomy terms per vocabulary
drush ev "foreach (array_keys(\Drupal\taxonomy\Entity\Vocabulary::loadMultiple()) as \$v) { \$c = \Drupal::entityQuery('taxonomy_term')->condition('vid',\$v)->count()->execute(); print \$v.': '.\$c.'\n'; }"

# Users (excluding anonymous uid=0)
drush ev "\$c = \Drupal::entityQuery('user')->condition('uid',0,'<>')->count()->execute(); print 'users: '.\$c.'\n';"

# Nodes per content type
drush ev "foreach (array_keys(\Drupal\node\Entity\NodeType::loadMultiple()) as \$t) { \$c = \Drupal::entityQuery('node')->condition('type',\$t)->count()->execute(); print \$t.': '.\$c.'\n'; }"

# Files (permanent only)
drush ev "\$c = \Drupal::entityQuery('file')->condition('status',1)->count()->execute(); print 'files: '.\$c.'\n';"

# Menu links
drush ev "\$c = \Drupal::entityQuery('menu_link_content')->count()->execute(); print 'menu_links: '.\$c.'\n';"
```

Record the output in a spreadsheet.  You will compare these against the Liferay counts
and the migration state DB at the end.

### Step 2.2 — Audit content type fields

For each content type you plan to migrate, note which fields it has and map them to
the Basic Web Content `content` field or decide to drop them.  Pay special attention to:

- Fields of type `text_with_summary` — `body.processed` maps to `content`; `body.summary` is attempted as a separate `summary` field but silently dropped if the structure doesn't have it.
- Fields of type `entity_reference` pointing to taxonomy terms — these become `taxonomyCategoryIds` on the structured content.
- Fields of type `image` / `file` — the binary is uploaded to D&M, but the reference in the article body is not rewritten automatically.
- Fields of type `entity_reference_revisions` (Paragraphs) — content is flattened to HTML in the `content` field.

### Step 2.3 — Review menu structure

Visit `/admin/structure/menu` in Drupal and note:
- Which menus exist and which you want to migrate.
- Which menu items have nested children (the tool preserves hierarchy).
- Whether any menu items link to internal Drupal paths (`/node/42`, `/taxonomy/term/7`) — these will appear broken in Liferay until resolved manually.

---

## 3. Phase 1: Environment Setup

### Step 3.1 — Install Python dependencies

The tool requires Python 3.10 or later.

```bash
# Check Python version
python --version

# Install required dependencies
pip install requests pyyaml

# Install optional dependency for progress bars
pip install tqdm
```

### Step 3.2 — Verify network access

The machine running the tool must be able to reach both Drupal and Liferay.

```bash
# Test Drupal JSON:API access
curl -u "admin:password" \
  "http://your-drupal-site/jsonapi/" \
  -H "Accept: application/vnd.api+json" \
  -o /dev/null -w "%{http_code}\n"
# Expected: 200

# Test Liferay Headless API access
curl -u "admin@liferay.com:password" \
  "http://your-liferay:8080/o/headless-admin-user/v1.0/my-user-account" \
  -o /dev/null -w "%{http_code}\n"
# Expected: 200
```

If either returns a non-200 code, resolve connectivity before proceeding.

### Step 3.3 — Verify Drupal JSON:API is enabled

```bash
curl -u "admin:password" \
  "http://your-drupal-site/jsonapi/node/article" \
  -H "Accept: application/vnd.api+json" \
  -o /dev/null -w "%{http_code}\n"
```

If you get 403 or 404, enable the JSON:API module in Drupal:
```bash
drush en jsonapi -y
```

> **Note:** By default, Drupal's JSON:API is read-only for anonymous users and requires
> authentication to expose fields like `mail` (email address) on user entities.
> The migration credentials must have at minimum the `administrator` role in Drupal,
> or the `access user profiles` permission for user migration to work correctly.

### Step 3.4 — Clone the migration tool

```bash
git clone <repo-url> migration-tools
cd migration-tools
```

---

## 4. Phase 2: Liferay Preparation

Complete these steps in the Liferay Control Panel **before** running the migration.
These cannot be automated by the tool.

### Step 4.1 — Verify the "Basic Web Content" structure exists

1. Go to **Control Panel → Content & Data → Web Content → Structures**.
2. Confirm "Basic Web Content" appears in the list.
3. Click it and verify it has a `content` field (Rich Text type).

If it does not exist, create it manually with at least a `content` field of type Rich Text.
The field reference name (used in API calls) must be `content`.

### Step 4.2 — Create custom roles in Liferay

For any Drupal role that does not map to a Liferay built-in role:

1. Go to **Control Panel → Users → Roles → Add Role**.
2. Create the role with the appropriate name.
3. Assign the necessary permissions.

The built-in mappings that require no action:

| Drupal role | Liferay role (built-in) |
|---|---|
| `administrator` | `Administrator` |
| `editor`, `content_editor`, `reviewer` | `Content Reviewer` |
| `author`, `content_author`, `publisher` | `Power User` |

> ⚠️ **Do this before running the migration.** If a role referenced in `user_role_map`
> does not exist in Liferay when the user migration runs, the role assignment is silently
> dropped and a warning is logged.

### Step 4.3 — Create the target site (if not already exists)

1. Go to **Control Panel → Sites → Sites**.
2. Verify the destination site exists and note its ID (visible in the site URL or via API).
3. The site should be accessible to the administrator account used in the config.

### Step 4.4 — Verify administrator permissions

The Liferay account used by the tool must be able to:
- Create and modify Taxonomy Vocabularies and Categories
- Create User Accounts
- Upload Documents to Documents & Media
- Create Structured Content (Web Content Articles)
- Create and modify Navigation Menus

Test these explicitly if you are using a non-default admin account:
```bash
# Attempt to create a test vocabulary
curl -s -u "admin@liferay.com:password" \
  -X POST "http://your-liferay:8080/o/headless-admin-taxonomy/v1.0/sites/20121/taxonomy-vocabularies" \
  -H "Content-Type: application/json" \
  -d '{"name":"__test_vocab__"}' \
  | python -m json.tool | grep '"id"'

# Clean up
# (note the ID from the above response and delete it)
curl -u "admin@liferay.com:password" \
  -X DELETE "http://your-liferay:8080/o/headless-admin-taxonomy/v1.0/taxonomy-vocabularies/{id}"
```

---

## 5. Phase 3: Build Your Configuration File

### Step 5.1 — Copy the example config

```bash
cp config.example.yaml config.yaml
```

### Step 5.2 — Fill in the minimum required fields

```yaml
# Source
drupal_url: "https://your-drupal-site.example.com"
drupal_user: "admin"
drupal_password: "your-drupal-admin-password"

# Target
liferay_url: "http://your-liferay-host:8080"
liferay_user: "admin@liferay.com"
liferay_password: "your-liferay-admin-password"
liferay_site_id: 20121   # from Step 4.3 above

# Output
output_dir: "migration_output"
```

### Step 5.3 — Configure content type routing

Decide which Drupal content types become **Liferay Objects** (data-centric) vs
**Structured Content** (editorial using Basic Web Content).

```yaml
# List of Drupal bundle machine names that become Liferay Object Definitions.
# Everything NOT in this list becomes a Structured Content (Web Content Article).
object_content_types:
  - event        # if you have an 'event' content type used as a calendar record
  - product      # if you have a 'product' listing
  - job_listing  # etc.
```

> 💡 **Decision guideline:** If authors edit the content in Drupal's body editor
> and readers access it via a public page URL, it is editorial → **leave it out of
> this list**.  If it is a database record (bookable events, product catalog, job
> board) → **add it to the list**.

> ⚠️ Object type migration creates the Object Definition schema in Liferay.  The
> individual Object Entries (actual records) must then be migrated as `node__*`.
> Ensure `object_content_types` and your pipeline `entity_types` list are consistent.

### Step 5.4 — Configure role mapping

Add entries for any Drupal role not covered by the built-in defaults:

```yaml
user_role_map:
  site_manager: "Power User"
  news_author: "Power User"
  legal_reviewer: "Content Reviewer"
  # Add custom roles here. The value must exactly match the role name in Liferay.
```

### Step 5.5 — Configure multilingual (if applicable)

If your Drupal site has translations:

```yaml
# Languages to extract from Drupal in addition to the default language.
# Omit the default language (usually "en") — it is always migrated.
translation_languages:
  - "es"
  - "fr"
```

> ⚠️ Liferay 2026.Q1 multilingual support via the Headless Delivery API is limited.
> The tool will attempt to set `title_i18n` on taxonomy entities.  For content
> (Structured Content), only the default language is migrated in the current implementation.
> Plan a manual PATCH pass for translated content.

### Step 5.6 — Review the full config before proceeding

Read through the complete `config.yaml` and verify every field.  Common mistakes:
- Wrong `liferay_site_id` — content ends up in the wrong site.
- `resume: true` left over from a previous test run — the tool will skip entities.
- Liferay password not updated from the example `"test"`.
- `liferay_strict_si: false` left enabled by mistake — turn this **off** only for
  partial migrations or demos. Production runs always want strict mode (the default).

### Step 5.7 — Provision the Liferay schema via Site Initializer

The data pipeline never creates DDM Structures, Object Definitions, or Picklists at
runtime. It expects them to already exist in Liferay, resolved by ERC. You provision
them once per environment with a generated **Site Initializer Client Extension**.

The full operator walkthrough — including auto-deploy from `migrator run`,
cross-machine handoff via `--zip`, multilingual schemas, picklist
auto-dedup, and troubleshooting — lives in
[`site-initializer-cookbook.md`](site-initializer-cookbook.md). The
canonical three-step summary is:

```bash
# 1) Generate the CE from the live Drupal schema
python -m migrator.cli generate-site-initializer \
    --config config.yaml \
    --output client-extensions/

# 2) Deploy. Either drop into bundles/osgi/client-extensions/ via blade...
cd client-extensions/drupal-schema-<slug> && blade gw deploy
# ...or set liferay_bundles_path in config.yaml and let `migrator run` do
# it (Cookbook Recipe B). Wait for "STARTED drupal-schema-<slug>_1.0.0" in
# bundles/tomcat/logs/catalina.out.

# 3) Pre-flight readiness check — refuses to proceed if any ERC missing
python -m migrator.cli verify-readiness \
    --config config.yaml \
    --site-initializer client-extensions/drupal-schema-<slug>/site-initializer
```

`verify-readiness` exits **0** on success, **1** if ERCs don't resolve
(SI not deployed yet, deploy failed, or the wrong site), and **2** if
Liferay is unreachable. Always run it before `migrator run`.

Skip Step 5.7 entirely on subsequent migration runs unless the Drupal
schema has changed (new content type, new field, new allowed value, new
translation). For the architectural background see
[`site-initializer-architecture.md`](site-initializer-architecture.md).

---

## 6. Phase 4: Dry Run — Validate Before You Commit

A dry run reads from Drupal, runs all transformation logic, but writes **nothing** to
Liferay.  Always run this first and review the output before the real migration.

### Step 6.1 — Execute the dry run

```bash
python -m migrator.cli run --config config.yaml --dry-run --verbose 2>&1 | tee dry_run.log
```

### Step 6.2 — Review the dry run output

After the dry run completes, open the generated HTML report:

```bash
open migration_output/migration_report.html
# or on Windows:
start migration_output/migration_report.html
```

Check for:
- **Failed entities** — review `migration_output/migration_failures.csv` to understand root causes.
- **Warning count** — warnings indicate non-fatal issues (missing optional fields, truncated values, unmapped roles).
- **Source count vs processed count** — if the source count is much higher than what was processed, there may be a connectivity or pagination issue.

### Step 6.3 — Address failures before proceeding

**Common dry run failures:**

| Error | Cause | Fix |
|---|---|---|
| `ValueError: DefaultFieldMapper: unrecognised entity_type` | A content type exists in Drupal that the mapper doesn't know how to handle | It is likely a non-standard entity type (e.g. a custom module type). Add it to `object_content_types` or skip it with `--only`. |
| `KeyError: 'attributes'` | A JSON:API entity has an unexpected structure | This entity type may use a non-standard response format. Check the Drupal JSON:API response manually. |
| `familyName is empty` (would fail in live run) | Drupal user has only a username, no first/last name fields | The tool handles this automatically (copies givenName). No action needed. |
| Taxonomy terms fail to map | Drupal vocab machine name not in manifest | Verify `GET /jsonapi/taxonomy_term/{vocab_name}` returns data on the Drupal site. |

---

## 7. Phase 5: Execute the Migration

Run the phases in order.  Do **not** skip phases or run them out of order — later phases
depend on IDs created in earlier phases.

### Step 7.1 — Phase A: Taxonomy (vocabularies and terms)

```bash
python -m migrator.cli run \
  --config config.yaml \
  --only taxonomy_vocabulary,taxonomy_term \
  --no-progress
```

**Verify before continuing:**

```bash
python -m migrator.cli status --config config.yaml
```

Expected output: all `taxonomy_vocabulary` and `taxonomy_term` rows show 0 failures.
If there are failures, examine `migration_output/migration_failures.csv` and resolve
before proceeding.  Subsequent content migration depends on term IDs being available
in the state database.

**Manual verification (optional but recommended):**

1. Open **Control Panel → Categorization → Vocabulary** in Liferay.
2. Verify all expected vocabularies appear.
3. Click each vocabulary and verify root-level terms are present.
4. For hierarchical taxonomies, click a root term and verify children exist.

---

### Step 7.2 — Phase B: Users

```bash
python -m migrator.cli run \
  --config config.yaml \
  --only user \
  --no-progress
```

**Expected result:** All non-anonymous Drupal users (uid > 0) are created in Liferay.
The Drupal superuser (uid=1, typically `admin`) is migrated but Liferay's own admin
account (`test@liferay.com`) is **not** touched.

**Known behavior:** Each migrated user receives a temporary password of the form
`Migrated@{first-8-chars-of-uuid}`.  Users must be forced to reset passwords.
This tool does not send password reset emails — that step is manual (see Phase 7, §9.2).

**Manual verification:**
1. Go to **Control Panel → Users → User Management**.
2. Search for `editor1@sandbox.local` (or equivalent email from your Drupal site).
3. Verify first name, last name, and email address are correct.
4. Verify role assignments match expectations.

---

### Step 7.3 — Phase C: Files and Media

```bash
python -m migrator.cli run \
  --config config.yaml \
  --only file,media__image,media__document \
  --no-progress
```

> ⚠️ **This is the slowest phase.** Each file requires a separate multipart HTTP
> upload.  Expect roughly 1–5 seconds per file depending on file size and network
> speed.  For large sites (>1,000 files) consider running this phase overnight with
> logging redirected to a file:
> ```bash
> python -m migrator.cli run --config config.yaml --only file,media__image,media__document \
>   --no-progress 2> file_migration.log
> ```

**Known limitation:** Private files (Drupal `private://` URI scheme) will fail to
download unless the Drupal admin account has access to private files via HTTP Basic Auth.
If private file downloads fail, the corresponding Document entry is created in Liferay
but with no file attached.  These failures are logged in `migration_failures.csv`.

---

### Step 7.4 — Phase D: Content nodes

Run all content types you identified as editorial (not in `object_content_types`):

```bash
python -m migrator.cli run \
  --config config.yaml \
  --only node__article,node__page \
  --no-progress
```

Replace `node__article,node__page` with the actual content type machine names in your
Drupal site (using double-underscore as separator, e.g. `node__blog_post`, `node__news`).

> ⚠️ **Important:** All content is migrated using the **"Basic Web Content" structure**
> which has a single `content` (Rich Text) field.  The Drupal `body.processed` HTML
> is mapped to this field.  Custom fields (`field_subtitle`, `field_teaser`, etc.)
> are **not** migrated to separate structure fields — they are silently dropped unless
> the field is named `body` or `summary`.

**What actually gets migrated per node:**

| Drupal field | Liferay destination |
|---|---|
| `title` | `title` on the Structured Content |
| `body.processed` | `contentFields[content]` (Rich Text HTML) |
| `body.summary` | `contentFields[summary]` if the structure has a `summary` field |
| Taxonomy term references | `taxonomyCategoryIds[]` (categories assigned to the article) |
| `path.alias` | `friendlyUrlPath` (with leading `/` stripped) |
| `status` (published/unpublished) | Migrated as published (unpublished filtering not yet implemented) |
| Custom fields (`field_*`) | **Dropped** (unless explicitly handled in the mapper) |

**If you need Object-type content** (data-centric types in `object_content_types`):

```bash
python -m migrator.cli run \
  --config config.yaml \
  --only node__event,node__product \
  --no-progress
```

> Object migration first creates the Object Definition schema in Liferay, publishes it,
> then creates Object Entries for each node.  If the Object Definition already exists
> from a previous run, it is reused.

---

### Step 7.5 — Phase E: Navigation menus

```bash
python -m migrator.cli run \
  --config config.yaml \
  --only menu_link_content__menu_link_content \
  --no-progress
```

**What this migrates:**
- All Drupal navigation menus are created as Liferay Navigation Menus.
- Menu items are added in parent-before-child (BFS) order, preserving hierarchy.
- Each item's URL is preserved as-is (internal Drupal paths are **not** rewritten).

**What is not migrated:**
- Link type (URL vs page reference vs content reference) — all items are created as type `url`.
- Enabled/disabled state of individual menu items.
- Menu item weights/ordering beyond the parent-child hierarchy.
- Items from system-defined menus not backed by `menu_link_content` entities (e.g. items
  added via `hook_menu_links_discovered_alter` or configuration YAML).

---

### Step 7.6 — Full run (if preferred over phased approach)

If you are confident in the config after the dry run, you can run all phases at once:

```bash
python -m migrator.cli run \
  --config config.yaml \
  --no-progress \
  2>&1 | tee full_migration.log
```

**The full run processes entity types in this order (hardcoded in the connector):**

1. `ddm_structure` (DDM Structure — resolved to Basic Web Content ID, no API call)
2. `taxonomy_vocabulary`
3. `taxonomy_term`
4. `user`
5. `node__article`
6. `node__page`
7. `menu_link_content__menu_link_content`

File and media are only included if the connector discovers them in the JSON:API manifest.
Run `--only file,media__image,media__document` separately if needed.

---

### Step 7.7 — Resume after interruption

If the migration is interrupted (network error, timeout, Ctrl+C), resume from the
last checkpoint:

```bash
python -m migrator.cli run --config config.yaml --resume --no-progress
```

With `--resume`, the pipeline:
- Skips entity types that completed successfully in the previous run.
- Within a partially-processed entity type, skips individual records already in the
  success table of the state database.
- Re-attempts failed records (failures are not checkpointed).

> **Idempotency guarantee:** Running the tool multiple times without `--resume` is also
> safe.  Every entity is identified by its `externalReferenceCode` — re-running creates
> or updates entities, never duplicates.  Running with `--resume` is faster on large
> datasets but has the same end result.

---

## 8. Phase 6: Post-Migration Validation

### Step 8.1 — Check the migration state summary

```bash
python -m migrator.cli status --config config.yaml
```

Expected output for a healthy migration:

```
Entity Type                       Success    Failed  Warnings  Last Checkpoint
-------------------------------------------------------------------------------------
taxonomy_vocabulary                     2         0         0  2026-04-13 10:12:34
taxonomy_term                           9         0         0  2026-04-13 10:12:38
user                                    3         0         1  2026-04-13 10:12:45
node__article                           5         0         0  2026-04-13 10:13:02
node__page                              3         0         0  2026-04-13 10:13:08
menu_link_content__menu_link_content    4         0         0  2026-04-13 10:13:12
```

Any non-zero `Failed` count requires investigation before proceeding.

### Step 8.2 — Run the integrity check script

```bash
DRUPAL_URL=https://your-drupal-site.example.com \
DRUPAL_USER=admin \
DRUPAL_PASSWORD=your-password \
LIFERAY_URL=http://your-liferay:8080 \
LIFERAY_USER=admin@liferay.com \
LIFERAY_PASSWORD=your-password \
LIFERAY_SITE_ID=20121 \
STATE_DB_PATH=migration_output/migration_state.db \
  python scripts/integrity_check.py
```

A successful run shows:

```
Entity Type                                   Drupal   Migrated   Failed   Warnings    Liferay  Status
------------------------------------------------------------------------------------------------------
taxonomy_vocabulary                                2          2        0          0          2  OK
taxonomy_term                                      9          9        0          0          9  OK
user                                               3          3        0          0          ?  OK
  node__article                                    5          5        0          0          ?  OK
  node__page                                       3          3        0          0          ?  OK
  +-- combined (LF total)                          8          8        0          0          8  OK
menu_link_content__menu_link_content               4          4        0          0          4  OK
------------------------------------------------------------------------------------------------------
RESULT: OK — all entity types fully migrated with matching counts.
```

The script exits with code 0 on success, 1 on discrepancies.

**Interpreting discrepancies:**

| Scenario | Meaning |
|---|---|
| `Drupal > Migrated` | Some records were not migrated. Check `migration_failures.csv`. |
| `Migrated > Liferay (live)` | Entities in the state DB are not found in Liferay. This can happen if Liferay records were manually deleted after migration. |
| `Liferay > Migrated` (taxonomies, users) | Pre-existing Liferay entities inflate the count. This is normal if the site was not empty before migration. |
| `WARN` on users | Expected — user live count uses a domain filter that may miss users with non-standard email domains. |

### Step 8.3 — Review the HTML report

```bash
open migration_output/migration_report.html
```

The report shows, per entity type: success count, failure count, warning count,
list of individual failures with their source ID and error message.

### Step 8.4 — Spot-check content in Liferay

Manually verify a sample of each entity type in the Liferay UI:

1. **Taxonomy:** Control Panel → Categorization → go to each vocabulary, verify term names and hierarchy.
2. **Users:** Control Panel → Users → User Management → search for 2–3 known users by email.
3. **Web Content:** Site Administration → Content & Data → Web Content → verify article count and open 2–3 articles to check body content is present.
4. **Navigation Menus:** Site Administration → Navigation → Navigation Menus → open the main menu and verify the item tree.

---

## 9. Phase 7: Manual Post-Migration Steps

These tasks cannot be automated by the current tool and must be performed manually
after the automated migration completes.

### Step 9.1 — Assign roles to users (if not done automatically)

If role assignment failed during migration (check warnings for `_roles` assignments):

1. Go to **Control Panel → Users → User Management**.
2. Search for the affected users.
3. Assign the correct roles via **Memberships → Regular Roles**.

Or use a Groovy script for bulk role assignment via **Control Panel → Server Administration → Script**:

```groovy
import com.liferay.portal.kernel.service.*

def user = UserLocalServiceUtil.fetchUserByEmailAddress(companyId, "user@example.com")
def role = RoleLocalServiceUtil.fetchRole(companyId, "Content Reviewer")
if (user && role) {
    RoleLocalServiceUtil.addUserRole(user.userId, role.roleId)
}
```

### Step 9.2 — Force password reset for migrated users

All migrated users have a temporary password (`Migrated@{uuid-prefix}`).  Force a
password reset:

**Option A — Liferay Control Panel (per user):**
1. Go to **Control Panel → Users → User Management**.
2. Click the user → Password tab → check "Require Password Reset".

**Option B — Groovy script (bulk):**

```groovy
import com.liferay.portal.kernel.service.*
import com.liferay.portal.kernel.model.*

def migrationEmailDomain = "sandbox.local"  // adjust to your domain

UserLocalServiceUtil.getUsers(-1, -1).each { user ->
    if (user.getEmailAddress().contains(migrationEmailDomain)) {
        PasswordPolicyUtil.checkPasswordExpired(user)
        // or:
        user.setPasswordReset(true)
        UserLocalServiceUtil.updateUser(user)
    }
}
```

### Step 9.3 — Fix broken internal links in content

The migration preserves Drupal-style internal links as-is (e.g. `internal:/node/42`,
`entity:node/42`, `/node/42`).  These will be broken in Liferay.

Approach:
1. Use the migration state database (`migration_state.db`) to build a map of
   `drupal_nid → liferay_content_id`.
2. Use the Liferay Headless Delivery API to retrieve each article, rewrite internal links
   using the map, and PATCH the article back.

A utility script for this step is not yet included in the tool.

### Step 9.4 — Configure navigation menu link targets

All migrated menu items are created with `type="url"` pointing to the Drupal URL.
For items that should link to Liferay pages or Structured Content:

1. Go to **Site Administration → Navigation → Navigation Menus**.
2. Open each migrated menu.
3. Edit each item and set the correct link type (Page, Structured Content, URL, etc.).

### Step 9.5 — Rebuild Paragraphs content (if applicable)

If your Drupal site uses the Paragraphs module:

- **Option A (acceptable):** The paragraph HTML has been serialized into the article body. Review a sample of articles in Liferay to confirm the HTML renders acceptably.
- **Option B (reconstruction needed):** Create Liferay Fragments for each Paragraph type, then manually reconstruct representative pages using the Page Editor.

### Step 9.6 — Reassign block content placement

Custom Block (`block_content`) entities are migrated as Structured Content in the
"Blocks" folder.  Their placement (which region on which page) is not migrated.

Reconstruct page layouts using the Liferay Page Editor:
1. Find the migrated block content in **Site Administration → Content & Data → Web Content → Blocks folder**.
2. Place each article on the appropriate page using a **Web Content Display** widget or fragment.

### Step 9.7 — Verify file links in article bodies

The article body HTML may contain `<img src="https://drupal-site.example.com/sites/default/files/image.jpg">` references.  These point to the Drupal origin server and will break if the Drupal site goes offline.

After file migration completes, you can use the file ID map (from `migration_state.db`)
to rewrite image `src` attributes in article bodies to point to the Liferay D&M URLs.
This step is not yet automated.

---

## 10. Known Limits of the Current Tool

### 10.1 DDM Structures / Custom Content Type Fields

**What works:** All editorial content is migrated using the pre-installed "Basic Web Content"
structure, which has a single `content` (Rich Text) field.

**What doesn't work:**
- Creating custom DDM Structures via API.  The Liferay 2026.Q1 Batch Engine returns
  `"This method needs to be implemented"` for `DDMStructure`.
- The Data Engine API (`/o/data-engine/v2.0/`) creates structures, but all fields are
  marked *transient* and cannot store data in Structured Content.

**Impact:** Every Drupal content type with custom fields (subtitles, teasers, ratings,
publication dates as separate fields, etc.) loses those fields during migration.  Only
the `body.processed` HTML is preserved.

**Workaround:** For content types that require structured fields, migrate them as
Liferay Objects (add them to `object_content_types`) — the Object Definition API
works correctly and supports all field types.

---

### 10.2 Paragraphs

The tool serializes the HTML render of each paragraph block into the single `content`
field.  The paragraph *structure* (individual typed components, their order and
configuration) is not preserved as distinct Liferay components.

---

### 10.3 File Download Failures

Binary file downloads can fail for several reasons:
- Private files (protected by Drupal access control)
- Tokenized URLs that expire
- Large files timing out (default: 60s per file)
- Files on a CDN that requires a different host header

Failed file downloads are logged in `migration_failures.csv` with the original Drupal
URL.  These must be downloaded and uploaded to Liferay D&M manually.

---

### 10.4 Multilingual Content

Only the **default language** is migrated.  Translation variants are not fetched or
pushed to Liferay in the current implementation.

---

### 10.5 Unpublished Content

The tool does not differentiate between published and unpublished Drupal nodes.
**All nodes are migrated and appear as published in Liferay.**  If you need to preserve
unpublished status, the connector would need to be extended to set a workflow state or
schedule date on the Structured Content.

---

### 10.6 Content Revision History

Only the **latest published revision** of each node is migrated.  Drupal's full
revision history is not transferred.

---

### 10.7 Entity Reference Links in Content Body

`<a href="/node/42">` and `<img src="/sites/default/files/photo.jpg">` style links
inside article bodies are **not rewritten** during migration.  They point to the
Drupal origin server and break when it goes offline.

---

### 10.8 Navigation Menu Item Types

All menu items are migrated as `type="url"` pointing to the URL stored in Drupal.
Liferay has three menu item types (URL, Page, Structured Content).  Setting the
correct type for each item is a manual post-migration step.

---

### 10.9 Role and Permission Migration

Roles cannot be created via the Liferay Headless API.  They must be pre-created
manually.  Permission assignments (which operations a role can perform) are not
migrated at all — they must be configured in Liferay's Role Manager.

---

### 10.10 Custom Block Placement

Block placement (which blocks appear in which page regions) is stored in Drupal config
entities, not content entities.  It is not accessible via JSON:API and cannot be
migrated automatically.

---

### 10.11 Structured Content Field Count (Liferay 2026.Q1 POST bug)

As a workaround for a Liferay 2026.Q1 bug (POST does not persist `contentFields`),
the tool performs a two-step write: POST to create the article, then PATCH to set the
content.  This means that if the migration is interrupted between the POST and the PATCH,
the article exists in Liferay but with empty content.  Re-running the migration (even
without `--resume`) will correct this via PATCH.

---

## 11. Troubleshooting Reference

### "This method needs to be implemented" (DDM Structure)

The Batch Engine in Liferay 2026.Q1 does not support DDM Structure creation.
The tool handles this automatically by using Basic Web Content instead.  This error
in the log is informational and does not cause a migration failure.

---

### HTTP 400 on structured content creation

Most common cause: the `contentStructureId` could not be resolved (Basic Web Content
structure not found).  Run:
```bash
curl -u "admin:password" \
  "http://your-liferay:8080/o/data-engine/v2.0/data-definitions/by-content-type/journal?pageSize=100" \
  | python -m json.tool | grep -i '"name"'
```
Verify there is an entry containing `"basic"` in the name.

---

### HTTP 409 Conflict

The entity already exists in Liferay with the same `externalReferenceCode`.  The tool
handles this automatically by looking up the existing entity and continuing.  If you see
a 409 in the failure log, it means the automatic resolution failed.  Investigate with:
```bash
curl -u "admin:password" \
  "http://your-liferay:8080/o/headless-admin-taxonomy/v1.0/sites/20121/taxonomy-vocabularies?filter=externalReferenceCode eq 'drupal-vocab-{uuid}'"
```

---

### Zero users migrated

The Drupal `mail` field is **null** for unauthenticated requests.  The migration
credentials must be a Drupal user with the `view user email addresses` permission or
the `administrator` role.

---

### Taxonomy terms not linked to articles

Taxonomy terms must be migrated **before** articles.  If `taxonomy_term` ran after
`node__article`, the term ID map is not available and `taxonomyCategoryIds` on articles
will be empty.  Fix: re-run the article migration:
```bash
python -m migrator.cli run --config config.yaml --only node__article,node__page
```
This is safe — articles already in Liferay will be updated via ERC-based upsert.

---

### Navigation menu items appear flat (no hierarchy)

This can happen if a child menu item was processed before its parent (e.g. if the
BFS sort was incorrect, or if a parent item failed to create).  The tool processes
items in parent-before-child order using BFS.  If a parent failed, its children are
created as root-level items.  Check `migration_failures.csv` for parent item failures.

---

### Migration stops with `ConnectionError`

The tool uses retry logic (5 retries, exponential backoff) for transient errors.
A `ConnectionError` that persists means the network connection to Drupal or Liferay
is down.  Resume after connectivity is restored:
```bash
python -m migrator.cli run --config config.yaml --resume
```

---

### Large dataset (>10,000 nodes) runs out of memory

The tool paginates through Drupal entities using the `links.next.href` cursor from
each JSON:API response page.  Each page processes up to 50 entities.  If memory is an
issue on very large datasets, run entity types one at a time:
```bash
python -m migrator.cli run --config config.yaml --only node__article --no-progress
python -m migrator.cli run --config config.yaml --only node__page --no-progress --resume
```

---

*End of migration execution guide.*
