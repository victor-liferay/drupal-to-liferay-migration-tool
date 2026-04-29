"""
migrator/state.py
-----------------
SQLite-backed progress tracking for the Drupal → Liferay migration pipeline.

All persistence is handled through a single SQLite database so the migration
can be safely resumed after interruption.  No ORM is used — all SQL is written
inline with the standard library ``sqlite3`` module.

Schema
------
checkpoints
    One row per entity type storing the last-processed source timestamp.
    Used to implement incremental/resume behaviour.

migrations
    One row per successfully migrated entity.  Stores the mapping between
    the Drupal source ID, the Liferay target ID, and the external reference
    code (ERC) used for idempotent upserts.

failures
    One row per failed entity recording the source ID and the error message
    for later reporting.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional


# ---------------------------------------------------------------------------
# DDL
# ---------------------------------------------------------------------------

_DDL = """
CREATE TABLE IF NOT EXISTS checkpoints (
    entity_type  TEXT    PRIMARY KEY,
    last_ts      TEXT    NOT NULL  -- ISO 8601 timestamp or opaque cursor
);

CREATE TABLE IF NOT EXISTS migrations (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type      TEXT    NOT NULL,
    source_id        TEXT    NOT NULL,
    target_id        TEXT    NOT NULL,
    external_ref     TEXT,
    migrated_at      TEXT    NOT NULL DEFAULT (datetime('now')),
    UNIQUE (entity_type, source_id)
);

CREATE TABLE IF NOT EXISTS failures (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type  TEXT    NOT NULL,
    source_id    TEXT    NOT NULL,
    error_msg    TEXT,
    failed_at    TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS warnings (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type  TEXT    NOT NULL,
    source_id    TEXT    NOT NULL,
    warn_msg     TEXT,
    warned_at    TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS site_initializer_deploys (
    digest       TEXT    PRIMARY KEY,
    erc          TEXT    NOT NULL,
    zip_path     TEXT    NOT NULL,
    deployed_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_migrations_entity_type
    ON migrations (entity_type);

CREATE INDEX IF NOT EXISTS idx_failures_entity_type
    ON failures (entity_type);

CREATE INDEX IF NOT EXISTS idx_warnings_entity_type
    ON warnings (entity_type);

CREATE INDEX IF NOT EXISTS idx_si_deploys_erc
    ON site_initializer_deploys (erc);
"""


# ---------------------------------------------------------------------------
# MigrationState
# ---------------------------------------------------------------------------

class MigrationState:
    """SQLite-backed store for migration progress.

    Parameters
    ----------
    db_path:
        Path to the SQLite database file.  The file is created (including any
        parent directories) if it does not exist.

    Example
    -------
    >>> state = MigrationState("output/migration_state.db")
    >>> state.record_success("taxonomy_term", "tid-42", "67890", "drupal-term-42")
    >>> state.is_migrated("taxonomy_term", "tid-42")
    True
    """

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection = sqlite3.connect(
            str(self._db_path), check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        # Enable WAL mode for better concurrent read performance and resilience
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _init_schema(self) -> None:
        """Create tables and indexes if they do not already exist."""
        self._conn.executescript(_DDL)
        self._conn.commit()

    def close(self) -> None:
        """Close the underlying database connection."""
        self._conn.close()

    def __enter__(self) -> "MigrationState":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Checkpoints
    # ------------------------------------------------------------------

    def get_checkpoint(self, entity_type: str) -> Optional[str]:
        """Return the last-processed timestamp/cursor for *entity_type*.

        Returns ``None`` if no checkpoint has been recorded yet (i.e. this
        entity type has not been started or the state database is fresh).

        Parameters
        ----------
        entity_type:
            Logical entity type identifier, e.g. ``"taxonomy_term"``.
        """
        row = self._conn.execute(
            "SELECT last_ts FROM checkpoints WHERE entity_type = ?",
            (entity_type,),
        ).fetchone()
        return row["last_ts"] if row else None

    def set_checkpoint(self, entity_type: str, timestamp: str) -> None:
        """Persist *timestamp* as the resume point for *entity_type*.

        Uses ``INSERT OR REPLACE`` so the same call works for both initial
        creation and subsequent updates.

        Parameters
        ----------
        entity_type:
            Logical entity type identifier.
        timestamp:
            ISO 8601 datetime string or opaque pagination cursor.
        """
        self._conn.execute(
            """
            INSERT INTO checkpoints (entity_type, last_ts)
            VALUES (?, ?)
            ON CONFLICT(entity_type) DO UPDATE SET last_ts = excluded.last_ts
            """,
            (entity_type, timestamp),
        )
        self._conn.commit()

    def clear_checkpoint(self, entity_type: str) -> None:
        """Remove the checkpoint for *entity_type* so it re-runs from the start."""
        self._conn.execute(
            "DELETE FROM checkpoints WHERE entity_type = ?", (entity_type,)
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # Success / failure recording
    # ------------------------------------------------------------------

    def record_success(
        self,
        entity_type: str,
        source_id: str,
        target_id: str,
        external_ref: str,
    ) -> None:
        """Record that a Drupal entity was successfully migrated to Liferay.

        Parameters
        ----------
        entity_type:
            Logical entity type identifier.
        source_id:
            Drupal identifier (UUID or integer ID as a string).
        target_id:
            Liferay numeric identifier returned by the API.
        external_ref:
            The ``externalReferenceCode`` set on the Liferay entity, used
            for idempotent upserts on re-runs (e.g. ``"drupal-node-1234"``).
        """
        self._conn.execute(
            """
            INSERT INTO migrations (entity_type, source_id, target_id, external_ref)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(entity_type, source_id)
                DO UPDATE SET
                    target_id    = excluded.target_id,
                    external_ref = excluded.external_ref,
                    migrated_at  = datetime('now')
            """,
            (entity_type, source_id, target_id, external_ref),
        )
        self._conn.commit()

    def record_warning(
        self,
        entity_type: str,
        source_id: str,
        warn_msg: str,
    ) -> None:
        """Record a non-fatal warning for an entity that was migrated with caveats.

        Parameters
        ----------
        entity_type:
            Logical entity type identifier.
        source_id:
            Drupal identifier.
        warn_msg:
            Human-readable description of the issue (e.g. field truncated,
            related entity not found and set to null).
        """
        self._conn.execute(
            "INSERT INTO warnings (entity_type, source_id, warn_msg) VALUES (?, ?, ?)",
            (entity_type, source_id, warn_msg),
        )
        self._conn.commit()

    def record_failure(
        self,
        entity_type: str,
        source_id: str,
        error_msg: str,
    ) -> None:
        """Record that a Drupal entity failed to migrate.

        Multiple failures for the same ``(entity_type, source_id)`` are kept
        so that re-run error patterns can be compared.

        Parameters
        ----------
        entity_type:
            Logical entity type identifier.
        source_id:
            Drupal identifier.
        error_msg:
            Human-readable description of the error including status codes,
            API response body excerpts, or Python exception text.
        """
        self._conn.execute(
            """
            INSERT INTO failures (entity_type, source_id, error_msg)
            VALUES (?, ?, ?)
            """,
            (entity_type, source_id, error_msg),
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # Lookups
    # ------------------------------------------------------------------

    def is_migrated(self, entity_type: str, source_id: str) -> bool:
        """Return ``True`` if *source_id* for *entity_type* already exists in
        the success table.

        Parameters
        ----------
        entity_type:
            Logical entity type identifier.
        source_id:
            Drupal identifier.
        """
        row = self._conn.execute(
            """
            SELECT 1 FROM migrations
            WHERE entity_type = ? AND source_id = ?
            """,
            (entity_type, source_id),
        ).fetchone()
        return row is not None

    def get_target_id(self, entity_type: str, source_id: str) -> Optional[str]:
        """Return the Liferay target ID for a previously migrated entity.

        Returns ``None`` if the entity has not been migrated yet.

        Parameters
        ----------
        entity_type:
            Logical entity type identifier.
        source_id:
            Drupal identifier.
        """
        row = self._conn.execute(
            """
            SELECT target_id FROM migrations
            WHERE entity_type = ? AND source_id = ?
            """,
            (entity_type, source_id),
        ).fetchone()
        return row["target_id"] if row else None

    def get_target_id_by_erc(self, entity_type: str, external_ref: str) -> Optional[str]:
        """Return the Liferay target ID for a previously migrated entity by ERC.

        Useful when the source UUID is not known at lookup time but the
        ``externalReferenceCode`` is deterministic (e.g. ``drupal-ddm-article``).

        Returns ``None`` if not found.
        """
        row = self._conn.execute(
            """
            SELECT target_id FROM migrations
            WHERE entity_type = ? AND external_ref = ?
            """,
            (entity_type, external_ref),
        ).fetchone()
        return row["target_id"] if row else None

    def get_id_map(self, entity_type: str) -> dict[str, str]:
        """Return the complete ``{source_id: target_id}`` mapping for *entity_type*.

        This map is required during Phase 3 reference resolution — for example
        to replace Drupal taxonomy term IDs with Liferay category IDs inside
        content records.

        Parameters
        ----------
        entity_type:
            Logical entity type identifier, e.g. ``"taxonomy_term"``.

        Returns
        -------
        dict[str, str]
            Mapping of Drupal source ID → Liferay target ID for every
            successfully migrated entity of this type.
        """
        rows = self._conn.execute(
            "SELECT source_id, target_id FROM migrations WHERE entity_type = ?",
            (entity_type,),
        ).fetchall()
        return {row["source_id"]: row["target_id"] for row in rows}

    def get_warnings(self, entity_type: str) -> list[dict[str, str]]:
        """Return all warning records for *entity_type*.

        Returns a list of dicts with keys ``source_id``, ``warn_msg``, and
        ``warned_at``.
        """
        rows = self._conn.execute(
            """
            SELECT source_id, warn_msg, warned_at
            FROM warnings
            WHERE entity_type = ?
            ORDER BY warned_at
            """,
            (entity_type,),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_failures(self, entity_type: str) -> list[dict[str, str]]:
        """Return all failure records for *entity_type*.

        Returns a list of dicts with keys ``source_id``, ``error_msg``, and
        ``failed_at``.

        Parameters
        ----------
        entity_type:
            Logical entity type identifier.
        """
        rows = self._conn.execute(
            """
            SELECT source_id, error_msg, failed_at
            FROM failures
            WHERE entity_type = ?
            ORDER BY failed_at
            """,
            (entity_type,),
        ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Site Initializer deploy bookkeeping (B2)
    # ------------------------------------------------------------------

    def was_si_deployed(self, digest: str) -> bool:
        """Return ``True`` if a Site Initializer with this *digest* has
        already been deployed in a previous ``migrator run``.

        The digest is the SHA-256 of the ZIP file's bytes — the helper
        :func:`migrator.deployer.compute_si_digest` produces it.  Identical
        digests imply identical contents, so the auto-deploy step can be
        skipped to avoid forcing Liferay to redeploy an unchanged CE.
        """
        row = self._conn.execute(
            "SELECT 1 FROM site_initializer_deploys WHERE digest = ?",
            (digest,),
        ).fetchone()
        return row is not None

    def record_si_deploy(self, digest: str, erc: str, zip_path: str) -> None:
        """Record a successful Site Initializer deploy.

        Parameters
        ----------
        digest:
            SHA-256 hex of the ZIP file's bytes.
        erc:
            externalReferenceCode of the deployed CE (used for log tailing).
        zip_path:
            Filesystem path of the deployed ZIP at the moment of recording.
            Stored for diagnostics only - the digest is the source of truth.
        """
        self._conn.execute(
            """
            INSERT INTO site_initializer_deploys (digest, erc, zip_path)
            VALUES (?, ?, ?)
            ON CONFLICT(digest) DO UPDATE SET
                erc         = excluded.erc,
                zip_path    = excluded.zip_path,
                deployed_at = datetime('now')
            """,
            (digest, erc, zip_path),
        )
        self._conn.commit()

    def last_si_deploy(self) -> Optional[dict[str, str]]:
        """Return the most recently deployed Site Initializer record, or
        ``None`` if none has ever been deployed.

        Returns a dict with keys ``digest``, ``erc``, ``zip_path``,
        ``deployed_at``.
        """
        row = self._conn.execute(
            """
            SELECT digest, erc, zip_path, deployed_at
            FROM site_initializer_deploys
            ORDER BY deployed_at DESC
            LIMIT 1
            """
        ).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # Summary / status
    # ------------------------------------------------------------------

    def summary(self) -> list[dict[str, object]]:
        """Return a per-entity-type summary of migration progress.

        Returns a list of dicts with keys:
        ``entity_type``, ``success_count``, ``failure_count``,
        ``warning_count``, ``checkpoint``.
        """
        rows = self._conn.execute(
            """
            SELECT entity_type,
                   SUM(CASE WHEN src = 'm' THEN cnt ELSE 0 END) AS success_count,
                   SUM(CASE WHEN src = 'f' THEN cnt ELSE 0 END) AS failure_count,
                   SUM(CASE WHEN src = 'w' THEN cnt ELSE 0 END) AS warning_count
            FROM (
                SELECT entity_type, COUNT(*) AS cnt, 'm' AS src
                FROM migrations GROUP BY entity_type
                UNION ALL
                SELECT entity_type, COUNT(*) AS cnt, 'f' AS src
                FROM failures GROUP BY entity_type
                UNION ALL
                SELECT entity_type, COUNT(*) AS cnt, 'w' AS src
                FROM warnings GROUP BY entity_type
            )
            GROUP BY entity_type
            ORDER BY entity_type
            """
        ).fetchall()

        checkpoints = {
            row["entity_type"]: row["last_ts"]
            for row in self._conn.execute(
                "SELECT entity_type, last_ts FROM checkpoints"
            ).fetchall()
        }

        return [
            {
                "entity_type": row["entity_type"],
                "success_count": row["success_count"],
                "failure_count": row["failure_count"],
                "warning_count": row["warning_count"],
                "checkpoint": checkpoints.get(row["entity_type"]),
            }
            for row in rows
        ]
