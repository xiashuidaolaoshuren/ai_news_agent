"""Schedule storage and scheduled-marker isolation tests (scheduled digest delivery T1)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from ai_news_agent.models import Digest, DigestEntry, FollowUpAction, SourceKind
from ai_news_agent.storage import DigestStore


def _init_db(db_path: Path) -> DigestStore:
    store = DigestStore(db_path)
    store.init_schema()
    return store


def _seed_digest(
    store: DigestStore,
    *,
    generated_at: datetime | None = None,
    title: str = "Digest entry",
    topic: str = "RAG",
) -> tuple[int, int]:
    ts = generated_at or datetime(2026, 5, 16, 12, 0, tzinfo=UTC)
    run_id = store.save_run(
        requested_at=ts,
        timeframe="today",
        topics=[topic],
        connector_names=["github"],
    )
    digest_id = store.save_digest(
        run_id,
        Digest(
            generated_at=ts,
            entries=[
                DigestEntry(
                    source_kind=SourceKind.GITHUB,
                    source_id=f"repo-{title}",
                    title=title,
                    source_name="GitHub",
                    source_url="https://github.com/a/repo",
                    summary="S",
                    why_it_matters="W",
                    background_knowledge="B",
                    follow_up_action=FollowUpAction.READ,
                )
            ],
            topics=[topic],
            timeframe="today",
        ),
    )
    return run_id, digest_id


# --- b5: ScheduleStore roundtrip, constraints, pre-v6 reads, bound transactions ---


def test_new_schedule_row_seeds_the_local_zone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.scheduling.store import ScheduleStore

    monkeypatch.setattr(
        "ai_news_agent.repositories.digest_store.local_timezone_name",
        lambda: "Asia/Shanghai",
    )
    db_path = tmp_path / "schedule.db"
    _init_db(db_path)

    seeded = ScheduleStore(db_path).get_schedule()

    assert seeded is not None
    assert seeded.timezone == "Asia/Shanghai"


def test_reopening_keeps_an_existing_schedule_zone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = tmp_path / "schedule.db"
    _init_db(db_path)
    monkeypatch.setattr(
        "ai_news_agent.repositories.digest_store.local_timezone_name",
        lambda: "Asia/Shanghai",
    )
    _init_db(db_path)

    assert ScheduleStore(db_path).get_schedule().timezone == "UTC"


def test_fresh_schedule_seed_and_roundtrip_last_checked(tmp_path: Path) -> None:
    from ai_news_agent.scheduling.models import DigestSchedule
    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = tmp_path / "schedule.db"
    _init_db(db_path)
    store = ScheduleStore(db_path)

    seeded = store.get_schedule()
    assert seeded is not None
    assert seeded.enabled is False
    assert seeded.time_of_day == time(8, 0)
    assert seeded.timezone == "UTC"
    assert seeded.sources == (SourceKind.JUYA,)
    assert seeded.topic is None
    assert seeded.active_from is None
    assert seeded.last_checked_at is None

    active_from = datetime(2026, 12, 26, 1, 0, tzinfo=UTC)
    saved = DigestSchedule(
        enabled=True,
        time_of_day=time(7, 30),
        timezone="Asia/Shanghai",
        sources=(SourceKind.JUYA, SourceKind.GITHUB),
        topic="agents",
        active_from=active_from,
    )
    store.save_schedule(saved)
    loaded = store.get_schedule()
    assert loaded is not None
    assert loaded == saved

    checked_at = datetime(2026, 12, 26, 2, 15, tzinfo=UTC)
    store.mark_checked(checked_at)
    after_check = store.get_schedule()
    assert after_check is not None
    assert after_check.last_checked_at == checked_at
    assert after_check.enabled is True
    assert after_check.time_of_day == time(7, 30)
    assert after_check.timezone == "Asia/Shanghai"
    assert after_check.sources == (SourceKind.JUYA, SourceKind.GITHUB)
    assert after_check.topic == "agents"
    assert after_check.active_from == active_from

    edited = after_check.model_copy(update={"enabled": False, "topic": "llm"})
    store.save_schedule(edited)
    after_edit = store.get_schedule()
    assert after_edit is not None
    assert after_edit.enabled is False
    assert after_edit.topic == "llm"
    assert after_edit.last_checked_at == checked_at


def test_digest_schedule_validation_rejects_bad_inputs() -> None:
    from ai_news_agent.scheduling.models import DigestSchedule

    with pytest.raises(ValidationError):
        DigestSchedule(sources=())
    with pytest.raises(ValidationError):
        DigestSchedule(time_of_day=time(8, 0, 30))
    with pytest.raises(ValidationError):
        DigestSchedule(time_of_day=time(8, 0, tzinfo=UTC))
    with pytest.raises(ValidationError):
        DigestSchedule(active_from=datetime(2026, 12, 26, 1, 0))
    with pytest.raises(ValidationError):
        DigestSchedule(extra_field=1)


def test_channel_seed_settings_and_roundtrip(tmp_path: Path) -> None:
    from ai_news_agent.scheduling.models import (
        ChannelConfig,
        EmailSettings,
        WeComSettings,
        WhatsAppSettings,
    )
    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = tmp_path / "channels.db"
    _init_db(db_path)
    store = ScheduleStore(db_path)

    channels = store.list_channels()
    assert [c.channel for c in channels] == ["email", "wecom", "whatsapp"]
    assert all(c.enabled is False for c in channels)
    assert all(c.destination_fingerprint is None for c in channels)
    assert all(c.confirmed_at is None for c in channels)
    assert isinstance(store.get_channel("email").settings, EmailSettings)  # type: ignore[union-attr]
    assert isinstance(store.get_channel("wecom").settings, WeComSettings)  # type: ignore[union-attr]
    assert isinstance(store.get_channel("whatsapp").settings, WhatsAppSettings)  # type: ignore[union-attr]

    confirmed_at = datetime(2026, 12, 26, 3, 0, tzinfo=UTC)
    email = ChannelConfig(
        channel="email",
        enabled=True,
        settings=EmailSettings(
            host="smtp.example.com",
            port=587,
            tls_mode="starttls",
            username="news",
            sender="news@example.com",
            recipient="owner@example.com",
            authorized_host="smtp.example.com",
            authorized_port=587,
        ),
        destination_fingerprint="fp-email",
        confirmed_at=confirmed_at,
    )
    store.save_channel(email)
    loaded = store.get_channel("email")
    assert loaded == email
    assert isinstance(loaded.settings, EmailSettings)  # type: ignore[union-attr]
    assert loaded.settings.recipient == "owner@example.com"  # type: ignore[union-attr]

    draft = ChannelConfig(
        channel="email",
        settings=EmailSettings(host="smtp.example.com"),
    )
    store.save_channel(draft)
    loaded_draft = store.get_channel("email")
    assert loaded_draft == draft
    assert loaded_draft.enabled is False  # type: ignore[union-attr]
    assert loaded_draft.confirmed_at is None  # type: ignore[union-attr]

    whatsapp = ChannelConfig(
        channel="whatsapp",
        enabled=False,
        settings=WhatsAppSettings(
            sender="+14155238886",
            template_id="HX123456",
            destination="+15551234567",
        ),
    )
    store.save_channel(whatsapp)
    assert store.get_channel("whatsapp") == whatsapp

    wecom = ChannelConfig(channel="wecom", settings=WeComSettings())
    store.save_channel(wecom)
    assert store.get_channel("wecom") == wecom

    con = sqlite3.connect(db_path)
    try:
        row = con.execute(
            "SELECT settings_json FROM delivery_channels WHERE channel = 'email'"
        ).fetchone()
        assert row is not None
        assert "password" not in row[0]
    finally:
        con.close()


def test_channel_config_validation_rejects_unknown_or_mismatched_settings() -> None:
    from ai_news_agent.scheduling.models import (
        ChannelConfig,
        EmailSettings,
        WeComSettings,
        WhatsAppSettings,
    )

    with pytest.raises(ValidationError):
        WeComSettings(webhook="https://secret.example/hook")
    with pytest.raises(ValidationError):
        ChannelConfig(channel="wecom", settings={"webhook": "https://secret.example"})
    with pytest.raises(ValidationError):
        ChannelConfig(channel="email", settings=WeComSettings())
    with pytest.raises(ValidationError):
        ChannelConfig(channel="whatsapp", settings=EmailSettings())
    with pytest.raises(ValidationError):
        EmailSettings(password="secret")
    with pytest.raises(ValidationError):
        EmailSettings(port=0)
    with pytest.raises(ValidationError):
        EmailSettings(tls_mode="plaintext")
    with pytest.raises(ValidationError):
        ChannelConfig(channel="sms", settings=WeComSettings())  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        ChannelConfig(
            channel="email",
            settings=EmailSettings(recipient="owner@example.com"),
            confirmed_at=datetime(2026, 12, 26, 3, 0, tzinfo=UTC),
        )
    with pytest.raises(ValidationError):
        ChannelConfig(
            channel="whatsapp",
            settings=WhatsAppSettings(),
            confirmed_at=datetime(2026, 12, 26, 3, 0),
        )


def test_delivery_channels_db_constraints(tmp_path: Path) -> None:
    db_path = tmp_path / "channels-db.db"
    _init_db(db_path)
    con = sqlite3.connect(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                """
                UPDATE delivery_channels
                SET confirmed_at = '2026-12-26T03:00:00+00:00'
                WHERE channel = 'email'
                """
            )
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                """
                INSERT INTO delivery_channels (channel, enabled, settings_json)
                VALUES ('sms', 0, '{}')
                """
            )
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                """
                INSERT INTO delivery_channels (channel, enabled, settings_json)
                VALUES ('email', 2, '{}')
                """
            )
    finally:
        con.close()


def test_scheduled_run_roundtrip_upsert_and_constraints(tmp_path: Path) -> None:
    from ai_news_agent.scheduling.models import ScheduledRun
    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = tmp_path / "runs.db"
    digest_store = _init_db(db_path)
    run_id, _ = _seed_digest(digest_store)
    store = ScheduleStore(db_path)
    day = date(2026, 12, 26)
    assert store.get_run(day) is None
    assert store.list_runs() == {}

    scheduled_for = datetime(2026, 12, 26, 0, 0, tzinfo=UTC)
    collected_at = datetime(2026, 12, 26, 0, 5, tzinfo=UTC)
    run = ScheduledRun(
        scheduled_date=day,
        status="generating",
        generation_attempts=1,
        run_id=None,
        scheduled_for=scheduled_for,
        collected_at=None,
        failed_sources=(SourceKind.JUYA,),
        juya_omitted_count=14,
        reason="partial",
    )
    store.save_run(run)
    assert store.get_run(day) == run
    assert store.list_runs() == {day: run}

    updated = ScheduledRun(
        scheduled_date=day,
        status="generated",
        generation_attempts=2,
        run_id=run_id,
        scheduled_for=scheduled_for,
        collected_at=collected_at,
        failed_sources=(SourceKind.JUYA, SourceKind.GITHUB),
        juya_omitted_count=0,
        reason=None,
    )
    store.save_run(updated)
    assert store.get_run(day) == updated
    assert len(store.list_runs()) == 1

    next_day = date(2026, 12, 27)
    quiet = ScheduledRun(scheduled_date=next_day, status="quiet")
    store.save_run(quiet)
    assert list(store.list_runs()) == [day, next_day]
    assert store.list_runs()[next_day] == quiet

    with pytest.raises(ValidationError):
        ScheduledRun(scheduled_date=day, status="generated", generation_attempts=3)
    with pytest.raises(ValidationError):
        ScheduledRun(scheduled_date=day, status="done")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        ScheduledRun(scheduled_date=day, status="generated", juya_omitted_count=-1)

    con = sqlite3.connect(db_path)
    con.execute("PRAGMA foreign_keys = ON")
    try:
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                """
                INSERT INTO scheduled_runs (scheduled_date, status, generation_attempts)
                VALUES ('2026-12-28', 'generated', 3)
                """
            )
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                """
                INSERT INTO scheduled_runs (scheduled_date, status)
                VALUES ('2026-12-29', 'weird')
                """
            )
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                """
                UPDATE scheduled_runs SET run_id = 9999 WHERE scheduled_date = '2026-12-27'
                """
            )
    finally:
        con.close()


def test_delivery_records_schedule_test_slots_and_updates(tmp_path: Path) -> None:
    from ai_news_agent.scheduling.models import DeliveryRecord, ScheduledRun
    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = tmp_path / "deliveries.db"
    digest_store = _init_db(db_path)
    run_id, digest_id = _seed_digest(digest_store)
    store = ScheduleStore(db_path)
    day = date(2026, 12, 26)
    store.save_run(ScheduledRun(scheduled_date=day, status="generated", run_id=run_id))

    created = datetime(2026, 12, 26, 1, 0, tzinfo=UTC)
    updated = datetime(2026, 12, 26, 1, 1, tzinfo=UTC)
    scheduled = DeliveryRecord(
        kind="scheduled",
        scheduled_date=day,
        channel="email",
        digest_id=digest_id,
        destination_fingerprint="fp-1",
        status="pending",
        created_at=created,
        updated_at=created,
    )
    record_id = store.insert_delivery(scheduled)
    assert record_id > 0

    loaded = store.get_scheduled_delivery(day, "email")
    assert loaded is not None
    assert loaded.id == record_id
    assert loaded.status == "pending"
    assert loaded.attempt_count == 0
    assert loaded.destination_fingerprint == "fp-1"
    assert store.get_scheduled_delivery(day, "wecom") is None

    with pytest.raises(sqlite3.IntegrityError):
        store.insert_delivery(
            scheduled.model_copy(update={"id": None, "status": "retryable"})
        )

    test_one = DeliveryRecord(
        kind="test",
        channel="email",
        status="accepted",
        attempt_count=1,
        created_at=created,
        updated_at=updated,
        provider_message_id="provider-1",
    )
    test_two = DeliveryRecord(
        kind="test",
        channel="email",
        status="failed",
        attempt_count=1,
        created_at=created,
        updated_at=updated,
        error_summary="rejected",
    )
    test_one_id = store.insert_delivery(test_one)
    test_two_id = store.insert_delivery(test_two)
    assert test_one_id != test_two_id != record_id

    # Independent test sends never consume or overwrite the scheduled slot.
    assert store.get_scheduled_delivery(day, "email").id == record_id  # type: ignore[union-attr]
    all_records = store.list_deliveries()
    assert [r.id for r in all_records[:2]] == [test_two_id, test_one_id]
    assert [r.id for r in store.list_deliveries(kind="test")] == [test_two_id, test_one_id]
    assert [r.id for r in store.list_deliveries(kind="scheduled")] == [record_id]
    assert store.list_deliveries(limit=1)[0].id == test_two_id
    assert store.list_deliveries(channel="wechat") == []

    updated_record = loaded.model_copy(
        update={
            "status": "accepted",
            "attempt_count": 1,
            "updated_at": datetime(2026, 12, 26, 1, 2, tzinfo=UTC),
            "last_attempt_at": datetime(2026, 12, 26, 1, 2, tzinfo=UTC),
            "provider_message_id": "provider-scheduled",
        }
    )
    store.update_delivery(updated_record)
    reloaded = store.get_scheduled_delivery(day, "email")
    assert reloaded == updated_record

    with pytest.raises(ValueError):
        store.update_delivery(updated_record.model_copy(update={"id": None}))
    with pytest.raises(ValueError):
        store.update_delivery(updated_record.model_copy(update={"id": 9999}))

    with pytest.raises(ValidationError):
        DeliveryRecord(kind="scheduled", channel="email", status="pending", created_at=created, updated_at=created)
    with pytest.raises(ValidationError):
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=day,
            channel="email",
            digest_id=None,
            status="pending",
            created_at=created,
            updated_at=created,
        )
    with pytest.raises(ValidationError):
        DeliveryRecord(
            kind="test",
            scheduled_date=day,
            channel="email",
            status="pending",
            created_at=created,
            updated_at=created,
        )
    with pytest.raises(ValidationError):
        DeliveryRecord(
            kind="test",
            channel="email",
            status="failed",
            attempt_count=2,
            created_at=created,
            updated_at=created,
        )

    con = sqlite3.connect(db_path)
    con.execute("PRAGMA foreign_keys = ON")
    try:
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                """
                INSERT INTO delivery_records (
                  kind, channel, status, attempt_count, created_at, updated_at
                ) VALUES ('test', 'email', 'failed', 2, ?, ?)
                """,
                (created.isoformat(), updated.isoformat()),
            )
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                """
                INSERT INTO delivery_records (
                  kind, scheduled_date, channel, digest_id, status, created_at, updated_at
                ) VALUES ('scheduled', ?, 'wecom', NULL, 'pending', ?, ?)
                """,
                (day.isoformat(), created.isoformat(), updated.isoformat()),
            )
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                """
                INSERT INTO delivery_records (
                  kind, scheduled_date, channel, digest_id, status, created_at, updated_at
                ) VALUES ('scheduled', '2099-01-01', 'email', ?, 'pending', ?, ?)
                """,
                (digest_id, created.isoformat(), updated.isoformat()),
            )
    finally:
        con.close()


def test_pre_v6_read_only_store_returns_empty_without_migrating(tmp_path: Path) -> None:
    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = tmp_path / "legacy-v5.db"
    con = sqlite3.connect(db_path)
    try:
        con.executescript(
            """
            CREATE TABLE schema_meta (key TEXT PRIMARY KEY NOT NULL, value TEXT NOT NULL);
            INSERT INTO schema_meta (key, value) VALUES ('schema_version', '5');
            CREATE TABLE sessions (
              id TEXT PRIMARY KEY NOT NULL,
              title TEXT,
              connector_names TEXT,
              items_per_source INTEGER,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );
            CREATE TABLE runs (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              requested_at TEXT NOT NULL,
              timeframe TEXT,
              request_topics_json TEXT NOT NULL,
              connector_names_json TEXT NOT NULL,
              session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL
            );
            """
        )
        con.commit()
    finally:
        con.close()
    before = db_path.read_bytes()

    ro = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    try:
        store = ScheduleStore(db_path, conn=ro)
        assert store.get_schedule() is None
        assert store.get_run(date(2026, 12, 26)) is None
        assert store.list_runs() == {}
        assert store.get_channel("email") is None
        assert store.list_channels() == []
        assert store.get_scheduled_delivery(date(2026, 12, 26), "email") is None
        assert store.list_deliveries() == []
        assert store.get_chat(1) is None
        assert store.find_usable_run_id(date(2026, 12, 26)) is None
        with pytest.raises(sqlite3.OperationalError):
            store.save_schedule(store.get_schedule() or __import__(
                "ai_news_agent.scheduling.models", fromlist=["DigestSchedule"]
            ).DigestSchedule())
        # Bound connection stays open, untouched, and read-only.
        assert ro.execute("SELECT 1").fetchone()[0] == 1
        assert ro.in_transaction is False
    finally:
        ro.close()

    assert db_path.read_bytes() == before
    con = sqlite3.connect(db_path)
    try:
        version = con.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()
        assert version == ("5",)
        tables = {
            row[0]
            for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "digest_schedule" not in tables
    finally:
        con.close()
    assert list(tmp_path.glob("*.bak")) == []


def test_bound_connection_is_not_committed_or_closed(tmp_path: Path) -> None:
    from ai_news_agent.scheduling.models import ScheduledRun
    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = tmp_path / "bound.db"
    _init_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        conn.execute("BEGIN IMMEDIATE")
        bound = ScheduleStore(db_path, conn=conn)
        day = date(2026, 12, 26)
        bound.save_run(ScheduledRun(scheduled_date=day, status="pending"))
        assert bound.get_run(day) is not None

        conn.rollback()
        assert ScheduleStore(db_path).get_run(day) is None
        assert conn.execute("SELECT 1").fetchone()[0] == 1
        assert conn.in_transaction is False
    finally:
        conn.close()


def test_store_own_writes_use_foreign_keys_and_roll_back(tmp_path: Path) -> None:
    from ai_news_agent.scheduling.models import ScheduledRun
    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = tmp_path / "fk.db"
    _init_db(db_path)
    store = ScheduleStore(db_path)

    with pytest.raises(sqlite3.IntegrityError):
        store.save_run(
            ScheduledRun(
                scheduled_date=date(2026, 12, 26),
                status="generated",
                run_id=9999,
            )
        )
    assert store.get_run(date(2026, 12, 26)) is None

    with pytest.raises(sqlite3.IntegrityError):
        store.link_chat(9999, "missing-session")
    assert store.get_chat(9999) is None


# --- b6: scheduled marker, atomicity, and latest-context isolation ---


def _workflow_item(source_id: str, title: str | None = None):
    from ai_news_agent.models import NewsItem

    return NewsItem(
        source=SourceKind.GITHUB,
        source_id=source_id,
        url=f"https://example.com/{source_id}",
        title=title or f"item-{source_id}",
        collected_at=datetime(2026, 5, 16, 12, 0, tzinfo=UTC),
    )


def _make_connector(*, name: str = "github", items: list | None = None):
    from ai_news_agent.connectors.base import ConnectorRequest, ConnectorResult

    class _FakeConnector:
        def __init__(self) -> None:
            self._items = list(items or [])
            self.calls = 0

        def name(self) -> str:
            return name

        async def collect(self, request: ConnectorRequest) -> ConnectorResult:
            self.calls += 1
            return ConnectorResult(items=list(self._items), warnings=[])

    return _FakeConnector()


class _FakeDigestModel:
    def generate_entry_fields(self, context: dict) -> dict:
        return {
            "summary": "Test summary",
            "why_it_matters": "Because",
            "background_knowledge": "Bg",
            "follow_up_action": "read",
        }


async def _run_workflow(
    store: DigestStore,
    *,
    items: list,
    scheduled_date: date | None = None,
    now: datetime | None = None,
):
    from ai_news_agent.graph.workflow import run_digest
    from ai_news_agent.request import DigestRequest

    ts = now or datetime(2026, 12, 26, 0, 5, tzinfo=UTC)
    request = DigestRequest(topics=["RAG"], connector_names=["github"])
    kwargs: dict = {
        "connectors": [_make_connector(items=items)],
        "model": _FakeDigestModel(),
        "store": store,
        "now_provider": lambda: ts,
    }
    if scheduled_date is not None:
        kwargs["scheduled_date"] = scheduled_date
    return await run_digest(request, **kwargs)


def test_scheduled_run_marker_and_latest_context_isolation(tmp_path: Path) -> None:
    import asyncio

    db_path = tmp_path / "scheduled-isolation.db"
    store = _init_db(db_path)
    manual_run_id, _ = _seed_digest(store, title="Manual digest", topic="RAG")

    day = date(2026, 12, 26)
    result = asyncio.run(
        _run_workflow(
            store,
            items=[_workflow_item("sched-1", "Scheduled headline")],
            scheduled_date=day,
        )
    )
    assert result.errors == []
    assert result.run_id is not None
    assert result.digest is not None
    assert [e.title for e in result.digest.entries] == ["Scheduled headline"]

    con = sqlite3.connect(db_path)
    try:
        row = con.execute(
            "SELECT scheduled_date, session_id FROM runs WHERE id = ?",
            (result.run_id,),
        ).fetchone()
        assert row == ("2026-12-26", None)
        manual_row = con.execute(
            "SELECT scheduled_date FROM runs WHERE id = ?", (manual_run_id,)
        ).fetchone()
        assert manual_row == (None,)
    finally:
        con.close()

    latest = store.get_latest_digest()
    assert latest is not None
    assert latest.entries[0].title == "Manual digest"
    ctx = store.get_latest_followup_context()
    assert ctx.run_id == manual_run_id
    assert ctx.digest is not None
    assert ctx.digest.entries[0].title == "Manual digest"
    assert store._latest_run_id() == manual_run_id

    digest_id = store.get_digest_id_for_run(result.run_id)
    assert digest_id is not None
    explicit = store.get_followup_context_for_digest(digest_id)
    assert explicit is not None
    assert explicit.run_id == result.run_id
    assert explicit.digest is not None
    assert explicit.digest.entries[0].title == "Scheduled headline"
    assert store.get_digest_by_run_id(result.run_id) is not None


def test_scheduled_only_database_never_exposes_latest_context(tmp_path: Path) -> None:
    import asyncio

    db_path = tmp_path / "scheduled-only.db"
    store = _init_db(db_path)
    day = date(2026, 12, 26)

    scheduled = asyncio.run(
        _run_workflow(
            store,
            items=[_workflow_item("sched-only")],
            scheduled_date=day,
        )
    )
    assert scheduled.errors == []
    assert scheduled.run_id is not None
    assert store.get_latest_digest() is None
    assert store.get_latest_followup_context().run_id is None
    assert store.get_latest_followup_context().digest is None
    assert store._latest_run_id() is None

    manual = asyncio.run(
        _run_workflow(store, items=[_workflow_item("manual-1")])
    )
    assert manual.errors == []
    assert manual.run_id is not None
    assert store._latest_run_id() == manual.run_id
    latest = store.get_latest_digest()
    assert latest is not None
    assert latest.entries[0].title == "item-manual-1"

    scheduled_after = asyncio.run(
        _run_workflow(
            store,
            items=[_workflow_item("sched-later")],
            scheduled_date=date(2026, 12, 27),
        )
    )
    assert scheduled_after.errors == []
    assert scheduled_after.run_id is not None
    assert store._latest_run_id() == manual.run_id
    latest_after = store.get_latest_digest()
    assert latest_after is not None
    assert latest_after.entries[0].title == "item-manual-1"


def test_empty_scheduled_run_marked_but_never_latest(tmp_path: Path) -> None:
    import asyncio

    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = tmp_path / "empty-scheduled.db"
    store = _init_db(db_path)
    day = date(2026, 12, 26)

    result = asyncio.run(
        _run_workflow(store, items=[], scheduled_date=day)
    )
    assert result.errors == []
    assert result.run_id is not None
    assert result.digest is not None
    assert result.digest.entries == []

    con = sqlite3.connect(db_path)
    try:
        row = con.execute(
            "SELECT scheduled_date FROM runs WHERE id = ?", (result.run_id,)
        ).fetchone()
        assert row == ("2026-12-26",)
    finally:
        con.close()

    assert store.get_latest_digest() is None
    assert store.get_latest_followup_context().run_id is None
    assert store._latest_run_id() is None
    assert ScheduleStore(db_path).find_usable_run_id(day) is None

    manual_empty = asyncio.run(_run_workflow(store, items=[]))
    assert manual_empty.errors == []
    assert manual_empty.run_id is not None
    # A manual empty run is still the latest manual digest as before.
    assert store._latest_run_id() == manual_empty.run_id
    latest = store.get_latest_digest()
    assert latest is not None
    assert latest.entries == []


def _sample_bundle_kwargs(now: datetime) -> dict:
    from ai_news_agent.models import NewsItem

    item = NewsItem(
        source=SourceKind.GITHUB,
        source_id="r1",
        url="https://example.com/r1",
        title="Repo",
        collected_at=now,
    )
    digest = Digest(
        generated_at=now,
        entries=[
            DigestEntry(
                source_kind=SourceKind.GITHUB,
                source_id="r1",
                title="Repo",
                source_name="GitHub",
                source_url=item.url,
                summary="S",
                why_it_matters="W",
                background_knowledge="B",
                follow_up_action=FollowUpAction.READ,
            )
        ],
        topics=["RAG"],
        timeframe="today",
    )
    return {
        "requested_at": now,
        "timeframe": "today",
        "topics": ["RAG"],
        "connector_names": ["github"],
        "items": [item],
        "warnings": [],
        "ranked": [],
        "digest": digest,
    }


def test_save_digest_bundle_writes_scheduled_marker_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "bundle-atomic.db"
    _init_db(db_path)
    now = datetime(2026, 12, 26, 0, 5, tzinfo=UTC)
    day = date(2026, 12, 26)

    original_save_digest = DigestStore.save_digest

    def broken_save_digest(self, run_id: int, digest: Digest) -> int:
        raise RuntimeError("bundle failed")

    monkeypatch.setattr(DigestStore, "save_digest", broken_save_digest)
    with pytest.raises(RuntimeError, match="bundle failed"):
        DigestStore(db_path).save_digest_bundle(
            **_sample_bundle_kwargs(now), scheduled_date=day
        )
    monkeypatch.setattr(DigestStore, "save_digest", original_save_digest)

    con = sqlite3.connect(db_path)
    try:
        assert con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM digests").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM digest_entries").fetchone()[0] == 0
    finally:
        con.close()
    assert DigestStore(db_path).get_latest_followup_context().run_id is None

    run_id = DigestStore(db_path).save_digest_bundle(
        **_sample_bundle_kwargs(now), scheduled_date=day
    )
    con = sqlite3.connect(db_path)
    try:
        row = con.execute(
            "SELECT scheduled_date FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
        assert row == ("2026-12-26",)
    finally:
        con.close()


def test_failed_scheduled_workflow_bundle_leaves_no_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    db_path = tmp_path / "workflow-fail.db"
    _init_db(db_path)

    def broken_save_digest(self, run_id: int, digest: Digest) -> int:
        raise RuntimeError("bundle failed")

    monkeypatch.setattr(DigestStore, "save_digest", broken_save_digest)
    result = asyncio.run(
        _run_workflow(
            DigestStore(db_path),
            items=[_workflow_item("fail-1")],
            scheduled_date=date(2026, 12, 26),
        )
    )
    assert result.run_id is None
    assert [error.stage for error in result.errors] == ["store"]

    con = sqlite3.connect(db_path)
    try:
        assert con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    finally:
        con.close()
    assert DigestStore(db_path)._latest_run_id() is None


# --- b7: empty -> usable recovery and duplicate usable rejection ---


def test_empty_then_usable_scheduled_digest_without_run_row_and_rejection(
    tmp_path: Path,
) -> None:
    import asyncio

    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = tmp_path / "recovery.db"
    store = _init_db(db_path)
    schedule_store = ScheduleStore(db_path)
    day = date(2026, 12, 26)

    empty = asyncio.run(_run_workflow(store, items=[], scheduled_date=day))
    assert empty.errors == []
    assert empty.run_id is not None
    assert schedule_store.get_run(day) is None
    assert schedule_store.find_usable_run_id(day) is None

    usable = asyncio.run(
        _run_workflow(
            store,
            items=[_workflow_item("usable-1", "Usable headline")],
            scheduled_date=day,
        )
    )
    assert usable.errors == []
    assert usable.run_id is not None
    assert usable.run_id > empty.run_id
    assert schedule_store.get_run(day) is None
    assert schedule_store.find_usable_run_id(day) == usable.run_id
    usable_digest_id = store.get_digest_id_for_run(usable.run_id)
    assert usable_digest_id is not None
    assert store.get_followup_context_for_digest(usable_digest_id).digest.entries[0].title == "Usable headline"  # type: ignore[union-attr]

    duplicate = asyncio.run(
        _run_workflow(
            store,
            items=[_workflow_item("usable-2", "Second usable")],
            scheduled_date=day,
        )
    )
    assert duplicate.run_id is None
    assert [error.stage for error in duplicate.errors] == ["store"]
    assert "ValueError" in duplicate.errors[0].message
    assert schedule_store.find_usable_run_id(day) == usable.run_id

    con = sqlite3.connect(db_path)
    try:
        scheduled_run_ids = [
            row[0]
            for row in con.execute(
                "SELECT id FROM runs WHERE scheduled_date = ? ORDER BY id",
                (day.isoformat(),),
            ).fetchall()
        ]
        assert scheduled_run_ids == [empty.run_id, usable.run_id]
        titles = [
            row[0]
            for row in con.execute("SELECT title FROM digest_entries ORDER BY id")
        ]
        assert titles == ["Usable headline"]
    finally:
        con.close()

    now = datetime(2026, 12, 26, 0, 30, tzinfo=UTC)
    next_id = store._latest_run_id()
    assert next_id is None
    with pytest.raises(ValueError):
        store.save_digest_bundle(
            **_sample_bundle_kwargs(now), scheduled_date=day
        )
    con = sqlite3.connect(db_path)
    try:
        assert con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 2
        assert con.execute("SELECT COUNT(*) FROM digests").fetchone()[0] == 2
    finally:
        con.close()
    assert schedule_store.find_usable_run_id(day) == usable.run_id


# --- b8: scheduled_chats cascade and history search / dN:rN references ---


def test_deleting_chat_session_removes_link_and_keeps_scheduled_digest(
    tmp_path: Path,
) -> None:
    import asyncio

    from ai_news_agent.repositories.session_store import SessionStore
    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = tmp_path / "chat-cascade.db"
    store = _init_db(db_path)
    schedule_store = ScheduleStore(db_path)
    day = date(2026, 12, 26)
    result = asyncio.run(
        _run_workflow(
            store,
            items=[_workflow_item("chat-1", "Scheduled chat headline")],
            scheduled_date=day,
        )
    )
    assert result.errors == []
    assert result.run_id is not None
    digest_id = store.get_digest_id_for_run(result.run_id)
    assert digest_id is not None

    sessions = SessionStore(db_path)
    sessions.create_session("sched-chat", title="Scheduled chat")
    schedule_store.link_chat(result.run_id, "sched-chat")
    assert schedule_store.get_chat(result.run_id) == "sched-chat"

    sessions.delete_session("sched-chat")

    assert schedule_store.get_chat(result.run_id) is None
    con = sqlite3.connect(db_path)
    try:
        assert con.execute("SELECT COUNT(*) FROM scheduled_chats").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM runs WHERE id = ?", (result.run_id,)).fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM digests WHERE id = ?", (digest_id,)).fetchone()[0] == 1
    finally:
        con.close()
    assert schedule_store.find_usable_run_id(day) == result.run_id
    ctx = store.get_followup_context_for_digest(digest_id)
    assert ctx is not None
    assert ctx.digest is not None
    assert ctx.digest.entries[0].title == "Scheduled chat headline"
    assert store.get_latest_digest() is None


def test_scheduled_digest_entries_in_history_search_and_dn_rn_reload(
    tmp_path: Path,
) -> None:
    import asyncio

    from ai_news_agent.history import HistorySearchQuery, format_historical_item_ref
    from ai_news_agent.history_search import (
        project_historical_entry,
        search_digest_history,
        show_historical_item,
    )

    from ai_news_agent.repositories.session_store import SessionStore
    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = tmp_path / "scheduled-history.db"
    store = _init_db(db_path)
    day = date(2026, 12, 26)
    # Seed a manual digest plus an extra run so the scheduled run id and digest id differ.
    _seed_digest(store, title="Manual digest", topic="RAG")
    store.save_run(
        requested_at=datetime(2026, 12, 25, 12, 0, tzinfo=UTC),
        timeframe="today",
        topics=["RAG"],
        connector_names=["github"],
    )
    result = asyncio.run(
        _run_workflow(
            store,
            items=[
                _workflow_item("hist-1", "Scheduled history alpha"),
                _workflow_item("hist-2", "Scheduled history beta"),
            ],
            scheduled_date=day,
        )
    )
    assert result.errors == []
    assert result.run_id is not None
    digest_id = store.get_digest_id_for_run(result.run_id)
    assert digest_id is not None
    assert digest_id != result.run_id

    sessions = SessionStore(db_path)
    sessions.create_session("history-chat", title="History chat")
    schedule_store = ScheduleStore(db_path)
    schedule_store.link_chat(result.run_id, "history-chat")
    sessions.delete_session("history-chat")
    assert schedule_store.get_chat(result.run_id) is None

    ctx = store.get_followup_context_for_digest(digest_id)
    assert ctx is not None
    assert ctx.digest is not None
    assert len(ctx.digest.entries) == 2

    search = search_digest_history(
        store, HistorySearchQuery(text="Scheduled history")
    )
    assert len(search.matches) == 2
    refs = {format_historical_item_ref(match.ref) for match in search.matches}
    assert refs == {f"d{digest_id}:r1", f"d{digest_id}:r2"}
    for match in search.matches:
        assert match.ref.run_id == result.run_id
        assert match.ref.entry_id > 0
        assert match.session_id is None

    rows, truncated = store.list_historical_digest_entries()
    assert truncated is False
    scheduled_rows = [row for row in rows if row["digest_id"] == digest_id]
    assert len(scheduled_rows) == 2
    assert {row["run_id"] for row in scheduled_rows} == {result.run_id}

    for rank in (1, 2):
        token = f"d{digest_id}:r{rank}"
        payload = project_historical_entry(store, token)
        assert payload is not None
        shown = show_historical_item(store, token)
        assert shown is not None
        assert ctx.digest.entries[rank - 1].title in shown

    latest = store.get_latest_digest()
    assert latest is not None
    assert latest.entries[0].title == "Manual digest"
    assert store.get_latest_followup_context().run_id == 1
    assert store.get_latest_followup_context().run_id != result.run_id


# --- T2: automation_state, check_executions, delivery_closed_at, config_changed_at ---


def test_automation_state_and_check_executions_roundtrip_and_bound_tx(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling.models import AutomationState, CheckExecution
    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = tmp_path / "t2-store.db"
    _init_db(db_path)
    store = ScheduleStore(db_path)

    initial = store.get_automation_state()
    assert initial == AutomationState()

    t1 = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
    updated_state = AutomationState(
        last_background_check_at=t1,
        last_manual_check_at=t2,
        background_outcome="generated",
        background_reason="ok",
        background_duration_ms=1234,
        blocker="llm_unset",
        blocker_at=t1,
        automation_id="win-task-1",
        config_changed_at=t2,
    )
    store.save_automation_state(updated_state)
    assert store.get_automation_state() == updated_state

    with pytest.raises(ValueError, match="timezone-aware"):
        AutomationState(last_background_check_at=datetime(2026, 12, 26, 8, 0))

    exec1 = CheckExecution(
        execution_id="exec-1",
        requested_at=t1,
        started_at=t1,
        finished_at=t1,
        status="completed",
        outcome="generated",
        reason=None,
    )
    exec2 = CheckExecution(
        execution_id="exec-2",
        requested_at=t2,
        status="pending",
    )
    with store.immediate_transaction() as tx:
        tx.save_check_execution(exec1)
        tx.save_check_execution(exec2)
        assert tx.get_check_execution("exec-1") == exec1
        assert tx.latest_check_execution() == exec2
        tx.commit()

    assert store.get_check_execution("exec-1") == exec1
    assert store.latest_check_execution() == exec2
    assert store.get_check_execution("missing") is None


def test_save_run_never_erases_delivery_closed_at(tmp_path: Path) -> None:
    from ai_news_agent.scheduling.models import ScheduledRun
    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = tmp_path / "t2-coalesce.db"
    _init_db(db_path)
    store = ScheduleStore(db_path)
    day = date(2026, 12, 26)
    closed_at = datetime(2026, 12, 26, 8, 10, tzinfo=UTC)

    store.save_run(
        ScheduledRun(
            scheduled_date=day,
            status="generated",
            generation_attempts=1,
            delivery_closed_at=closed_at,
        )
    )
    # Concurrent writer saves the same row with delivery_closed_at=None.
    store.save_run(
        ScheduledRun(
            scheduled_date=day,
            status="generated",
            generation_attempts=1,
            reason="updated",
            delivery_closed_at=None,
        )
    )

    loaded = store.get_run(day)
    assert loaded is not None
    assert loaded.delivery_closed_at == closed_at
    assert loaded.reason == "updated"


def test_save_schedule_updates_config_changed_at_only_on_timing_or_enabled(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling.models import AutomationState, DigestSchedule
    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = tmp_path / "t2-config-changed.db"
    _init_db(db_path)
    store = ScheduleStore(db_path)
    t0 = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    store.save_automation_state(
        AutomationState(
            last_background_check_at=t0,
            automation_id="win-task-abc",
            blocker="none",
        )
    )

    # First enable updates config_changed_at and preserves other fields.
    t1 = t0 + timedelta(minutes=5)
    base = DigestSchedule(enabled=True, time_of_day=time(8, 0), timezone="UTC")
    store.save_schedule(base, at=t1)
    state = store.get_automation_state()
    assert state.config_changed_at == t1
    assert state.last_background_check_at == t0
    assert state.automation_id == "win-task-abc"
    assert state.blocker == "none"

    # Metadata-only change (sources/topic/active_from) must NOT update config_changed_at.
    t2 = t1 + timedelta(minutes=5)
    store.save_schedule(
        base.model_copy(
            update={
                "sources": (SourceKind.GITHUB,),
                "topic": "agents",
                "active_from": t2,
            }
        ),
        at=t2,
    )
    assert store.get_automation_state().config_changed_at == t1

    # time_of_day change updates config_changed_at.
    t3 = t2 + timedelta(minutes=5)
    store.save_schedule(base.model_copy(update={"time_of_day": time(9, 0)}), at=t3)
    assert store.get_automation_state().config_changed_at == t3

    # timezone change updates config_changed_at.
    t4 = t3 + timedelta(minutes=5)
    store.save_schedule(
        base.model_copy(update={"time_of_day": time(9, 0), "timezone": "Asia/Shanghai"}),
        at=t4,
    )
    assert store.get_automation_state().config_changed_at == t4

    # enabled change updates config_changed_at.
    t5 = t4 + timedelta(minutes=5)
    store.save_schedule(
        base.model_copy(
            update={"enabled": False, "time_of_day": time(9, 0), "timezone": "Asia/Shanghai"}
        ),
        at=t5,
    )
    assert store.get_automation_state().config_changed_at == t5


def test_v6_saved_off_with_unfinished_work_cleans_up_before_activating(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling.models import DeliveryRecord, DigestSchedule, ScheduledRun
    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = tmp_path / "t2-v6-off.db"
    digest_store = _init_db(db_path)
    store = ScheduleStore(db_path)
    day = date(2026, 12, 26)
    t0 = datetime(2026, 12, 26, 8, 0, tzinfo=UTC)
    _run_id, digest_id = _seed_digest(digest_store, generated_at=t0)
    con = sqlite3.connect(db_path)
    try:
        con.execute("UPDATE runs SET scheduled_date = ?", (day.isoformat(),))
        con.commit()
    finally:
        con.close()
    store.save_run(ScheduledRun(scheduled_date=day, status="generated", generation_attempts=1, run_id=1))
    slot_id = store.insert_delivery(
        DeliveryRecord(
            kind="scheduled",
            scheduled_date=day,
            channel="email",
            digest_id=digest_id,
            destination_fingerprint="fp-email",
            status="retryable",
            attempt_count=1,
            created_at=t0,
            updated_at=t0,
            last_attempt_at=t0,
            next_attempt_at=t0 + timedelta(minutes=15),
            error_summary="temporary_failure",
        )
    )

    # Schedule was already saved off (like a migrated v6 DB) with unclosed work.
    activate_at = t0 + timedelta(minutes=10)
    store.save_schedule(
        DigestSchedule(
            enabled=True,
            time_of_day=time(8, 0),
            timezone="UTC",
            active_from=datetime(2026, 12, 27, 8, 0, tzinfo=UTC),
        ),
        at=activate_at,
    )

    slot = store.get_delivery(slot_id)
    assert slot is not None
    assert slot.status == "cancelled"
    assert slot.error_summary == "schedule_disabled"
    assert slot.next_attempt_at is None
    assert slot.attempt_count == 1
    run = store.get_run(day)
    assert run is not None
    assert run.delivery_closed_at == activate_at


# --- T2 review fix 1: timezone edit before disable must not bypass cancellation ---


@pytest.mark.parametrize(
    ("old_zone", "new_zone"),
    [
        ("Asia/Shanghai", "America/New_York"),
        ("UTC", "Pacific/Honolulu"),
    ],
)
@pytest.mark.parametrize(
    "case", ["retryable_slot", "slotless_generated", "generating", "orphan_marker"]
)
def test_t2_fix1_timezone_edit_before_disable_cancels_retryable_and_slotless_and_orphan(
    tmp_path: Path, old_zone: str, new_zone: str, case: str
) -> None:
    from ai_news_agent.scheduling.models import DeliveryRecord, DigestSchedule, ScheduledRun
    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = tmp_path / "t2-fix1.db"
    digest_store = _init_db(db_path)
    store = ScheduleStore(db_path)
    day = date(2026, 12, 26)
    # 01:00 UTC is Dec 26 in the old zones and still Dec 25 in the new ones.
    t0 = datetime(2026, 12, 26, 1, 0, tzinfo=UTC)
    base = DigestSchedule(enabled=True, time_of_day=time(0, 30), timezone=old_zone)
    store.save_schedule(base, at=t0 - timedelta(days=2))

    run_id = digest_id = None
    if case != "generating":
        run_id, digest_id = _seed_digest(digest_store, generated_at=t0)
        con = sqlite3.connect(db_path)
        try:
            con.execute(
                "UPDATE runs SET scheduled_date = ? WHERE id = ?",
                (day.isoformat(), run_id),
            )
            con.commit()
        finally:
            con.close()
    if case != "orphan_marker":
        store.save_run(
            ScheduledRun(
                scheduled_date=day,
                status="generating" if case == "generating" else "generated",
                generation_attempts=1,
                run_id=run_id,
            )
        )
    slot_id = None
    if case == "retryable_slot":
        slot_id = store.insert_delivery(
            DeliveryRecord(
                kind="scheduled",
                scheduled_date=day,
                channel="email",
                digest_id=digest_id,
                destination_fingerprint="fp-email",
                status="retryable",
                attempt_count=1,
                created_at=t0,
                updated_at=t0,
                last_attempt_at=t0,
                next_attempt_at=t0 + timedelta(minutes=15),
                error_summary="temporary_failure",
            )
        )

    edited = base.model_copy(update={"timezone": new_zone})
    store.save_schedule(edited, at=t0 + timedelta(minutes=5))
    disabled_at = t0 + timedelta(minutes=10)
    store.save_schedule(
        edited.model_copy(update={"enabled": False}), at=disabled_at
    )
    store.save_schedule(base, at=t0 + timedelta(minutes=15))

    run = store.get_run(day)
    assert run is not None
    assert run.delivery_closed_at == disabled_at
    if slot_id is not None:
        slot = store.get_delivery(slot_id)
        assert slot is not None
        assert slot.status == "cancelled"
        assert slot.error_summary == "schedule_disabled"
        assert slot.next_attempt_at is None


# --- T2 review fix 5: guarded helpers never discard usable work ---


def test_t2_fix5_generating_helpers_keep_closed_row_when_digest_exists(
    tmp_path: Path,
) -> None:
    from ai_news_agent.scheduling.models import ScheduledRun
    from ai_news_agent.scheduling.store import ScheduleStore

    db_path = tmp_path / "t2-fix5.db"
    digest_store = _init_db(db_path)
    store = ScheduleStore(db_path)
    day = date(2026, 12, 26)
    closed_at = datetime(2026, 12, 26, 8, 5, tzinfo=UTC)
    generating = ScheduledRun(
        scheduled_date=day,
        status="generating",
        generation_attempts=1,
        delivery_closed_at=closed_at,
    )
    store.save_run(generating)
    run_id, _digest_id = _seed_digest(digest_store)
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            "UPDATE runs SET scheduled_date = ? WHERE id = ?",
            (day.isoformat(), run_id),
        )
        con.commit()
    finally:
        con.close()

    store.restore_unstarted_generating_run(day, None)
    assert store.get_run(day) == generating
    failed = generating.model_copy(update={"status": "failed"})
    assert store.finalize_failed_generating_run(day, failed) is False
    assert store.get_run(day) == generating
