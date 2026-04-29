"""
migrator/pipeline.py
--------------------
Abstract base classes, the MigrationJob dataclass, and the MigrationPipeline
orchestrator for the Drupal → Liferay migration tool.

Design constraints
------------------
* No HTTP calls in this module — those belong in concrete connector
  implementations (e.g. ``connectors/drupal.py``, ``connectors/liferay.py``).
* No business/mapping logic — that belongs in concrete FieldMapper subclasses.
* This module only wires together the ETL loop: Extract → Transform → Load,
  with resume support, dry-run support, and per-entity-type job reporting.

Dependency graph
----------------
    MigrationPipeline
        ├── SourceConnector   (abstract — implemented by caller)
        ├── FieldMapper       (abstract — implemented by caller)
        ├── TargetConnector   (abstract — implemented by caller)
        └── MigrationState    (concrete — migrator.state)
"""

from __future__ import annotations

import datetime
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional

from .config import MigrationConfig
from .state import MigrationState

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Optional tqdm — detect at import time
# ---------------------------------------------------------------------------

try:
    from tqdm import tqdm as _tqdm  # type: ignore[import]
    _HAS_TQDM = True
except ImportError:
    _HAS_TQDM = False


# ---------------------------------------------------------------------------
# MigrationWarning
# ---------------------------------------------------------------------------

class MigrationWarning(Exception):
    """Raised by a :class:`FieldMapper` to signal that an entity was mapped
    with non-fatal caveats (e.g. field truncated, optional reference missing).

    Convention — raise with two positional arguments::

        raise MigrationWarning(mapped_payload, "Body truncated to 65535 chars")

    The pipeline will load ``mapped_payload`` normally and record the warning
    message alongside the success.
    """


# ---------------------------------------------------------------------------
# Abstract base classes
# ---------------------------------------------------------------------------

class SourceConnector(ABC):
    """Abstract interface for reading entities from Drupal.

    Concrete implementations should handle HTTP session management,
    pagination, authentication, and rate limiting internally.  The pipeline
    only calls the three public methods below.
    """

    @abstractmethod
    def connect(self) -> None:
        """Establish a connection / session to the source system.

        Called once before any ``fetch_*`` methods.  Implementations should
        verify credentials and raise on failure so the pipeline surfaces the
        error early.
        """

    @abstractmethod
    def fetch_entity_types(self) -> list[str]:
        """Return the list of entity type identifiers available in the source.

        The returned strings are used as keys throughout the pipeline — they
        are passed back to ``fetch_entities``, stored in the state database,
        and used as section headers in the HTML report.

        Example return value::

            ["taxonomy_vocabulary", "taxonomy_term", "user", "node__article"]
        """

    def count_entities(
        self,
        entity_type: str,
        since: Optional[str] = None,
    ) -> Optional[int]:
        """Return the total number of entities of *entity_type*, or ``None``.

        Used to populate the progress bar ``total``.  Override in concrete
        implementations that can efficiently query a count (e.g. JSON:API
        ``meta.count``, SQL ``COUNT(*)``).  The default returns ``None`` so
        the progress bar shows a spinner instead of a percentage.

        Parameters
        ----------
        entity_type:
            One of the values returned by ``fetch_entity_types()``.
        since:
            Same optional checkpoint value as ``fetch_entities()``.
        """
        return None

    @abstractmethod
    def fetch_entities(
        self,
        entity_type: str,
        since: Optional[str] = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield raw source entities of *entity_type* one at a time.

        The pipeline calls this as a lazy iterator so that large entity sets
        do not need to be fully buffered in memory.

        Parameters
        ----------
        entity_type:
            One of the values returned by ``fetch_entity_types()``.
        since:
            Optional checkpoint value (ISO 8601 timestamp or opaque cursor)
            returned by a previous run.  When supplied the connector should
            only yield entities modified after this point.  If the source does
            not support incremental extraction, the argument may be ignored.

        Yields
        ------
        dict[str, Any]
            Raw source entity as a Python dict.  The exact shape is
            source-system-specific; the FieldMapper is responsible for
            interpreting it.
        """


class FieldMapper(ABC):
    """Abstract interface for transforming a source entity into a Liferay payload.

    Each concrete mapper handles one (or a family of) entity types.  The
    pipeline resolves which mapper to use before calling ``map()``.
    """

    @abstractmethod
    def map(
        self,
        source_entity: dict[str, Any],
        entity_type: str,
    ) -> dict[str, Any]:
        """Transform *source_entity* into a Liferay API request body.

        Parameters
        ----------
        source_entity:
            Raw dict as yielded by ``SourceConnector.fetch_entities()``.
        entity_type:
            The entity type key, so a single mapper class can handle multiple
            related types (e.g. ``"node__article"`` and ``"node__page"``).

        Returns
        -------
        dict[str, Any]
            A dict ready to be serialised to JSON and sent to the Liferay
            Headless API.  Must include ``externalReferenceCode`` so the
            target connector can perform idempotent upserts.

        Raises
        ------
        ValueError
            If the entity cannot be mapped (e.g. missing required field).
            The pipeline catches this and records it as a failure.
        """


class TargetConnector(ABC):
    """Abstract interface for writing entities to Liferay DXP.

    Concrete implementations handle HTTP, multipart uploads, retry logic, and
    Liferay-specific auth.  The pipeline does not import ``requests`` or make
    any network calls itself.
    """

    @abstractmethod
    def connect(self) -> None:
        """Establish a session to the Liferay target.

        Called once before any ``create_entity`` or ``entity_exists`` calls.
        Implementations should verify credentials and raise on failure.
        """

    @abstractmethod
    def create_entity(
        self,
        entity_type: str,
        data: dict[str, Any],
    ) -> str:
        """Create (or upsert) one entity in Liferay and return its ID.

        Parameters
        ----------
        entity_type:
            Logical entity type identifier, used to select the correct API
            endpoint (e.g. ``"taxonomy_term"`` → ``/o/headless-admin-taxonomy/...``).
        data:
            The mapped payload from ``FieldMapper.map()``.

        Returns
        -------
        str
            The Liferay entity ID as a string (numeric IDs are stringified for
            uniform handling in the state database).

        Raises
        ------
        RuntimeError
            On non-recoverable API errors (4xx other than 409, 5xx).
        """

    @abstractmethod
    def entity_exists(
        self,
        entity_type: str,
        external_ref: str,
    ) -> bool:
        """Return ``True`` if an entity with *external_ref* already exists in Liferay.

        Used by the pipeline when ``config.resume`` is ``True`` and the state
        database does not have a record (e.g. the previous run wrote to Liferay
        but crashed before persisting the success record).

        Parameters
        ----------
        entity_type:
            Logical entity type identifier.
        external_ref:
            The ``externalReferenceCode`` to look up.
        """


# ---------------------------------------------------------------------------
# MigrationJob
# ---------------------------------------------------------------------------

@dataclass
class MigrationJob:
    """Captures the outcome of migrating one entity type.

    Attributes
    ----------
    entity_type:
        The entity type that was processed.
    source_count:
        Total number of entities fetched from the source.
    success_count:
        Number of entities successfully created in Liferay.
    fail_count:
        Number of entities that raised an error during map or load.
    skipped_count:
        Number of entities skipped because they were already migrated
        (``state.is_migrated()`` returned ``True``).
    start_time:
        Wall-clock time when ``run_entity_type`` was called.
    end_time:
        Wall-clock time when ``run_entity_type`` returned (``None`` while
        still in progress).
    errors:
        List of per-entity error dicts with keys ``source_id`` and ``error``.
    """

    entity_type: str
    source_count: int = 0
    success_count: int = 0
    fail_count: int = 0
    skipped_count: int = 0
    warn_count: int = 0
    start_time: datetime.datetime = field(
        default_factory=datetime.datetime.utcnow
    )
    end_time: Optional[datetime.datetime] = None
    errors: list[dict[str, str]] = field(default_factory=list)
    warnings: list[dict[str, str]] = field(default_factory=list)

    # ------------------------------------------------------------------
    # Derived helpers
    # ------------------------------------------------------------------

    @property
    def duration_seconds(self) -> Optional[float]:
        """Elapsed wall-clock seconds, or ``None`` if the job is still running."""
        if self.end_time is None:
            return None
        return (self.end_time - self.start_time).total_seconds()

    @property
    def is_complete(self) -> bool:
        """``True`` once ``end_time`` has been set."""
        return self.end_time is not None


# ---------------------------------------------------------------------------
# MigrationPipeline
# ---------------------------------------------------------------------------

class MigrationPipeline:
    """Orchestrates the full Drupal → Liferay ETL loop.

    The pipeline is intentionally free of HTTP and business logic.  It
    delegates all I/O to the injected connectors and transformation to the
    injected mapper.

    Parameters
    ----------
    config:
        Runtime settings (dry_run, resume, output_dir, …).
    source:
        Concrete :class:`SourceConnector` implementation.
    mapper:
        Concrete :class:`FieldMapper` implementation.
    target:
        Concrete :class:`TargetConnector` implementation.
    state_db:
        Open :class:`~migrator.state.MigrationState` instance used for
        progress tracking.

    Example
    -------
    ::

        from migrator.config import load_config
        from migrator.state import MigrationState
        from migrator.pipeline import MigrationPipeline
        from connectors.drupal import DrupalSourceConnector
        from connectors.liferay import LiferayTargetConnector
        from mappers.default import DefaultFieldMapper

        cfg = load_config("config.yaml")
        cfg.ensure_output_dir()

        with MigrationState(cfg.state_db_path) as state:
            pipeline = MigrationPipeline(
                config=cfg,
                source=DrupalSourceConnector(cfg),
                mapper=DefaultFieldMapper(cfg),
                target=LiferayTargetConnector(cfg),
                state_db=state,
            )
            jobs = pipeline.run()
    """

    def __init__(
        self,
        config: MigrationConfig,
        source: SourceConnector,
        mapper: FieldMapper,
        target: TargetConnector,
        state_db: MigrationState,
    ) -> None:
        self._config = config
        self._source = source
        self._mapper = mapper
        self._target = target
        self._state = state_db
        # Counter used to mint fake-but-numeric target IDs in dry-run mode.
        # Kept high enough to never collide with real Liferay primary keys
        # (max bigint in DXP rarely exceeds 10 digits in practice). The
        # mappers downstream cast these via int() to populate FK fields
        # (vocabularyId, parentId, contentStructureId, author IDs, taxonomy
        # category IDs, document IDs) — using strings like ``dry-run-<uuid>``
        # would trip ``invalid literal for int()`` and wreck dry-run runs.
        self._dry_run_id_counter: int = 9_000_000_000

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def run(
        self,
        entity_types: Optional[list[str]] = None,
    ) -> list[MigrationJob]:
        """Execute the full migration (or a subset of entity types).

        Connects to source and target, then iterates through the requested
        entity types in order, calling :meth:`run_entity_type` for each.

        Parameters
        ----------
        entity_types:
            Optional explicit list of entity type identifiers to process.
            When ``None`` the list is discovered from the source via
            ``fetch_entity_types()``.  Pass a list to run only selected types
            (e.g. ``["taxonomy_term", "user"]``).

        Returns
        -------
        list[MigrationJob]
            One :class:`MigrationJob` per processed entity type, in
            processing order.
        """
        logger.info("Connecting to source …")
        self._source.connect()

        if not self._config.dry_run:
            logger.info("Connecting to target …")
            self._target.connect()
        else:
            logger.info("DRY RUN mode — target connector will not be used.")

        if entity_types is None:
            entity_types = self._source.fetch_entity_types()
            logger.info("Discovered %d entity types from source.", len(entity_types))
        else:
            logger.info(
                "Running for %d user-specified entity type(s): %s",
                len(entity_types),
                ", ".join(entity_types),
            )

        jobs: list[MigrationJob] = []
        for et in entity_types:
            logger.info("--- Starting entity type: %s ---", et)
            job = self.run_entity_type(et)
            jobs.append(job)
            logger.info(
                "--- Finished %s: %d ok / %d failed / %d skipped (%.1fs) ---",
                et,
                job.success_count,
                job.fail_count,
                job.skipped_count,
                job.duration_seconds or 0,
            )

        return jobs

    def run_entity_type(self, entity_type: str) -> MigrationJob:
        """Run the ETL loop for a single entity type.

        This method:

        1. Creates a :class:`MigrationJob` to accumulate results.
        2. Reads the last checkpoint from the state DB (if ``resume=True``).
        3. Iterates over raw source entities via
           ``source.fetch_entities(entity_type, since=checkpoint)``.
        4. For each entity:

           a. Checks whether it is already migrated (skip if so and
              ``resume=True``).
           b. Calls ``mapper.map()`` to transform the entity.
           c. Calls ``target.create_entity()`` to write to Liferay (skipped
              in dry-run mode).
           d. Calls ``state.record_success()`` or ``state.record_failure()``.
           e. Calls ``state.set_checkpoint()`` after every entity so the run
              can be resumed mid-type.

        Parameters
        ----------
        entity_type:
            Logical entity type identifier to process.

        Returns
        -------
        MigrationJob
            Completed job with final counts and error list.
        """
        job = MigrationJob(entity_type=entity_type)

        # Determine resume checkpoint
        checkpoint: Optional[str] = None
        if self._config.resume:
            checkpoint = self._state.get_checkpoint(entity_type)
            if checkpoint:
                logger.info(
                    "Resuming %s from checkpoint: %s", entity_type, checkpoint
                )

        # Query total for progress bar (best-effort; None shows a spinner)
        total: Optional[int] = self._source.count_entities(entity_type, since=checkpoint)

        # Fetch entities from source
        raw_iter = self._source.fetch_entities(entity_type, since=checkpoint)

        # Wrap in a progress bar
        show_progress = _HAS_TQDM and not getattr(self._config, "no_progress", False)
        if show_progress:
            pbar = _tqdm(  # type: ignore[assignment]
                raw_iter,
                desc=entity_type,
                total=total,
                unit="item",
                leave=True,
            )
        else:
            pbar = raw_iter  # type: ignore[assignment]

        for raw_entity in pbar:
            job.source_count += 1
            source_id = self._extract_source_id(raw_entity)

            # ----------------------------------------------------------
            # Skip check (resume mode)
            # ----------------------------------------------------------
            if self._config.resume and self._state.is_migrated(
                entity_type, source_id
            ):
                job.skipped_count += 1
                logger.debug("Skipping already-migrated %s/%s", entity_type, source_id)
                if show_progress:
                    pbar.set_postfix(  # type: ignore[union-attr]
                        ok=job.success_count, fail=job.fail_count,
                        skip=job.skipped_count, warn=job.warn_count,
                        refresh=False,
                    )
                continue

            # ----------------------------------------------------------
            # Transform — catch MigrationWarning separately from hard errors
            # ----------------------------------------------------------
            pending_warnings: list[str] = []
            try:
                mapped = self._mapper.map(raw_entity, entity_type)
            except MigrationWarning as wexc:
                # Mapper signals a partial/degraded mapping — still migrate
                if len(wexc.args) >= 2:
                    mapped, warn_msg = wexc.args[0], str(wexc.args[1])
                else:
                    mapped, warn_msg = {}, str(wexc)
                pending_warnings.append(warn_msg)
                logger.debug(
                    "WARN map %s/%s: %s", entity_type, source_id, warn_msg
                )
            except Exception as exc:  # noqa: BLE001
                error_msg = f"Mapping error: {exc}"
                logger.warning("FAIL map %s/%s: %s", entity_type, source_id, exc)
                job.fail_count += 1
                job.errors.append({"source_id": source_id, "error": error_msg})
                self._state.record_failure(entity_type, source_id, error_msg)
                if show_progress:
                    pbar.set_postfix(  # type: ignore[union-attr]
                        ok=job.success_count, fail=job.fail_count,
                        skip=job.skipped_count, warn=job.warn_count,
                        refresh=False,
                    )
                continue

            # ----------------------------------------------------------
            # Load
            # ----------------------------------------------------------
            external_ref = str(mapped.get("externalReferenceCode", f"drupal-{source_id}"))

            if self._config.dry_run:
                # Mint a numeric placeholder so downstream mappers that cast
                # this id to int (FK fields) don't blow up. See __init__.
                self._dry_run_id_counter += 1
                target_id = str(self._dry_run_id_counter)
                logger.debug(
                    "DRY RUN: would create %s/%s (erc=%s, fake_id=%s)",
                    entity_type, source_id, external_ref, target_id,
                )
            else:
                try:
                    target_id = self._target.create_entity(entity_type, mapped)
                except Exception as exc:  # noqa: BLE001
                    error_msg = f"Load error: {exc}"
                    logger.warning(
                        "FAIL load %s/%s: %s", entity_type, source_id, exc
                    )
                    job.fail_count += 1
                    job.errors.append({"source_id": source_id, "error": error_msg})
                    self._state.record_failure(entity_type, source_id, error_msg)
                    if show_progress:
                        pbar.set_postfix(  # type: ignore[union-attr]
                            ok=job.success_count, fail=job.fail_count,
                            skip=job.skipped_count, warn=job.warn_count,
                            refresh=False,
                        )
                    continue

            # ----------------------------------------------------------
            # Persist success, warnings, and advance checkpoint
            # ----------------------------------------------------------
            self._state.record_success(entity_type, source_id, target_id, external_ref)
            job.success_count += 1

            for w in pending_warnings:
                self._state.record_warning(entity_type, source_id, w)
                job.warn_count += 1
                job.warnings.append({"source_id": source_id, "warning": w})

            if not getattr(self._config, "no_progress", False) and job.source_count % 50 == 0:
                logger.info(
                    "%s: %d ok / %d fail / %d skip / %d warn",
                    entity_type, job.success_count, job.fail_count,
                    job.skipped_count, job.warn_count,
                )

            # Advance checkpoint to the entity's own timestamp when available
            new_checkpoint = self._extract_timestamp(raw_entity)
            if new_checkpoint:
                self._state.set_checkpoint(entity_type, new_checkpoint)

            if show_progress:
                pbar.set_postfix(  # type: ignore[union-attr]
                    ok=job.success_count, fail=job.fail_count,
                    skip=job.skipped_count, warn=job.warn_count,
                    refresh=False,
                )

        job.end_time = datetime.datetime.utcnow()
        return job

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_source_id(entity: dict[str, Any]) -> str:
        """Best-effort extraction of a stable source identifier.

        Checks common Drupal JSON:API id fields in priority order:
        ``id`` (UUID), ``attributes.drupal_internal__nid``,
        ``attributes.drupal_internal__tid``, ``attributes.drupal_internal__uid``.

        Falls back to a string representation of the entity index if none are
        found.
        """
        if "id" in entity:
            return str(entity["id"])
        attrs = entity.get("attributes", {})
        for key in (
            "drupal_internal__nid",
            "drupal_internal__tid",
            "drupal_internal__uid",
            "drupal_internal__fid",
        ):
            if key in attrs:
                return str(attrs[key])
        # Last resort — use the whole entity repr truncated
        return str(hash(str(entity)))[:16]

    @staticmethod
    def _extract_timestamp(entity: dict[str, Any]) -> Optional[str]:
        """Try to extract an ISO 8601 timestamp for checkpointing.

        Checks ``attributes.changed`` then ``attributes.created``
        (standard Drupal JSON:API fields).
        """
        attrs = entity.get("attributes", {})
        return attrs.get("changed") or attrs.get("created") or None
