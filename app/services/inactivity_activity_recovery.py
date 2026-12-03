"""Reconcile Discord message activity before inactivity-based sanctions.

This is deliberately independent of the optional content/event backfill. Only
message metadata is persisted; historical messages never run live triggers.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)
OVERLAP = timedelta(minutes=5)
CACHE_SECONDS = 10
MAX_ACTION_AGE_SECONDS = 300
MAX_HISTORY_LAG = timedelta(seconds=120)
BATCH_SIZE = 100


class ActivityRecoveryPending(RuntimeError):
    """The inactivity evidence is incomplete; no sanctions may be applied."""


@dataclass(frozen=True)
class Coverage:
    start: datetime
    end: datetime


@dataclass(frozen=True)
class VerifiedActivity:
    generation: int
    days: int
    channels: frozenset[str]
    checked_monotonic: float
    end: datetime


class InactivityActivityRecovery:
    def __init__(self, database: Any, bot: Any) -> None:
        self._database = database
        self._bot = bot
        self._locks: dict[str, asyncio.Lock] = {}
        self._coverage: dict[str, dict[str, Coverage]] = {}
        self._verified: dict[str, VerifiedActivity] = {}
        self._generation = 0
        self._connected = True

    def register_listeners(self) -> None:
        self._bot.add_listener(self._disconnected, "on_disconnect")
        self._bot.add_listener(self._reconnected, "on_ready")
        self._bot.add_listener(self._reconnected, "on_resumed")

    async def _disconnected(self) -> None:
        self._connected = False
        self._generation += 1
        self._verified.clear()

    async def _reconnected(self) -> None:
        # Even a successful RESUME must not reuse a pre-disconnect readiness flag.
        self._connected = True
        self._generation += 1
        self._verified.clear()

    def _online(self, guild_id: str) -> bool:
        guild = self._bot.get_guild(int(guild_id))
        return bool(self._connected and self._bot.is_ready() and guild is not None
                    and not getattr(guild, "unavailable", False))

    def token(self, guild_id: str) -> VerifiedActivity | None:
        return self._verified.get(guild_id)

    def is_current(self, guild_id: str, token: VerifiedActivity | None = None) -> bool:
        verified = self._verified.get(guild_id)
        return bool(verified and (token is None or verified is token)
                    and verified.generation == self._generation and self._online(guild_id)
                    and time.monotonic() - verified.checked_monotonic <= MAX_ACTION_AGE_SECONDS)

    async def allows_action(self, guild_id: str, user_id: int, token: VerifiedActivity | None = None) -> bool:
        verified = token or self.token(guild_id)
        if verified is None or not self.is_current(guild_id, verified):
            return False
        try:
            # A user who writes while a lengthy recovery/moderation run is
            # underway is re-evaluated at the next check, not sanctioned now.
            if await self._database.has_inactivity_activity_after(guild_id, str(user_id), verified.end.isoformat()):
                return False
            return self.is_current(guild_id, verified)
        except Exception:
            self._verified.pop(guild_id, None)
            logger.exception("inactive activity recovery: recent-activity verification failed guild=%s", guild_id)
            return False

    def _check_online(self, guild_id: str, generation: int) -> None:
        if generation != self._generation or not self._online(guild_id):
            raise ActivityRecoveryPending("Connessione Discord cambiata durante il recupero")

    async def _enabled_ids(self, guild_id: str) -> frozenset[str]:
        rows = await self._database.fetch_enabled_channels()
        return frozenset(str(row["channel_id"]) for row in rows if str(row["guild_id"]) == guild_id)

    async def _resolve_channel(self, guild: Any, channel_id: str) -> Any:
        channel = self._bot.get_channel(int(channel_id))
        if channel is None:
            # Threads can be absent from the local cache. Never silently skip a
            # configured channel; failure to fetch is incomplete coverage.
            channel = await self._bot.fetch_channel(int(channel_id))
        if (str(getattr(getattr(channel, "guild", None), "id", "")) != str(guild.id)
                or not callable(getattr(channel, "history", None))):
            raise ActivityRecoveryPending(f"Canale {channel_id} non verificabile")
        me = guild.me
        if me is None:
            raise ActivityRecoveryPending("Membro bot non disponibile")
        permissions = channel.permissions_for(me)
        # Discord history may return an empty iterator without history access.
        if not permissions.view_channel or not permissions.read_message_history:
            raise ActivityRecoveryPending(f"Permessi cronologia mancanti nel canale {channel_id}")
        return channel

    async def ensure(self, guild_id: str, days: int) -> bool:
        """Verify every enabled channel for the entire applicable policy window.

        The first check without valid persisted coverage scans the full window.
        Further checks, including after process restart, resume from each
        channel's own verified end with an overlap. Partial results never
        authorize moderation.
        """
        async with self._locks.setdefault(guild_id, asyncio.Lock()):
            try:
                if days < 1:
                    raise ActivityRecoveryPending("Finestra inattività non valida")
                generation = self._generation
                self._check_online(guild_id, generation)
                enabled = await self._enabled_ids(guild_id)
                if not enabled:
                    raise ActivityRecoveryPending("Nessun canale monitorato disponibile")
                self._check_online(guild_id, generation)
                previous = self._verified.get(guild_id)
                if (previous and (previous.generation, previous.days, previous.channels) == (generation, days, enabled)
                        and time.monotonic() - previous.checked_monotonic < CACHE_SECONDS):
                    return True
                self._verified.pop(guild_id, None)
                guild = self._bot.get_guild(int(guild_id))
                # Load persistent checkpoints so a normal deploy only recovers the gap,
                # not the whole window. The checkpoint is written only after
                # all message batches in that channel have committed.
                coverage: dict[str, Coverage] = {}
                for row in await self._database.fetch_inactivity_checkpoints(guild_id):
                    channel_id = str(row["channel_id"])
                    if channel_id not in enabled:
                        await self._database.remove_inactivity_checkpoint(guild_id, channel_id)
                        continue
                    try:
                        start_ts = datetime.fromisoformat(str(row["start_ts"]))
                        end_ts = datetime.fromisoformat(str(row["end_ts"]))
                        if start_ts.tzinfo is not None and end_ts.tzinfo is not None and start_ts <= end_ts:
                            coverage[channel_id] = Coverage(start_ts, end_ts)
                    except (TypeError, ValueError):
                        # Corrupt/unusable checkpoints are never trusted.
                        pass
                self._coverage[guild_id] = coverage
                logger.info("inactive activity recovery START guild=%s channels=%s window_days=%s", guild_id, len(enabled), days)
                total = 0
                # A long startup scan gets a bounded incremental tail pass
                # before allowing moderation. If Discord remains slow, keep
                # the completed watermarks and retry at the next check.
                for attempt in range(3):
                    end = datetime.now(timezone.utc)
                    floor = end - timedelta(days=days) - OVERLAP
                    for channel_id in sorted(enabled):
                        self._check_online(guild_id, generation)
                        channel = await self._resolve_channel(guild, channel_id)
                        old = coverage.get(channel_id)
                        start = max(floor, old.end - OVERLAP) if old and old.start <= floor and old.end <= end else floor
                        batch: list[tuple[str, str, str, str, str]] = []
                        channel_messages = 0
                        async for message in channel.history(after=start, before=end, oldest_first=True, limit=None):
                            self._check_online(guild_id, generation)
                            if getattr(message.author, "bot", False):
                                continue
                            ts = message.created_at
                            if ts.tzinfo is None:
                                ts = ts.replace(tzinfo=timezone.utc)
                            ts = ts.astimezone(timezone.utc)
                            if not start <= ts < end:
                                continue
                            batch.append((str(message.id), guild_id, channel_id, str(message.author.id), ts.isoformat()))
                            channel_messages += 1
                            if len(batch) >= BATCH_SIZE:
                                await self._database.record_inactivity_history(batch)
                                batch.clear()
                        if batch:
                            await self._database.record_inactivity_history(batch)
                        self._check_online(guild_id, generation)
                        # No advancement on a partial history iteration or failed write.
                        await self._database.save_inactivity_checkpoint(guild_id, channel_id, floor.isoformat(), end.isoformat())
                        self._check_online(guild_id, generation)
                        coverage[channel_id] = Coverage(floor, end)
                        total += channel_messages
                        logger.info("inactive activity recovery CHANNEL OK guild=%s channel=%s messages=%s", guild_id, channel_id, channel_messages)
                    if await self._enabled_ids(guild_id) != enabled:
                        raise ActivityRecoveryPending("Canali monitorati cambiati durante il recupero")
                    self._check_online(guild_id, generation)
                    if datetime.now(timezone.utc) - end <= MAX_HISTORY_LAG:
                        break
                    logger.info("inactive activity recovery: incremental tail pass guild=%s attempt=%s", guild_id, attempt + 1)
                else:
                    raise ActivityRecoveryPending("Recupero lungo: serve un ultimo controllo incrementale")
                await self._database.prune_inactivity_history(guild_id, floor.isoformat())
                self._check_online(guild_id, generation)
                self._verified[guild_id] = VerifiedActivity(generation, days, enabled, time.monotonic(), end)
                logger.info("inactive activity recovery OK guild=%s channels=%s messages_checked=%s", guild_id, len(enabled), total)
                return True
            except asyncio.CancelledError:
                self._verified.pop(guild_id, None)
                raise
            except Exception:
                self._verified.pop(guild_id, None)
                logger.warning("inactive activity recovery BLOCKED guild=%s: moderazione sospesa; riprova al prossimo controllo", guild_id, exc_info=True)
                return False
