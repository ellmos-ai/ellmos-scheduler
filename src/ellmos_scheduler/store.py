from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePath
from typing import Any, Iterator, Sequence
from urllib.parse import quote

from .authorities import DEFAULT_AUTHORITY_REGISTRY, AuthorityResolverRegistry
from .context import ExecutionContext
from .dispatch import DISPATCH_SCHEMA
from .schedules import coalesced_interval, next_after, once_at, validate_misfire_policy
from .events import EVENT_SCHEMA, event_job_allowed
from .definitions import DEFINITION_SCHEMA, definition_job_allowed, consume_terminal_once


UTC = timezone.utc


class JobPolicyConflict(RuntimeError):
    """A versioned policy change conflicts with its snapshot or an active claim."""


class RunStateConflict(RuntimeError):
    """A conditional run transition cannot proceed in its current state or lease."""

    def __init__(self, message: str, *, observed_status: str | None):
        super().__init__(message)
        self.observed_status = observed_status


def _run_conflict(conn: sqlite3.Connection, run_id: str, message: str) -> RunStateConflict:
    # Read under the same transaction as the failed conditional UPDATE.
    row = conn.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    return RunStateConflict(message, observed_status=str(row["status"]) if row else None)


def _readonly_uri(path: PurePath) -> str:
    uri = path.as_uri()
    if path.drive.startswith("\\\\"):
        # Keep UNC slashes in the decoded filename, not in URI authority.
        # SQLite rejects non-localhost authorities in its default build.
        uri = "file:%2F%2F" + quote(path.as_posix()[2:], safe="/:")
    return uri + "?mode=ro"


def _private_directory(path: Path) -> None:
    """Create each missing parent privately without chmod on existing directories."""
    try:
        path.mkdir(mode=0o700)
    except FileNotFoundError:
        _private_directory(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)
    except FileExistsError:
        if not path.is_dir():
            raise


def iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _utc_order_key(value: str) -> str:
    """Compare precise UTC instants without rewriting legacy stored timestamps."""
    return parse_iso(value).isoformat(timespec="microseconds")


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    schedule_json TEXT NOT NULL,
    executor TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    generation INTEGER NOT NULL DEFAULT 1,
    exhausted INTEGER NOT NULL DEFAULT 0,
    next_due_at TEXT NOT NULL,
    lease_seconds INTEGER NOT NULL DEFAULT 900,
    timeout_seconds INTEGER NOT NULL DEFAULT 600,
    authorities_json TEXT NOT NULL DEFAULT '[]',
    misfire_policy TEXT NOT NULL DEFAULT 'replay',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(id),
    scheduled_for TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 1,
    claimed_by TEXT NOT NULL,
    lease_expires_at TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    exit_code INTEGER,
    output TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    authority_receipt_json TEXT NOT NULL DEFAULT '[]',
    authority_set_sha256 TEXT,
    authority_error TEXT NOT NULL DEFAULT '',
    misfire_policy TEXT NOT NULL DEFAULT 'replay',
    coalesced_from TEXT,
    coalesced_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_runs_job_time ON runs(job_id, scheduled_for DESC);
CREATE TABLE IF NOT EXISTS controls (
    scope TEXT PRIMARY KEY,
    paused INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    steer_message TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


SCHEMA += EVENT_SCHEMA + DEFINITION_SCHEMA


class SchedulerStore:
    def __init__(
        self,
        path: str | Path,
        *,
        authority_registry: AuthorityResolverRegistry | None = None,
    ):
        self.path = Path(path).expanduser()
        self.authority_registry = authority_registry or DEFAULT_AUTHORITY_REGISTRY

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        if os.name == "posix" and str(self.path) != ":memory:":
            _private_directory(self.path.parent)
            try:
                descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass  # Preserve existing state and any explicitly configured sharing policy.
            else:
                os.close(descriptor)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path)
        conn.create_function("scheduler_utc", 1, _utc_order_key, deterministic=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Inspect existing state without creating or migrating the database."""
        if str(self.path) == ":memory:":
            raise sqlite3.OperationalError("in-memory state has no persistent inspection connection")
        conn = sqlite3.connect(_readonly_uri(self.path.resolve()), uri=True)
        try:
            conn.create_function("scheduler_utc", 1, _utc_order_key, deterministic=True)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.execute("BEGIN")
            yield conn
        finally:
            conn.close()

    def init(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            conn.executescript(DISPATCH_SCHEMA)
            self._migrate_schema(conn)

    @staticmethod
    def _migrate_schema(conn: sqlite3.Connection) -> None:
        """Add authority fields to 0.1.x databases without rewriting existing rows."""
        job_columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(jobs)")}
        if "exhausted" not in job_columns:
            conn.execute("ALTER TABLE jobs ADD COLUMN exhausted INTEGER NOT NULL DEFAULT 0")
        if "authorities_json" not in job_columns:
            conn.execute("ALTER TABLE jobs ADD COLUMN authorities_json TEXT NOT NULL DEFAULT '[]'")
        if "misfire_policy" not in job_columns:
            conn.execute("ALTER TABLE jobs ADD COLUMN misfire_policy TEXT NOT NULL DEFAULT 'replay'")
        run_columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(runs)")}
        additions = {
            "authority_receipt_json": ("TEXT NOT NULL DEFAULT '[]'"),
            "authority_set_sha256": "TEXT",
            "authority_error": "TEXT NOT NULL DEFAULT ''",
            "misfire_policy": "TEXT NOT NULL DEFAULT 'replay'",
            "coalesced_from": "TEXT",
            "coalesced_count": "INTEGER NOT NULL DEFAULT 0",
        }
        for name, definition in additions.items():
            if name not in run_columns:
                conn.execute(f"ALTER TABLE runs ADD COLUMN {name} {definition}")

    def add_job(
        self,
        job_id: str,
        schedule: dict[str, Any],
        executor: str,
        payload: dict[str, Any],
        *,
        now: datetime | None = None,
        enabled: bool = True,
        next_due_at: datetime | None = None,
        lease_seconds: int = 900,
        timeout_seconds: int = 600,
        authorities: list[dict[str, Any]] | None = None,
        misfire_policy: str = "replay",
    ) -> None:
        validate_misfire_policy(schedule, misfire_policy)
        now = (now or datetime.now(UTC)).astimezone(UTC)
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if schedule.get("kind") == "once":
            instant = once_at(schedule)
            if next_due_at is not None and (
                next_due_at.tzinfo is None or next_due_at.utcoffset() is None or next_due_at.astimezone(UTC) != instant
            ):
                raise ValueError("once next_due_at must match its timezone-aware at")
            next_due_at = instant
        due = next_after(schedule, now) if next_due_at is None else next_due_at.astimezone(UTC)
        authority_specs = self.authority_registry.validate_specs(authorities)
        stamp = iso(now)
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs(
                    id, schedule_json, executor, payload_json, enabled, next_due_at,
                    lease_seconds, timeout_seconds, authorities_json, created_at,
                    updated_at, misfire_policy
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    json.dumps(schedule, sort_keys=True),
                    executor,
                    json.dumps(payload, sort_keys=True),
                    int(enabled),
                    iso(due),
                    lease_seconds,
                    timeout_seconds,
                    json.dumps(authority_specs, ensure_ascii=False, sort_keys=True),
                    stamp,
                    stamp,
                    misfire_policy,
                ),
            )

    def set_misfire_policy(
        self,
        job_id: str,
        policy: str,
        *,
        expected_generation: int,
        expected_policy: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """CAS the policy, preserving schedule anchors and all run history.

        The caller must read a current job snapshot. A policy/authority edit
        invalidates that generation. Claimed and running attempts with a lease
        valid at *now* prohibit the change, including at exact lease expiry.
        Expired attempts are left for claim_due's normal abandonment/retry path.
        """
        if type(expected_generation) is not int or expected_generation < 1:
            raise ValueError("expected_generation must be a positive integer")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Observe production time only after obtaining the writer lock.
            stamp = iso(now or datetime.now(UTC))
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            if row["generation"] != expected_generation or row["misfire_policy"] != expected_policy:
                raise JobPolicyConflict("stale_job_policy")
            validate_misfire_policy(json.loads(row["schedule_json"]), policy)
            active = conn.execute(
                """SELECT 1 FROM runs WHERE job_id = ? AND status IN ('claimed', 'running')
                   AND scheduler_utc(lease_expires_at) >= scheduler_utc(?) LIMIT 1""",
                (job_id, stamp),
            ).fetchone()
            if active:
                raise JobPolicyConflict("active_claim")
            if policy != row["misfire_policy"]:
                changed = conn.execute(
                    """UPDATE jobs SET misfire_policy = ?, generation = generation + 1, updated_at = ?
                       WHERE id = ? AND generation = ? AND misfire_policy = ?""",
                    (policy, stamp, job_id, expected_generation, expected_policy),
                )
                if changed.rowcount != 1:
                    raise JobPolicyConflict("stale_job_policy")
            return dict(conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())

    def list_jobs(self) -> list[dict[str, Any]]:
        with self.read_connection() as conn:
            rows = conn.execute("SELECT * FROM jobs ORDER BY id").fetchall()
        return [dict(row) for row in rows]

    def set_enabled(self, job_id: str, enabled: bool, *, now: datetime | None = None) -> None:
        stamp = iso(now or datetime.now(UTC))
        with self.connect() as conn:
            result = conn.execute(
                "UPDATE jobs SET enabled = ?, updated_at = ? WHERE id = ?",
                (int(enabled), stamp, job_id),
            )
            if result.rowcount != 1:
                raise KeyError(job_id)

    def set_authorities(
        self,
        job_id: str,
        authorities: list[dict[str, Any]],
        *,
        now: datetime | None = None,
    ) -> None:
        specs = self.authority_registry.validate_specs(authorities)
        stamp = iso(now or datetime.now(UTC))
        with self.connect() as conn:
            result = conn.execute(
                """
                UPDATE jobs
                SET authorities_json = ?, generation = generation + 1, updated_at = ?
                WHERE id = ?
                """,
                (
                    json.dumps(specs, ensure_ascii=False, sort_keys=True),
                    stamp,
                    job_id,
                ),
            )
            if result.rowcount != 1:
                raise KeyError(job_id)

    def set_pause(
        self,
        scope: str,
        paused: bool,
        reason: str = "",
        *,
        now: datetime | None = None,
    ) -> None:
        stamp = iso(now or datetime.now(UTC))
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO controls(scope, paused, reason, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(scope) DO UPDATE SET
                    paused = excluded.paused,
                    reason = excluded.reason,
                    updated_at = excluded.updated_at
                """,
                (scope, int(paused), reason, stamp),
            )

    def is_paused(self, conn: sqlite3.Connection, job_id: str) -> bool:
        rows = conn.execute(
            "SELECT paused FROM controls WHERE scope IN ('global', ?)",
            (f"job:{job_id}",),
        ).fetchall()
        return any(row["paused"] for row in rows)

    @staticmethod
    def _run_id(job_id: str, generation: int, scheduled_for: str, attempt: int) -> str:
        material = f"{job_id}|{generation}|{scheduled_for}|{attempt}".encode("utf-8")
        return hashlib.sha256(material).hexdigest()

    def _restore_coalesced_cursors(
        self, conn: sqlite3.Connection, targets: tuple[str, ...], now: datetime
    ) -> None:
        """Recover admission high-water after a legacy replay cursor rewind.

        Only native admissions establish this lower bound; no unclaimed interval
        is skipped here. Recovery is part of claim_due, never the policy CAS.
        Retries have their own selection and cannot move this cursor backwards.
        """
        target_clause = " AND jobs.id IN (" + ", ".join("?" for _ in targets) + ")" if targets else ""
        rows = conn.execute(
            f"""SELECT jobs.*, MAX(scheduler_utc(r.scheduled_for)) AS admitted_through
                FROM jobs JOIN runs r ON r.job_id = jobs.id
                WHERE jobs.enabled = 1 AND jobs.misfire_policy = 'coalesce_latest'
                {target_clause} GROUP BY jobs.id""",
            targets,
        ).fetchall()
        for row in rows:
            if self.is_paused(conn, row["id"]):
                continue
            schedule = json.loads(row["schedule_json"])
            validate_misfire_policy(schedule, row["misfire_policy"])
            high_water = next_after(schedule, parse_iso(row["admitted_through"]))
            if high_water > parse_iso(row["next_due_at"]):
                conn.execute(
                    "UPDATE jobs SET next_due_at = ?, updated_at = ? WHERE id = ?",
                    (iso(high_water), iso(now), row["id"]),
                )

    def claim_due(
        self,
        worker_id: str,
        *,
        now: datetime | None = None,
        limit: int = 20,
        job_ids: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        if job_ids is None:
            targets: tuple[str, ...] = ()
        else:
            if isinstance(job_ids, (str, bytes)):
                raise ValueError("job_ids must be a sequence of job IDs")
            values = tuple(job_ids)
            if not values or any(not isinstance(job_id, str) or not job_id.strip() for job_id in values):
                raise ValueError("job_ids must contain non-empty strings")
            targets = tuple(dict.fromkeys(values))
        placeholders = ", ".join("?" for _ in targets)
        run_target_clause = f" AND job_id IN ({placeholders})" if targets else ""
        job_target_clause = f" AND id IN ({placeholders})" if targets else ""
        now = (now or datetime.now(UTC)).astimezone(UTC)
        claimed: list[dict[str, Any]] = []
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            expired = conn.execute(
                f"""
                SELECT job_id, scheduled_for
                FROM runs
                WHERE status IN ('claimed', 'running') AND scheduler_utc(lease_expires_at) < scheduler_utc(?)
                {run_target_clause}
                """,
                (iso(now), *targets),
            ).fetchall()
            conn.execute(
                f"""
                UPDATE runs
                SET status = 'abandoned', finished_at = ?
                WHERE status IN ('claimed', 'running') AND scheduler_utc(lease_expires_at) < scheduler_utc(?)
                {run_target_clause}
                """,
                (iso(now), iso(now), *targets),
            )
            for expired_run in expired:
                current = conn.execute(
                    "SELECT next_due_at, exhausted, misfire_policy FROM jobs WHERE id = ?",
                    (expired_run["job_id"],),
                ).fetchone()
                if current and current["misfire_policy"] != "coalesce_latest" and (
                    current["exhausted"] or parse_iso(expired_run["scheduled_for"]) < parse_iso(current["next_due_at"])
                ):
                    conn.execute(
                        "UPDATE jobs SET next_due_at = ?, exhausted = 0, updated_at = ? WHERE id = ?",
                        (expired_run["scheduled_for"], iso(now), expired_run["job_id"]),
                    )
            self._restore_coalesced_cursors(conn, targets, now)
            rows = conn.execute(
                f"""
                SELECT jobs.*, retries.retry_at AS pending_retry_at FROM jobs
                LEFT JOIN (
                    SELECT r.job_id, MIN(scheduler_utc(r.scheduled_for)) AS retry_at
                    FROM runs r WHERE r.status = 'abandoned' AND NOT EXISTS (
                        SELECT 1 FROM runs newer WHERE newer.job_id = r.job_id
                        AND newer.scheduled_for = r.scheduled_for AND newer.attempt > r.attempt
                    ) GROUP BY r.job_id
                ) retries ON retries.job_id = jobs.id AND jobs.misfire_policy = 'coalesce_latest'
                WHERE enabled = 1 AND exhausted = 0 AND (
                    scheduler_utc(next_due_at) <= scheduler_utc(?) OR retries.retry_at <= scheduler_utc(?))
                AND (misfire_policy != 'coalesce_latest' OR NOT EXISTS (
                    SELECT 1 FROM runs active WHERE active.job_id=jobs.id
                    AND active.status IN ('claimed','running')
                    AND scheduler_utc(active.lease_expires_at)>=scheduler_utc(?)))
                AND NOT EXISTS (
                    SELECT 1 FROM event_deliveries d JOIN event_triggers t ON t.id=d.trigger_id
                    WHERE d.job_id=jobs.id AND (t.enabled=0 OR EXISTS (
                        SELECT 1 FROM controls c WHERE c.paused=1
                        AND c.scope IN ('global', 'trigger:' || t.id))))
                AND NOT EXISTS (
                    SELECT 1 FROM agent_trigger_jobs m JOIN agent_trigger_definitions d
                    ON d.id=m.definition_id WHERE m.job_id=jobs.id AND (
                        d.deleted=1 OR d.enabled=0 OR d.revision!=m.revision OR EXISTS (
                            SELECT 1 FROM controls c WHERE c.paused=1
                            AND c.scope IN ('global','definition:' || d.id)) OR EXISTS (
                            SELECT 1 FROM runs ar JOIN agent_trigger_jobs am ON am.job_id=ar.job_id
                            WHERE am.definition_id=d.id AND ar.status IN ('claimed','running')
                            AND scheduler_utc(ar.lease_expires_at)>=scheduler_utc(?))))
                {job_target_clause}
                ORDER BY COALESCE(retries.retry_at, scheduler_utc(next_due_at)), jobs.id
                LIMIT ?
                """,
                (iso(now), iso(now), iso(now), iso(now), *targets, limit),
            ).fetchall()
            for row in rows:
                if (self.is_paused(conn, row["id"]) or not event_job_allowed(conn, row["id"])
                        or not definition_job_allowed(conn, row["id"], now=iso(now))):
                    continue
                scheduled_for = row["next_due_at"]
                schedule = json.loads(row["schedule_json"])
                policy = row["misfire_policy"]
                validate_misfire_policy(schedule, policy)
                coalesced_from, coalesced_count = None, 0
                if row["pending_retry_at"] is not None:
                    previous = conn.execute(
                        """SELECT * FROM runs WHERE job_id = ? AND scheduler_utc(scheduled_for) = ?
                           ORDER BY attempt DESC LIMIT 1""",
                        (row["id"], row["pending_retry_at"]),
                    ).fetchone()
                else:
                    previous = conn.execute(
                        """SELECT * FROM runs WHERE job_id = ? AND scheduled_for = ?
                           ORDER BY attempt DESC LIMIT 1""",
                        (row["id"], scheduled_for),
                    ).fetchone()
                retrying = previous is not None and previous["status"] == "abandoned"
                if retrying:
                    scheduled_for = previous["scheduled_for"]
                    # A claim was already admitted for this occurrence. Retry it
                    # exactly, even if the policy changed after its lease expired.
                    policy = previous["misfire_policy"]
                    coalesced_from = previous["coalesced_from"]
                    coalesced_count = previous["coalesced_count"]
                elif policy == "coalesce_latest":
                    latest, coalesced_count = coalesced_interval(schedule, parse_iso(scheduled_for), now)
                    coalesced_from = scheduled_for if coalesced_count else None
                    scheduled_for = iso(latest)
                attempt_row = conn.execute(
                    "SELECT COUNT(*) AS count FROM runs WHERE job_id = ? AND scheduled_for = ?",
                    (row["id"], scheduled_for),
                ).fetchone()
                attempt = int(attempt_row["count"]) + 1
                run_id = self._run_id(row["id"], row["generation"], scheduled_for, attempt)
                lease_expires = now + timedelta(seconds=row["lease_seconds"])
                conn.execute(
                    """
                    INSERT INTO runs(
                        run_id, job_id, scheduled_for, attempt, claimed_by,
                        lease_expires_at, status, misfire_policy, coalesced_from, coalesced_count
                    ) VALUES (?, ?, ?, ?, ?, ?, 'claimed', ?, ?, ?)
                    """,
                    (
                        run_id,
                        row["id"],
                        scheduled_for,
                        attempt,
                        worker_id,
                        iso(lease_expires),
                        policy,
                        coalesced_from,
                        coalesced_count,
                    ),
                )
                next_due = next_after(schedule, parse_iso(scheduled_for))
                next_due_text = iso(next_due) if next_due is not None else scheduled_for
                if row["misfire_policy"] == "coalesce_latest" and retrying:
                    next_due_text = row["next_due_at"]
                conn.execute(
                    "UPDATE jobs SET next_due_at = ?, exhausted = ?, updated_at = ? WHERE id = ?",
                    (
                        next_due_text,
                        int(next_due is None),
                        iso(now),
                        row["id"],
                    ),
                )
                item = dict(row)
                item.pop("pending_retry_at")
                item.update(
                    {
                        "run_id": run_id,
                        "scheduled_for": scheduled_for,
                        "attempt": attempt,
                        "lease_expires_at": iso(lease_expires),
                        "misfire_policy": policy,
                        "coalesced_from": coalesced_from,
                        "coalesced_count": coalesced_count,
                    }
                )
                claimed.append(item)
            conn.execute(
                """
                INSERT INTO meta(key, value) VALUES ('last_tick_at', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (iso(now),),
            )
        return claimed

    def start_run(self, run_id: str, *, now: datetime | None = None) -> None:
        self._admit_run(run_id, now=now)

    def start_run_context(self, run_id: str, *, worker_id: str,
                          now: datetime | None = None) -> ExecutionContext:
        """Admit this worker's claim and return metadata from that same transaction."""
        if not isinstance(worker_id, str) or not worker_id:
            raise ValueError("worker_id required")
        return self._admit_run(run_id, claimed_by=worker_id, now=now)

    def _admit_run(self, run_id: str, *, claimed_by: str | None = None,
                   now: datetime | None = None) -> ExecutionContext | None:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            event_run = conn.execute(
                "SELECT r.job_id, j.enabled FROM runs r JOIN jobs j ON j.id=r.job_id "
                "JOIN event_deliveries d ON d.job_id=j.id WHERE r.run_id=?", (run_id,)).fetchone()
            if event_run and (not event_run["enabled"]
                              or self.is_paused(conn, event_run["job_id"])
                              or not event_job_allowed(conn, event_run["job_id"])):
                raise _run_conflict(conn, run_id, "event trigger disabled or paused")
            definition_run = conn.execute("SELECT r.job_id,j.enabled FROM runs r JOIN jobs j ON j.id=r.job_id "
                "JOIN agent_trigger_jobs m ON m.job_id=j.id WHERE r.run_id=?", (run_id,)).fetchone()
            admission_now = iso(now or datetime.now(UTC))
            if definition_run and (not definition_run["enabled"] or self.is_paused(conn, definition_run["job_id"])
                    or not definition_job_allowed(conn, definition_run["job_id"], now=admission_now, run_id=run_id)):
                raise _run_conflict(conn, run_id, "agent trigger changed, disabled, deleted, paused or busy")
            # A busy writer may outlive the lease; observe the real clock only
            # after obtaining admission's write transaction, unless explicitly injected.
            stamp = iso(now or datetime.now(UTC))
            result = conn.execute(
                """UPDATE runs SET status = 'running', started_at = ?
                WHERE run_id = ? AND status = 'claimed'
                  AND scheduler_utc(lease_expires_at) >= scheduler_utc(?)
                  AND (? IS NULL OR claimed_by = ?)""",
                (stamp, run_id, stamp, claimed_by, claimed_by),
            )
            if result.rowcount != 1:
                raise _run_conflict(conn, run_id, f"run cannot start: {run_id}")
            if claimed_by is not None:
                row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
                return ExecutionContext(
                    job_id=row["job_id"], scheduled_for=iso(parse_iso(row["scheduled_for"])),
                    run_id=row["run_id"], attempt=row["attempt"], claimed_by=row["claimed_by"],
                    lease_expires_at=iso(parse_iso(row["lease_expires_at"])),
                    started_at=iso(parse_iso(row["started_at"])),
                )
        return None

    def record_authority_receipt(
        self,
        run_id: str,
        receipts: list[dict[str, Any]] | tuple[dict[str, Any], ...],
        set_sha256: str,
        *,
        error: str = "",
    ) -> None:
        with self.connect() as conn:
            result = conn.execute(
                """
                UPDATE runs
                SET authority_receipt_json = ?, authority_set_sha256 = ?,
                    authority_error = ?
                WHERE run_id = ? AND status = 'claimed'
                """,
                (
                    json.dumps(
                        list(receipts),
                        ensure_ascii=False,
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                    set_sha256,
                    error,
                    run_id,
                ),
            )
            if result.rowcount != 1:
                raise _run_conflict(conn, run_id, f"authority receipt cannot be recorded for run: {run_id}")

    def fail_claimed_run(
        self,
        run_id: str,
        *,
        error: str,
        now: datetime | None = None,
    ) -> None:
        stamp = iso(now or datetime.now(UTC))
        with self.connect() as conn:
            result = conn.execute(
                """
                UPDATE runs
                SET status = 'failed', finished_at = ?, error = ?
                WHERE run_id = ? AND status = 'claimed'
                """,
                (stamp, error[-20000:], run_id),
            )
            if result.rowcount != 1:
                raise _run_conflict(conn, run_id, f"claimed run cannot fail: {run_id}")
            consume_terminal_once(conn, run_id)

    def finish_run(
        self,
        run_id: str,
        status: str,
        *,
        exit_code: int | None = None,
        output: str = "",
        error: str = "",
        now: datetime | None = None,
        elapsed: timedelta | None = None,
    ) -> None:
        """Finish a running attempt using an explicit time or measured executor duration."""
        if status not in {"succeeded", "failed", "timed_out"}:
            raise ValueError(status)
        if elapsed is not None and (now is not None or elapsed < timedelta(0)):
            raise ValueError("elapsed must be nonnegative and cannot be combined with now")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if elapsed is not None:
                row = conn.execute(
                    "SELECT started_at FROM runs WHERE run_id = ? AND status = 'running'",
                    (run_id,),
                ).fetchone()
                if row is None or row["started_at"] is None:
                    raise _run_conflict(conn, run_id, f"run cannot finish: {run_id}")
                now = parse_iso(row["started_at"]) + elapsed
            stamp = iso(now or datetime.now(UTC))
            result = conn.execute(
                """
                UPDATE runs SET status = ?, finished_at = ?, exit_code = ?,
                    output = ?, error = ?
                WHERE run_id = ? AND status = 'running'
                """,
                (status, stamp, exit_code, output[-20000:], error[-20000:], run_id),
            )
            if result.rowcount != 1:
                raise _run_conflict(conn, run_id, f"run cannot finish: {run_id}")
            consume_terminal_once(conn, run_id)

    def recent_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY scheduler_utc(scheduled_for) DESC, attempt DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def authority_receipt(self, run_id: str) -> dict[str, Any]:
        with self.read_connection() as conn:
            row = conn.execute(
                """
                SELECT run_id, job_id, scheduled_for, status,
                    authority_receipt_json, authority_set_sha256, authority_error
                FROM runs
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
        if row is None:
            raise KeyError(run_id)
        result = dict(row)
        result["authorities"] = json.loads(result.pop("authority_receipt_json"))
        return result

    def latest_runs_by_job(self) -> dict[str, dict[str, Any]]:
        with self.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT r.*
                FROM runs r
                WHERE r.run_id = (
                    SELECT latest.run_id
                    FROM runs latest
                    WHERE latest.job_id = r.job_id
                    ORDER BY scheduler_utc(latest.scheduled_for) DESC, latest.attempt DESC
                    LIMIT 1
                )
                """
            ).fetchall()
        return {str(row["job_id"]): dict(row) for row in rows}

    def latest_successful_runs_by_job(self) -> dict[str, dict[str, Any]]:
        """Return each job's latest success by completion time in one read pass.

        Store-written timestamps are normalized to UTC ISO values. If completion
        times tie, scheduled time, attempt, and run ID provide stable ordering.
        """
        ranked: dict[str, tuple[tuple[datetime, datetime, int, str], dict[str, Any]]] = {}
        with self.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT r.*
                FROM runs r
                WHERE r.status = 'succeeded' AND r.finished_at IS NOT NULL
                """
            )
            for row in rows:
                run = dict(row)
                job_id = str(run["job_id"])
                rank = (
                    parse_iso(str(run["finished_at"])),
                    parse_iso(str(run["scheduled_for"])),
                    int(run["attempt"]),
                    str(run["run_id"]),
                )
                previous = ranked.get(job_id)
                if previous is None or rank > previous[0]:
                    ranked[job_id] = (rank, run)
        return {job_id: run for job_id, (_, run) in ranked.items()}

    def status(self) -> dict[str, Any]:
        with self.read_connection() as conn:
            jobs = conn.execute("SELECT COUNT(*) total, SUM(enabled) enabled FROM jobs").fetchone()
            runs = conn.execute(
                """
                SELECT COUNT(*) total,
                    SUM(CASE WHEN status = 'succeeded' THEN 1 ELSE 0 END) succeeded,
                    SUM(CASE WHEN status IN ('failed', 'timed_out') THEN 1 ELSE 0 END) failed,
                    SUM(CASE WHEN status IN ('claimed', 'running') THEN 1 ELSE 0 END) active
                FROM runs
                """
            ).fetchone()
            control = conn.execute("SELECT paused, reason FROM controls WHERE scope = 'global'").fetchone()
            tick = conn.execute("SELECT value FROM meta WHERE key = 'last_tick_at'").fetchone()
        return {
            "database": str(self.path),
            "jobs": {
                "total": jobs["total"] or 0,
                "enabled": jobs["enabled"] or 0,
            },
            "runs": {
                "total": runs["total"] or 0,
                "succeeded": runs["succeeded"] or 0,
                "failed": runs["failed"] or 0,
                "active": runs["active"] or 0,
            },
            "control": {
                "paused": bool(control["paused"]) if control else False,
                "reason": control["reason"] if control else "",
            },
            "last_tick_at": tick["value"] if tick else None,
        }
