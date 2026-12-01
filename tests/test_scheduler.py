from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from ellmos_scheduler.cli import parser
from ellmos_scheduler import service as service_module
from ellmos_scheduler import store as store_module
from ellmos_scheduler.authorities import AuthorityResolution, AuthorityResolverRegistry
from ellmos_scheduler.executors import ExecutionResult, ExecutorRegistry, command_executor
from ellmos_scheduler.schedules import next_after
from ellmos_scheduler.service import SchedulerService
from ellmos_scheduler.store import SchedulerStore, parse_iso


UTC = timezone.utc


def test_tick_cli_accepts_repeatable_job_filter():
    args = parser().parse_args(
        ["tick", "--job", "a", "--job", "b", "--require-authorities", "--json"]
    )
    assert args.job_ids == ["a", "b"]
    assert args.require_authorities is True
    assert args.json is True


@pytest.mark.parametrize("job_id", ["", "   "])
def test_tick_cli_rejects_empty_job_filter(job_id):
    with pytest.raises(SystemExit, match="2"):
        parser().parse_args(["tick", "--job", job_id])


def test_interval_schedule():
    after = datetime(2026, 7, 27, 10, 0, tzinfo=UTC)
    assert next_after({"kind": "interval", "seconds": 90}, after) == datetime(
        2026, 7, 27, 10, 1, 30, tzinfo=UTC
    )


def test_daily_schedule_in_timezone():
    after = datetime(2026, 7, 27, 6, 30, tzinfo=UTC)
    result = next_after(
        {"kind": "daily", "time": "09:00", "timezone": "Europe/Berlin"}, after
    )
    assert result == datetime(2026, 7, 27, 7, 0, tzinfo=UTC)


def test_cron_schedule():
    after = datetime(2026, 7, 27, 10, 7, tzinfo=UTC)
    result = next_after(
        {"kind": "cron", "expression": "*/15 * * * *", "timezone": "UTC"}, after
    )
    assert result == datetime(2026, 7, 27, 10, 15, tzinfo=UTC)


def test_cron_accepts_seven_as_sunday():
    after = datetime(2026, 8, 1, 10, 0, tzinfo=UTC)
    result = next_after(
        {"kind": "cron", "expression": "0 9 * * 7", "timezone": "UTC"}, after
    )
    assert result == datetime(2026, 8, 2, 9, 0, tzinfo=UTC)


def test_cron_step_with_explicit_start():
    after = datetime(2026, 7, 27, 10, 0, tzinfo=UTC)
    result = next_after(
        {"kind": "cron", "expression": "1/15 * * * *", "timezone": "UTC"}, after
    )
    assert result == datetime(2026, 7, 27, 10, 1, tzinfo=UTC)


def test_cron_nonexistent_dst_time_runs_at_gap_end_like_bach():
    result = next_after(
        {
            "kind": "cron",
            "expression": "30 2 * * *",
            "timezone": "Europe/Berlin",
        },
        datetime(2026, 3, 29, 0, 59, tzinfo=UTC),
    )
    assert result == datetime(2026, 3, 29, 1, 0, tzinfo=UTC)


def test_cron_finds_leap_day_beyond_two_years():
    result = next_after(
        {
            "kind": "cron",
            "expression": "0 0 29 2 *",
            "timezone": "UTC",
        },
        datetime(2029, 3, 1, 0, 0, tzinfo=UTC),
    )
    assert result == datetime(2032, 2, 29, 0, 0, tzinfo=UTC)


def test_cron_fold_never_returns_past_instant():
    result = next_after(
        {
            "kind": "cron",
            "expression": "30 2 * * *",
            "timezone": "Europe/Berlin",
        },
        datetime(2026, 10, 25, 1, 15, tzinfo=UTC),
    )
    assert result == datetime(2026, 10, 25, 1, 30, tzinfo=UTC)


def test_cron_fold_does_not_duplicate_fixed_time_after_fold_zero_passed():
    result = next_after(
        {
            "kind": "cron",
            "expression": "30 2 * * *",
            "timezone": "Europe/Berlin",
        },
        datetime(2026, 10, 25, 0, 45, tzinfo=UTC),
    )
    assert result == datetime(2026, 10, 26, 1, 30, tzinfo=UTC)


def test_cron_stepped_day_field_uses_croniter_or_semantics():
    result = next_after(
        {
            "kind": "cron",
            "expression": "0 9 */2 * 1",
            "timezone": "UTC",
        },
        datetime(2026, 7, 28, 12, 0, tzinfo=UTC),
    )
    assert result == datetime(2026, 7, 29, 9, 0, tzinfo=UTC)


def test_cron_list_with_exact_star_part_remains_unrestricted():
    result = next_after(
        {
            "kind": "cron",
            "expression": "0 9 *,1 * 1",
            "timezone": "UTC",
        },
        datetime(2026, 7, 28, 12, 0, tzinfo=UTC),
    )
    assert result == datetime(2026, 8, 3, 9, 0, tzinfo=UTC)


def test_invalid_interval():
    with pytest.raises(ValueError):
        next_after({"kind": "interval", "seconds": 0}, datetime.now(UTC))


def test_add_and_list_job(tmp_path):
    store = SchedulerStore(tmp_path / "scheduler.db")
    store.init()
    now = datetime(2026, 7, 27, 10, 0, tzinfo=UTC)
    store.add_job("a", {"kind": "interval", "seconds": 60}, "noop", {}, now=now)
    jobs = store.list_jobs()
    assert [job["id"] for job in jobs] == ["a"]
    assert jobs[0]["next_due_at"] == "2026-07-27T10:01:00Z"


def test_due_job_runs_once_per_window(tmp_path):
    store = SchedulerStore(tmp_path / "scheduler.db")
    store.init()
    base = datetime(2026, 7, 27, 10, 0, tzinfo=UTC)
    store.add_job(
        "a",
        {"kind": "interval", "seconds": 60},
        "noop",
        {"message": "ok"},
        now=base,
    )
    service = SchedulerService(store, "worker")
    first = service.tick(now=datetime(2026, 7, 27, 10, 1, tzinfo=UTC))
    second = service.tick(now=datetime(2026, 7, 27, 10, 1, tzinfo=UTC))
    assert first[0]["status"] == "succeeded"
    assert second == []
    runs = store.recent_runs()
    assert len(runs) == 1
    assert runs[0]["output"] == "ok"


def test_global_pause_blocks_claim(tmp_path):
    store = SchedulerStore(tmp_path / "scheduler.db")
    store.init()
    base = datetime(2026, 7, 27, 10, 0, tzinfo=UTC)
    store.add_job("a", {"kind": "interval", "seconds": 60}, "noop", {}, now=base)
    store.set_pause("global", True, "maintenance", now=base)
    assert store.claim_due("worker", now=datetime(2026, 7, 27, 10, 2, tzinfo=UTC)) == []
    assert store.status()["control"]["paused"] is True


def test_job_pause_does_not_block_other_job(tmp_path):
    store = SchedulerStore(tmp_path / "scheduler.db")
    store.init()
    base = datetime(2026, 7, 27, 10, 0, tzinfo=UTC)
    for job_id in ("a", "b"):
        store.add_job(job_id, {"kind": "interval", "seconds": 60}, "noop", {}, now=base)
    store.set_pause("job:a", True, now=base)
    claims = store.claim_due("worker", now=datetime(2026, 7, 27, 10, 1, tzinfo=UTC))
    assert [claim["id"] for claim in claims] == ["b"]


def test_targeted_tick_claims_only_requested_due_job(tmp_path):
    store = SchedulerStore(tmp_path / "scheduler.db")
    store.init()
    base = datetime(2026, 7, 27, 10, 0, tzinfo=UTC)
    for job_id in ("a", "b"):
        store.add_job(
            job_id,
            {"kind": "interval", "seconds": 60},
            "noop",
            {"message": job_id},
            now=base,
        )

    due = datetime(2026, 7, 27, 10, 1, tzinfo=UTC)
    targeted = SchedulerService(store, "targeted").tick(
        now=due,
        job_ids=["b"],
    )
    global_tick = SchedulerService(store, "global").tick(now=due)

    assert [item["job_id"] for item in targeted] == ["b"]
    assert [item["job_id"] for item in global_tick] == ["a"]


def test_targeted_claim_recovers_only_requested_expired_lease(tmp_path):
    store = SchedulerStore(tmp_path / "scheduler.db")
    store.init()
    base = datetime(2026, 7, 27, 10, 0, tzinfo=UTC)
    for job_id in ("a", "b"):
        store.add_job(
            job_id,
            {"kind": "interval", "seconds": 60},
            "noop",
            {},
            now=base,
            lease_seconds=30,
        )
    first = store.claim_due(
        "dead-worker",
        now=datetime(2026, 7, 27, 10, 1, tzinfo=UTC),
    )

    recovered = store.claim_due(
        "targeted-recovery",
        now=datetime(2026, 7, 27, 10, 2, tzinfo=UTC),
        job_ids=["a"],
    )
    runs = {item["run_id"]: item for item in store.recent_runs()}

    assert [item["id"] for item in recovered] == ["a"]
    old_a = next(item for item in first if item["id"] == "a")
    old_b = next(item for item in first if item["id"] == "b")
    assert runs[old_a["run_id"]]["status"] == "abandoned"
    assert runs[old_b["run_id"]]["status"] == "claimed"


def test_targeted_claim_rejects_invalid_job_ids(tmp_path):
    store = SchedulerStore(tmp_path / "scheduler.db")
    store.init()
    with pytest.raises(ValueError, match="sequence"):
        store.claim_due("worker", job_ids="a")
    with pytest.raises(ValueError, match="non-empty"):
        store.claim_due("worker", job_ids=[])
    with pytest.raises(ValueError, match="non-empty"):
        store.claim_due("worker", job_ids=[""])


def test_disabled_job_not_claimed(tmp_path):
    store = SchedulerStore(tmp_path / "scheduler.db")
    store.init()
    base = datetime(2026, 7, 27, 10, 0, tzinfo=UTC)
    store.add_job("a", {"kind": "interval", "seconds": 60}, "noop", {}, now=base)
    store.set_enabled("a", False, now=base)
    assert store.claim_due("worker", now=datetime(2026, 7, 27, 10, 2, tzinfo=UTC)) == []


def test_command_executor_uses_argv():
    result = command_executor(
        {"argv": [sys.executable, "-c", "print('hello')"]}, timeout_seconds=10
    )
    assert result.status == "succeeded"
    assert result.output.strip() == "hello"


def test_command_executor_rejects_string():
    result = command_executor({"argv": "echo unsafe"}, timeout_seconds=10)
    assert result.status == "failed"


def test_status_tracks_tick(tmp_path):
    store = SchedulerStore(tmp_path / "scheduler.db")
    store.init()
    now = datetime(2026, 7, 27, 10, 0, tzinfo=UTC)
    SchedulerService(store).tick(now=now)
    assert store.status()["last_tick_at"] == "2026-07-27T10:00:00Z"


def test_noop_failure_is_recorded(tmp_path):
    store = SchedulerStore(tmp_path / "scheduler.db")
    store.init()
    base = datetime(2026, 7, 27, 10, 0, tzinfo=UTC)
    store.add_job(
        "a", {"kind": "interval", "seconds": 60}, "noop", {"fail": True}, now=base
    )
    result = SchedulerService(store).tick(now=datetime(2026, 7, 27, 10, 1, tzinfo=UTC))
    assert result[0]["status"] == "failed"
    assert store.status()["runs"]["failed"] == 1


def test_expired_claim_is_recovered_with_new_attempt(tmp_path):
    store = SchedulerStore(tmp_path / "scheduler.db")
    store.init()
    base = datetime(2026, 7, 27, 10, 0, tzinfo=UTC)
    store.add_job(
        "a",
        {"kind": "interval", "seconds": 60},
        "noop",
        {},
        now=base,
        lease_seconds=30,
    )
    first = store.claim_due("dead-worker", now=datetime(2026, 7, 27, 10, 1, tzinfo=UTC))
    recovered = store.claim_due(
        "recovery-worker", now=datetime(2026, 7, 27, 10, 2, tzinfo=UTC)
    )
    assert first[0]["attempt"] == 1
    assert recovered[0]["attempt"] == 2
    assert recovered[0]["scheduled_for"] == first[0]["scheduled_for"]
    assert recovered[0]["run_id"] != first[0]["run_id"]
    assert store.recent_runs()[1]["status"] == "abandoned"


def test_latest_successful_runs_by_job_ignores_later_failures_and_incomplete_runs(
    tmp_path,
):
    store = SchedulerStore(tmp_path / "scheduler.db")
    store.init()
    now = datetime(2026, 10, 13, 10, 0, tzinfo=UTC)
    for job_id in ("alpha", "beta"):
        store.add_job(
            job_id,
            {"kind": "interval", "seconds": 60},
            "noop",
            {},
            now=now,
            next_due_at=now,
        )

    def add_run(
        run_id: str,
        job_id: str,
        scheduled_for: str,
        attempt: int,
        status: str,
        started_at: str | None,
        finished_at: str | None,
    ) -> None:
        with store.connect() as conn:
            conn.execute(
                """
                INSERT INTO runs(
                    run_id, job_id, scheduled_for, attempt, claimed_by,
                    lease_expires_at, status, started_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    job_id,
                    scheduled_for,
                    attempt,
                    "test-worker",
                    "2026-10-13T10:15:00Z",
                    status,
                    started_at,
                    finished_at,
                ),
            )

    add_run(
        "alpha-success-attempt-1",
        "alpha",
        "2026-10-13T10:00:00Z",
        1,
        "succeeded",
        "2026-10-13T10:00:01Z",
        "2026-10-13T10:00:02Z",
    )
    add_run(
        "alpha-success-attempt-2",
        "alpha",
        "2026-10-13T10:00:00Z",
        2,
        "succeeded",
        "2026-10-13T10:00:03Z",
        "2026-10-13T10:00:04Z",
    )
    add_run(
        "alpha-later-scheduled-earlier-finish",
        "alpha",
        "2026-10-13T10:00:30Z",
        1,
        "succeeded",
        "2026-10-13T10:00:02Z",
        "2026-10-13T10:00:03Z",
    )
    add_run(
        "alpha-later-failure",
        "alpha",
        "2026-10-13T10:01:00Z",
        1,
        "failed",
        "2026-10-13T10:01:01Z",
        "2026-10-13T10:01:02Z",
    )
    add_run(
        "alpha-incomplete",
        "alpha",
        "2026-10-13T10:02:00Z",
        1,
        "running",
        "2026-10-13T10:02:01Z",
        None,
    )
    add_run(
        "beta-only-failure",
        "beta",
        "2026-10-13T10:00:00Z",
        1,
        "failed",
        "2026-10-13T10:00:01Z",
        "2026-10-13T10:00:02Z",
    )

    successes = store.latest_successful_runs_by_job()

    assert set(successes) == {"alpha"}
    assert successes["alpha"]["run_id"] == "alpha-success-attempt-2"
    assert successes["alpha"]["attempt"] == 2
    assert successes["alpha"]["finished_at"] == "2026-10-13T10:00:04Z"
    assert store.latest_runs_by_job()["alpha"]["run_id"] == "alpha-incomplete"


@pytest.mark.parametrize("contextual", [False, True])
@pytest.mark.parametrize("terminal", ["succeeded", "failed", "timed_out"])
def test_tick_persists_measured_executor_completion(tmp_path, monkeypatch, contextual, terminal):
    base = datetime(2026, 11, 4, 12, tzinfo=UTC)
    due = base + timedelta(seconds=60)
    execution = timedelta(seconds=64, microseconds=273001)
    ticks = [0]
    monkeypatch.setattr(service_module, "monotonic_ns", lambda: ticks[0], raising=False)
    store = SchedulerStore(tmp_path / "state.db")
    store.init()
    store.add_job("job", {"kind": "interval", "seconds": 60}, "fixture", {},
                  now=base, lease_seconds=180)
    registry = ExecutorRegistry(include_standard=False)
    seen = []

    def execute(_payload, _timeout):
        ticks[0] += 64_273_001_000
        return ExecutionResult(terminal, exit_code=0 if terminal == "succeeded" else None)

    def execute_context(payload, timeout, context):
        seen.append(context)
        return execute(payload, timeout)

    if contextual:
        registry.register_contextual("fixture", execute_context)
    else:
        registry.register("fixture", execute)
    (outcome,) = SchedulerService(store, "fixture", registry).tick(now=due)
    assert outcome["status"] == terminal
    reopened = SchedulerStore(store.path)
    (run,) = reopened.recent_runs()
    assert parse_iso(run["scheduled_for"]) == due
    assert parse_iso(run["started_at"]) == due
    assert parse_iso(run["finished_at"]) == due + execution
    assert parse_iso(reopened.list_jobs()[0]["next_due_at"]) == due + timedelta(seconds=60)
    successes = reopened.latest_successful_runs_by_job()
    assert successes == ({"job": run} if terminal == "succeeded" else {})
    if contextual:
        assert seen[0].started_at == run["started_at"]
        assert seen[0].run_id == run["run_id"]


def test_realtime_tick_preserves_elapsed_duration_across_wall_clock_rollback(tmp_path, monkeypatch):
    base = datetime(2026, 11, 4, 12, tzinfo=UTC)
    wall = [base]
    ticks = [0]

    class WallClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return wall[0].astimezone(tz) if tz else wall[0].astimezone().replace(tzinfo=None)

    monkeypatch.setattr(store_module, "datetime", WallClock)
    monkeypatch.setattr(service_module, "monotonic_ns", lambda: ticks[0], raising=False)
    store = SchedulerStore(tmp_path / "state.db")
    store.init()
    store.add_job("job", {"kind": "interval", "seconds": 60}, "fixture", {},
                  now=base, next_due_at=base, lease_seconds=180)

    def execute(_payload, _timeout):
        wall[0] -= timedelta(hours=1)
        ticks[0] += 65_000_000_000
        return ExecutionResult("succeeded", exit_code=0)

    registry = ExecutorRegistry({"fixture": execute}, include_standard=False)
    assert SchedulerService(store, registry=registry).tick()[0]["status"] == "succeeded"
    (run,) = SchedulerStore(store.path).recent_runs()
    assert parse_iso(run["started_at"]) == base
    assert parse_iso(run["finished_at"]) == base + timedelta(seconds=65)


def test_later_serial_claim_uses_advanced_lease_admission_without_rescheduling(tmp_path, monkeypatch):
    base = datetime(2026, 11, 4, 12, tzinfo=UTC)
    ticks = [0]
    monkeypatch.setattr(service_module, "monotonic_ns", lambda: ticks[0], raising=False)
    authorities = AuthorityResolverRegistry()

    def resolve(_spec):
        ticks[0] += 6_000_000_000
        return AuthorityResolution("resolved", "fixture://authority", "a" * 64, "a" * 64, 1)

    authorities.register("fixture", resolve, source_validator=lambda source: source)
    store = SchedulerStore(tmp_path / "state.db", authority_registry=authorities)
    store.init()
    specs = [{"id": "rules", "type": "rules", "resolver": "fixture",
              "required": True, "source": {}}]
    for name, lease in (("a", 4), ("b", 10), ("c", 30)):
        store.add_job(name, {"kind": "interval", "seconds": 60}, "fixture", {"name": name},
                      now=base, next_due_at=base, lease_seconds=lease,
                      authorities=specs if name == "b" else None)
    seen = []

    def execute(payload, _timeout):
        seen.append(payload["name"])
        if payload["name"] == "a":
            ticks[0] += 5_000_000_000
        return ExecutionResult("succeeded", exit_code=0)

    registry = ExecutorRegistry({"fixture": execute}, include_standard=False)
    outcomes = SchedulerService(store, registry=registry).tick(now=base)
    assert [(r["job_id"], r["status"]) for r in outcomes] == [
        ("a", "succeeded"), ("b", "conflict"), ("c", "succeeded"),
    ]
    assert outcomes[1]["observed_status"] == "claimed"
    assert seen == ["a", "c"]
    runs = {run["job_id"]: run for run in SchedulerStore(store.path).recent_runs()}
    assert parse_iso(runs["a"]["finished_at"]) == base + timedelta(seconds=5)
    assert parse_iso(runs["a"]["lease_expires_at"]) == base + timedelta(seconds=4)
    assert runs["b"]["started_at"] is None
    assert parse_iso(runs["c"]["started_at"]) == base + timedelta(seconds=11)
    assert all(parse_iso(run["scheduled_for"]) == base for run in runs.values())


@pytest.mark.parametrize("overrun_us", [0, 1])
def test_serial_tick_keeps_fold_one_utc_anchor_and_precise_lease_boundary(tmp_path, monkeypatch, overrun_us):
    anchor = datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/New_York"), fold=1)
    due = datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
    ticks = [0]
    monkeypatch.setattr(service_module, "monotonic_ns", lambda: ticks[0], raising=False)
    store = SchedulerStore(tmp_path / "state.db")
    store.init()
    for name in ("a", "b"):
        store.add_job(name, {"kind": "interval", "seconds": 300}, "fixture", {"name": name},
                      now=anchor, next_due_at=anchor, lease_seconds=2 if name == "b" else 30)
    calls = []

    def execute(payload, _timeout):
        calls.append(payload["name"])
        ticks[0] += (2_000_000 + overrun_us if payload["name"] == "a" else 3_000_000) * 1_000
        return ExecutionResult("succeeded", exit_code=0)

    registry = ExecutorRegistry({"fixture": execute}, include_standard=False)
    first, second = SchedulerService(store, registry=registry).tick(now=anchor)
    assert first["status"] == "succeeded"
    runs = {run["job_id"]: run for run in SchedulerStore(store.path).recent_runs()}
    end_a = due + timedelta(seconds=2, microseconds=overrun_us)
    assert parse_iso(runs["a"]["finished_at"]) == end_a
    assert all(parse_iso(run["scheduled_for"]) == due for run in runs.values())
    assert all(parse_iso(job["next_due_at"]) == due + timedelta(minutes=5) for job in store.list_jobs())
    assert parse_iso(runs["b"]["lease_expires_at"]) == due + timedelta(seconds=2)
    if overrun_us == 0:
        assert second["status"] == "succeeded" and calls == ["a", "b"]
        assert parse_iso(runs["b"]["started_at"]) == end_a
        assert parse_iso(runs["b"]["finished_at"]) == end_a + timedelta(seconds=3)
    else:
        assert second["status"] == "conflict" and calls == ["a"]
        assert second["observed_status"] == "claimed"
        assert runs["b"]["started_at"] is None and runs["b"]["finished_at"] is None
