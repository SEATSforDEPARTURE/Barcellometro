import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import discord


from app.services.footer import get_footer_meta
from app.services.message_scheduler import (
    MessageSchedulerService,
    select_round_robin_campaign,
    select_text_for_mood,
    should_skip_for_daily_cap,
    should_skip_for_idle,
    split_embed_pages,
)
from app.services.scheduler_utils import (
    calculate_initial_next_run,
    calculate_next_run_after_send,
    is_in_quiet_hours,
)
from app.plugins.commands_modular.messaggi import validate_campaign_texts


def test_next_run_calculation() -> None:
    tz = ZoneInfo("Europe/Rome")
    now = datetime(2024, 1, 1, 8, 0, tzinfo=timezone.utc)
    next_run = calculate_initial_next_run(now, "10:00", 60, tz)
    assert next_run == datetime(2024, 1, 1, 9, 0, tzinfo=timezone.utc)

    now_late = datetime(2024, 1, 1, 10, 30, tzinfo=timezone.utc)
    next_run_late = calculate_initial_next_run(now_late, "10:00", 120, tz)
    assert next_run_late == datetime(2024, 1, 1, 11, 0, tzinfo=timezone.utc)


def test_next_run_after_send_without_jitter() -> None:
    now = datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc)
    assert calculate_next_run_after_send(now, 15, 0) == datetime(2024, 1, 1, 12, 15, tzinfo=timezone.utc)


def test_idle_skip() -> None:
    now = datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc)
    last_activity_recent = now - timedelta(minutes=5)
    last_activity_old = now - timedelta(minutes=20)
    assert should_skip_for_idle(
        last_activity=last_activity_recent,
        only_if_idle_minutes=10,
        now_utc=now,
    )
    assert not should_skip_for_idle(
        last_activity=last_activity_old,
        only_if_idle_minutes=10,
        now_utc=now,
    )


def test_is_in_quiet_hours() -> None:
    assert is_in_quiet_hours(datetime(2024, 1, 1, 2, 0).time(), "01:00", "08:30")
    assert not is_in_quiet_hours(datetime(2024, 1, 1, 10, 0).time(), "01:00", "08:30")
    assert is_in_quiet_hours(datetime(2024, 1, 1, 23, 0).time(), "22:00", "07:00")
    assert is_in_quiet_hours(datetime(2024, 1, 1, 6, 30).time(), "22:00", "07:00")
    assert not is_in_quiet_hours(datetime(2024, 1, 1, 12, 0).time(), "22:00", "07:00")


def test_daily_cap_skip() -> None:
    assert should_skip_for_daily_cap(6, 6)
    assert not should_skip_for_daily_cap(5, 6)


def test_round_robin_selection() -> None:
    now = datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc)
    campaigns = [
        {"id": 1, "next_run_at": now.isoformat()},
        {"id": 2, "next_run_at": now.isoformat()},
        {"id": 3, "next_run_at": now.isoformat()},
    ]
    selected = select_round_robin_campaign(campaigns, 2, now)
    assert selected["id"] == 3
    selected_wrap = select_round_robin_campaign(campaigns, 3, now)
    assert selected_wrap["id"] == 1

    campaigns[2]["next_run_at"] = (now + timedelta(minutes=10)).isoformat()
    selected_fallback = select_round_robin_campaign(campaigns, 2, now)
    assert selected_fallback["id"] == 1


def test_barcello_text_selection() -> None:
    text, reason, _ = select_text_for_mood(
        mood_mode="AUTO",
        base_text="base",
        text_green=None,
        text_yellow=None,
        text_red="red",
        text_black="black",
        barcello_color="RED",
    )
    assert text == "red"
    assert reason == "barcello_red"

    text, reason, _ = select_text_for_mood(
        mood_mode="AUTO",
        base_text="base",
        text_green=None,
        text_yellow=None,
        text_red=None,
        text_black="black",
        barcello_color="RED",
    )
    assert text == "base"
    assert reason == "barcello_red"

    text, reason, _ = select_text_for_mood(
        mood_mode="RED_ONLY",
        base_text="base",
        text_green=None,
        text_yellow=None,
        text_red=None,
        text_black=None,
        barcello_color="GREEN",
    )
    assert text == "base"
    assert reason == "barcello_red"

    text, reason, _ = select_text_for_mood(
        mood_mode="AUTO",
        base_text=None,
        text_green=None,
        text_yellow=None,
        text_red=None,
        text_black="black",
        barcello_color="BLACK",
    )
    assert text == "black"
    assert reason == "barcello_black"


def test_validate_campaign_texts() -> None:
    error = validate_campaign_texts(
        text=None,
        text_green=None,
        text_yellow=None,
        text_red=None,
        text_black=None,
        mood_mode="AUTO",
    )
    assert error is not None

    error = validate_campaign_texts(
        text=None,
        text_green="ciao",
        text_yellow=None,
        text_red=None,
        text_black=None,
        mood_mode="AUTO",
    )
    assert error is None

    error = validate_campaign_texts(
        text=None,
        text_green=None,
        text_yellow=None,
        text_red=None,
        text_black="ciao",
        mood_mode="IGNORE_BARCELLO",
    )
    assert error is not None


def test_split_embed_pages_prefers_newlines() -> None:
    text = "riga1\nriga2\nriga3"
    pages = split_embed_pages(text, limit=8)
    assert pages == ["riga1\n", "riga2\n", "riga3"]


def test_split_embed_pages_hard_split_long_line() -> None:
    text = "x" * 11
    pages = split_embed_pages(text, limit=4)
    assert pages == ["xxxx", "xxxx", "xxx"]


def test_split_embed_pages_empty_text() -> None:
    assert split_embed_pages("", limit=10) == [""]
