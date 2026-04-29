# Drupal -> Liferay DXP Migration Tool

A Python CLI tool for migrating content from Drupal (9/10) to Liferay DXP 2026.Q1 LTS via Headless APIs.

---

## Requirements

- Python 3.10 or later
- Access to the Drupal site's JSON:API endpoint
- Access to a running Liferay DXP 2026.Q1 instance
- Liferay credentials with the **Administrator** role

Optional dependencies (install for better experience):

```
pip install tqdm        # live progress bars with success/fail/warning counters
```

Required dependencies:

```
pip install requests pyyaml
```

---

## Installation

```bash
# 1. Clone or download this repository
cd liferay/migration-tools

# 2. Install dependencies
pip install requests pyyaml

# 3. (Optional) Install as a package with the `migrator` console script
pip install -e .
```

---

## Quick Start

### 1. Create your config file

Copy the example config and fill in your environment values:

```bash
cp config.example.yaml config.yaml
```

Edit `config.yaml`:

```yaml
drupal_url: "https://your-drupal-site.example.com"
drupal_user: "admin"
drupal_password: "changeme"

liferay_url: "http://localhost:8080"
liferay_user: "test@liferay.com"
liferay_password: "test"
liferay_site_id: 20121   # see note below

output_dir: "migration_output"
resume: false
dry_run: false

# Site Initializer integration — strict mode is the supported default.
# Set to false for partial migrations / demos where the SI hasn't been deployed.
liferay_strict_si: true
```

> **Finding your Liferay site ID:**
> ```
> GET http://localhost:8080/o/headless-admin-user/v1.0/my-user-account/sites
> Authorization: Basic dGVzdEBsaWZlcmF5LmNvbTp0ZXN0
> ```
> The default Guest site ID on a fresh install is typically `20121`.

### 2. Provision the Liferay schema (Site Initializer)

The data pipeline never creates DDM Structures, Object Definitions or
Picklists at runtime — Liferay 2026.Q1 doesn't expose working Headless
endpoints for that.  Instead, the tool generates a **Site Initializer Client
Extension** that you deploy once per environment.

```bash
# Generate from the Drupal schema
python -m migrator.cli generate-site-initializer \
    --config config.yaml \
    --output client-extensions/drupal-schema/ \
    --extension-name drupal-schema

# Deploy the Client Extension
cd client-extensions/drupal-schema && blade gw deploy

# Watch bundles/tomcat/logs/catalina.out for "STARTED ... drupal-schema ..."
# Then verify every ERC resolves before launching the data import:
python -m migrator.cli verify-readiness \
    --config config.yaml \
    --site-initializer client-extensions/drupal-schema/site-initializer
```

> Tip: pass `--zip` to `generate-site-initializer` and the tool will also
> emit `drupal-schema-<slug>.zip` next to the CE folder. Drop it into
> `<liferay_bundles>/osgi/client-extensions/` directly — useful when the
> Liferay box is not the Gradle workspace where you generate the CE.

Exit codes for `verify-readiness`: **0** = OK · **1** = ERCs missing or
folder invalid · **2** = cannot reach Liferay.

For the recipe-style end-to-end walkthrough (first-time deploy,
auto-deploy from `migrator run`, cross-machine handoff, multilingual
schemas, troubleshooting) see
[`docs/site-initializer-cookbook.md`](docs/site-initializer-cookbook.md).
For the architectural background see
[`docs/site-initializer-architecture.md`](docs/site-initializer-architecture.md).
Skip this step on subsequent migration runs unless the Drupal schema has
changed (new content type, new field, new allowed values).

### 3. Validate with a dry run

```bash
python -m migrator.cli run --config config.yaml --dry-run
```

This reads from Drupal and runs all field transformations but writes
**nothing** to Liferay. Use it to catch mapping errors before committing.

### 4. Run the migration

```bash
python -m migrator.cli run --config config.yaml
```

If `tqdm` is installed, a live progress bar appears per entity type showing real-time counts:

```
node__article:  45%|████████████        | 381/847 [02:14<02:43, 2.85item/s, ok=375, fail=3, skip=0, warn=3]
```

### 5. If the run is interrupted, resume it

```bash
python -m migrator.cli run --config config.yaml --resume
```

The tool saves a checkpoint after every successfully migrated entity. `--resume` skips already-migrated records and continues from the last checkpoint per entity type. No duplicates are created in Liferay — entities are upserted via `externalReferenceCode`.

### 6. Check progress

```bash
python -m migrator.cli status --config config.yaml
```

Output:

```
Entity Type          Success   Failed  Warnings  Last Checkpoint
------------------------------------------------------------------
taxonomy_vocabulary        4        0         0  2025-01-15T10:22:01
taxonomy_term            312        2         7  2025-01-15T10:24:45
user                      89        0         0  2025-01-15T10:26:12
file                    1203        5         3  2025-01-15T10:31:08
node__article            847        3        14  2025-01-15T11:14:22
```

**Warnings** are non-fatal issues: the entity was created in Liferay, but with caveats (e.g. a field was truncated, an optional reference was not resolved). See the HTML report or `migration_failures.csv` for details.

### 7. Generate the reports

```bash
python -m migrator.cli report --config config.yaml
```

Produces three files in `output_dir`:

| File | Description |
|---|---|
| `migration_report.html` | Full visual report: summary table, Failures section, Warnings section |
| `migration_report.csv` | Summary CSV — one row per entity type (total / success / failed / warnings / skipped / duration) |
| `migration_failures.csv` | Per-record failure log — one row per failed entity with source ID and error message |

---

## Migration Order

The tool migrates entity types in the following dependency order. Use `--only` to run a single phase during development or testing.

| Phase | Entity Types | Command example |
|---|---|---|
| 0 — Schema | DDM Structures, Object Definitions, Picklists | provisioned by the deployed Site Initializer (see Quick Start §2); the data pipeline only resolves them by ERC |
| 1 — Reference data | `taxonomy_vocabulary`, `taxonomy_term`, `user`, `file`, `media` | `--only taxonomy_vocabulary,taxonomy_term,user` |
| 2 — Primary content | `node__article`, `node__page`, ... | `--only node__article` |
| 3 — Navigation | `menu`, `menu_link_content` | `--only menu` |

---

## CLI Reference

```
python -m migrator.cli <command> [--verbose] --config <path> [options]
```

| Command | Description |
|---|---|
| `generate-site-initializer` | Emit a Site Initializer Client Extension from the Drupal schema |
| `verify-readiness` | Pre-flight: confirm SI-provisioned schema resolves in Liferay |
| `run` | Execute the migration (full or partial) |
| `status` | Show per-entity-type progress from the state DB |
| `report` | Regenerate reports (HTML + CSV) from the state DB without re-running |

### Global flags

| Flag | Description |
|---|---|
| `--verbose` / `-v` | Enable DEBUG-level logging to stderr |

### `run` options

| Flag | Description |
|---|---|
| `--config PATH` | Path to YAML config file (required) |
| `--only TYPES` | Comma-separated entity types, e.g. `--only user,taxonomy_term` |
| `--dry-run` | Transform without writing to Liferay; simulates success for each entity |
| `--resume` | Skip already-migrated entities and continue from the last checkpoint |
| `--no-progress` | Disable the tqdm progress bar (recommended for CI pipelines or log files) |
| `--output PATH` | Override the HTML report output path |

### `status` options

| Flag | Description |
|---|---|
| `--config PATH` | Path to YAML config file (used to locate the state DB) |

### `report` options

| Flag | Description |
|---|---|
| `--config PATH` | Path to YAML config file |
| `--output PATH` | Override the HTML report output path |

---

## Output Files

All outputs are written to the `output_dir` defined in your config (default: `migration_output/`).

| File | Description |
|---|---|
| `migration_state.db` | SQLite database — every migrated entity, its Liferay ID, checkpoints, failures, and warnings |
| `migration_report.html` | Visual summary: per-entity-type table, Failures section, Warnings section |
| `migration_report.csv` | Spreadsheet-friendly summary (one row per entity type) |
| `migration_failures.csv` | Detailed failure log (one row per failed entity: type, source ID, error) |

### Reading the HTML report

- **Summary table** — counts per entity type: Total / Success / Failed / Warnings / Skipped / Duration.
- **Failures section** — each failed entity's source ID and the exact error that was caught (HTTP status, API response body, or Python exception).
- **Warnings section** — each entity that was migrated but with data caveats. Warnings do not affect the exit code.

### Exit codes

| Code | Meaning |
|---|---|
| `0` | All entities migrated without failures |
| `1` | One or more entities failed (warnings alone do not trigger exit code 1) |
| `130` | Interrupted with Ctrl+C |

---

## Configuration Reference

See [`config.example.yaml`](./config.example.yaml) for a fully annotated example.

| Key | Type | Default | Description |
|---|---|---|---|
| `drupal_url` | string | — | Drupal base URL, no trailing slash |
| `drupal_user` | string | — | Drupal account with JSON:API read access |
| `drupal_password` | string | — | Drupal password |
| `liferay_url` | string | — | Liferay base URL, no trailing slash |
| `liferay_user` | string | — | Liferay account with Administrator role |
| `liferay_password` | string | — | Liferay password |
| `liferay_site_id` | integer | — | Target Liferay site ID |
| `output_dir` | string | `migration_output` | Directory for state DB and all reports |
| `resume` | boolean | `false` | Skip already-migrated entities on next run |
| `dry_run` | boolean | `false` | Read and transform only — no writes to Liferay |
| `db_mode` | boolean | `false` | Use direct DB connection instead of JSON:API |
| `no_progress` | boolean | `false` | Disable the tqdm progress bar (same as `--no-progress`) |
| `liferay_strict_si` | boolean | `true` | Strict mode: every SI-provisioned schema ERC must resolve in Liferay or the run fails. Set to `false` to fall back to "Basic Web Content" for missing DDM Structures (legacy / demo path). |
| `object_content_types` | list | `[]` | Drupal bundle machine names that become Liferay **Objects** (data-centric). Everything else becomes a **Web Content Structure**. |
| `translation_languages` | list | `[]` | Extra Drupal language codes to fetch (omit the default language). |
| `user_role_map` | map | `{}` | Custom Drupal role → Liferay role mapping. Falls back to the built-in role table for unlisted roles. |

> All `run` CLI flags take precedence over the equivalent config file value.

---

## Custom Mappings

The `DefaultFieldMapper` in `mappers/default.py` handles the standard Drupal field set. To customize mappings for your site's content model, subclass `FieldMapper` from `migrator.pipeline`:

```python
from migrator.pipeline import FieldMapper, MigrationWarning

class MyMapper(FieldMapper):
    def map(self, source_entity, entity_type):
        mapped = {}

        # Standard field
        mapped["title"] = source_entity["attributes"]["title"]

        # Non-fatal warning: migrate but signal a caveat
        body = source_entity["attributes"].get("body", {}).get("value", "")
        if len(body) > 65535:
            body = body[:65535]
            raise MigrationWarning(mapped, f"body truncated from {len(body)} to 65535 chars")

        mapped["articleBody"] = body
        mapped["externalReferenceCode"] = f"drupal-node-{source_entity['id']}"
        return mapped
```

**`MigrationWarning` convention:** raise it with `(mapped_payload, "message")`. The pipeline will load `mapped_payload` normally and record the warning message. The entity counts as a success, not a failure.

---

## Resume and Checkpoint System

The tool persists state to a local SQLite database (`migration_state.db`) after every entity. This means:

- **Safe to interrupt** — press Ctrl+C at any time; no partial writes remain in an inconsistent state.
- **Resume mid-type** — `--resume` reads the last checkpoint timestamp per entity type and passes it to the source connector as a `since` filter, so only records modified after the last checkpoint are re-fetched.
- **Idempotent re-runs** — even without `--resume`, entities are upserted in Liferay via `externalReferenceCode` (e.g. `drupal-node-1234`), so a full re-run never creates duplicates.
- **Reset a type** — to force a specific entity type to re-run from the beginning, delete its row from the `checkpoints` table in `migration_state.db`.

---

## What Gets Migrated

| Drupal | Liferay DXP | API |
|---|---|---|
| Content Types (editorial) | Web Content Structures (DDM) | Batch Engine |
| Content Types (data-centric) | Object Definitions | Object Admin