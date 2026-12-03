import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.services.aura import ArchetypeAnalyzerService, AuraAggregationJob, AuraEligibilityService, AuraMissionService, AuraScoringService, build_discord_jump_link, compute_and_store_aura_result, load_aura_rule_definitions, load_aura_rules, normalize_text_for_matching, render_karma_bar, resolve_aura_reason_label
from tests.postgres_native.repository import NativeTestRepository as DatabaseService
from app.services.entitlements import EntitlementsService
from app.services.barcello_window_defaults import resolve_default_window_minutes


class FakeDatabase:
    def __init__(self, *, settings=None, message_count: int = 0):
        self._settings = settings or {}
        self._message_count = message_count
        self._aura_policy = None

    async def get_setting(self, key: str):
        return self._settings.get(key)

    async def count_user_messages_in_range(self, guild_id: str, user_id: str, start_ts: str, end_ts: str):
        return self._message_count

    async def get_aura_policy(self, guild_id: str):
        return self._aura_policy

    async def upsert_aura_policy(self, guild_id: str, **fields):
        current = self._aura_policy or {
            "guild_id": guild_id,
            "enabled": 0,
            "eligible_roles_json": [],
            "excluded_roles_json": [],
            "exclude_bots": 1,
            "days_account": 7,
            "min_messages": 20,
        }
        current.update(fields)
        self._aura_policy = current


@dataclass
class FakeRole:
    id: int
    name: str = "member"


@dataclass
class FakePermissions:
    administrator: bool = False


@dataclass
class FakeMember:
    id: int
    roles: list[FakeRole]
    guild_permissions: FakePermissions
    bot: bool = False
    created_at: datetime = datetime.now(timezone.utc) - timedelta(days=90)


def run(coro):
    return asyncio.run(coro)


def test_database_aura_policy_defaults_and_reset_flow() -> None:
    async def _scenario() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()
        entitlements = EntitlementsService(db)
        service = AuraEligibilityService(db, entitlements)

        defaults = await service.get_policy("1")
        assert defaults["enabled"] is False
        assert defaults["days_account"] == 7
        assert defaults["min_messages"] == 20

        updated = await service.set_policy("1", enabled=True, min_messages=5, excluded_roles=["77"])
        assert updated["enabled"] is True
        assert updated["min_messages"] == 5
        assert updated["excluded_roles"] == ["77"]

        reset_single = await service.reset_policy_fields("1", ["min_messages"])
        assert reset_single["min_messages"] == 20
        assert reset_single["enabled"] is True

        reset_multi = await service.reset_policy_fields("1", ["excluded_roles", "exclude_bots"])
        assert reset_multi["excluded_roles"] == []
        assert reset_multi["exclude_bots"] is True
        await db.close()

    run(_scenario())


def test_compute_and_store_aura_result_creates_missing_window_row() -> None:
    async def _scenario() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        start = now.replace(hour=0, minute=0)
        end = now.replace(hour=23, minute=59)
        start_ts = start.isoformat()
        end_ts = end.isoformat()

        await db.execute(
            """
            INSERT INTO messages (message_id, guild_id, channel_id, author_id, ts, content, is_deleted)
            VALUES (%s, %s, %s, %s, %s, %s, 0)
            """,
            ("m1", "10", "99", "1", start_ts, "hello"),
        )
        await db.upsert_aura_rolling_on_message(guild_id="10", user_id="1", window_key=start.date().isoformat(), ts=start_ts, unique_increment=2)

        before = await db.fetch_latest_aura_result("10", "1", start_ts, end_ts, channel_id=None)
        assert before is None

        await compute_and_store_aura_result(db, guild_id="10", user_id="1", start_ts=start_ts, end_ts=end_ts, channel_id=None)

        after = await db.fetch_latest_aura_result("10", "1", start_ts, end_ts, channel_id=None)
        assert after is not None
        assert int(after["karma_percent"]) >= 0
        await db.close()

    run(_scenario())


class FakeLedgerDB:
    def __init__(self) -> None:
        self.events = []
        self.missions = []
        self._daily_message_count = 6

    async def insert_aura_ledger_event(self, guild_id, user_id, channel_id, ts, reason_code, delta_points, meta, *, event_id=None):
        self.events.append({
            "id": event_id or f"id-{len(self.events)+1}",
            "guild_id": guild_id,
            "user_id": user_id,
            "channel_id": channel_id,
            "ts": ts,
            "reason_code": reason_code,
            "delta_points": delta_points,
            "meta": meta,
        })
        return self.events[-1]["id"]

    async def aura_ledger_event_already_recorded(self, *, guild_id, user_id, reason_code, message_id, source_event, mission_id=None):
        for ev in self.events:
            meta = ev.get("meta", {})
            if ev.get("guild_id") != guild_id or ev.get("user_id") != user_id:
                continue
            if ev.get("reason_code") != reason_code:
                continue
            if str(meta.get("message_id") or "") != str(message_id):
                continue
            if str(meta.get("source_event") or "") != str(source_event):
                continue
            if mission_id is not None and str(meta.get("mission_id") or "") != str(mission_id):
                continue
            return True
        return False

    async def list_aura_missions_for_user(self, guild_id, user_id, start_ts, end_ts):
        return self.missions

    async def complete_aura_mission(self, **kwargs):
        self.completed = kwargs
        mission_id = kwargs.get("mission_id")
        for mission in self.missions:
            if mission.get("mission_id") == mission_id:
                mission["status"] = "completed"

    async def count_guild_good_morning_before(self, guild_id, day_iso, before_ts, keywords):
        return 0

    async def count_user_messages_for_day(self, guild_id, user_id, day_iso):
        self._daily_message_count += 1
        return self._daily_message_count


def test_database_insert_aura_ledger_event_generates_unique_ids() -> None:
    async def _scenario() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()
        ts = "2026-03-07T08:00:00+00:00"
        id1 = await db.insert_aura_ledger_event("10", "1", "99", ts, "mission_completed", 15, {"message_id": "m1", "source_event": "mission.completed"})
        id2 = await db.insert_aura_ledger_event("10", "1", "99", ts, "good_morning_first", 12, {"message_id": "m1", "source_event": "mission.reward"})
        assert id1 != id2
        rows = await db.fetchall("SELECT COUNT(*) AS cnt FROM aura_events_ledger")
        assert int(rows[0]["cnt"] or 0) == 2
        await db.close()

    run(_scenario())


def test_channel_scoped_aura_report_filters_by_channel() -> None:
    async def _scenario() -> None:
        db = DatabaseService()
        await db.connect()
        await db.initialize_test_schema()
        ts = "2026-01-02T10:00:00+00:00"
        await db.insert_aura_ledger_event("1", "u1", "c1", ts, "mission_completed", 15, {})
        await db.insert_aura_ledger_event("1", "u2", "c2", ts, "mission_completed", 20, {})

        report = await db.fetch_aura_channel_ledger_report("1", "c1", "2026-01-02T00:00:00+00:00", "2026-01-02T23:59:59+00:00")
        top = await db.fetch_aura_channel_top_users("1", "c1", "2026-01-02T00:00:00+00:00", "2026-01-02T23:59:59+00:00")

        assert report["totals"]["positive"] == 15
        assert report["totals"]["users_count"] == 1
        assert [r["user_id"] for r in top] == ["u1"]
        await db.close()

    run(_scenario())
