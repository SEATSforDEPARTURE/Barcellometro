from __future__ import annotations

import json
import logging
import re
import statistics
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from app.services.postgres_repository import PostgresRepository

logger = logging.getLogger(__name__)

DEFAULT_COLOR_RANGES = [
    {"min": 0, "max": 20, "color": "nero", "label": "nero"},
    {"min": 21, "max": 40, "color": "rosso", "label": "rosso"},
    {"min": 41, "max": 60, "color": "giallo", "label": "giallo"},
    {"min": 61, "max": 100, "color": "verde", "label": "verde"},
]

NEGATIVE_KEYWORDS = [
    "stupido", "idiota", "scemo", "cretino", "ridicolo", "patetico", "fallito", "imbecille",
    "merda", "schifo", "odio", "vergogna", "basta", "tossico", "marcio", "pena", "disastro",
]

PROFANITY_KEYWORDS = [
    "cazzo", "caxxo", "merda", "merd", "stronzo", "stronz", "vaffanculo", "fanculo", "minchia",
    "porca", "troia", "puttana", "bastardo", "coglione", "cogliona", "rompicazzo", "incazzat",
    "porco", "cagare", "cacata", "fottere", "porcod", "cacchio", "cristo",
]

INSULT_KEYWORDS = [
    "ridicolo", "idiota", "stupido", "scemo", "patetico", "fallito", "imbecille", "pagliaccio",
    "deficiente", "mongolo", "ritardato", "lurido", "verme", "clown", "ignorante", "inetto",
    "minus habens", "fallit", "pagliacc",
]

BLASPHEMY_PATTERNS = [
    r"\bporco\s+dio\b",
    r"\bdio\s+cane\b",
    r"\bdio\s+boia\b",
    r"\bmadonna\s+puttana\b",
    r"\bporca\s+madonna\b",
    r"\bgesu\s+cristo\b.{0,8}\b(merda|cane|boia|bastardo)\b",
]

AGGRESSIVE_PATTERNS = [
    r"\b(zitto|taci|sparisci|smettila|piantala)\b",
    r"\b(ma che|ma quanto|ma sei)\b",
    r"\bvergognati\b",
]

CALMING_KEYWORDS = [
    "calma",
    "tranquilli",
    "non litigate",
    "pace",
    "respiriamo",
    "chiudiamola qui",
    "basta litigare",
]

VENTING_PATTERNS = [
    r"\bio\b.*\b(sto|sono)\b.*\b(incazzat|nervos|esaust|stanch|arrabbiat)",
    r"\bche giornat[ae]\b",
    r"\bmi gira(no)?\b",
]

SECOND_PERSON_PATTERNS = [
    r"\btu\b",
    r"\bsei\b",
    r"\bstai\b",
    r"\bfai\b",
    r"\bdici\b",
    r"\bti\b",
]

CHALLENGE_PATTERNS = [
    r"\bma che .* dici\b",
    r"\bchi ti credi\b",
    r"\bhai rotto\b",
    r"\bnon capisci niente\b",
    r"\bimpara a\b",
    r"\bma perche\b",
    r"\bperche\?+",
]

EXTERNAL_CONFLICT_MARKERS = [
    "mi hanno",
    "mi ha",
    "uno mi",
    "una mi",
    "fuori",
    "strada",
    "lavoro",
    "scuola",
    "cliente",
    "tipo",
    "tizio",
    "questa gente",
    "quello li",
]

PLAYFUL_MARKERS = [
    "ahah", "haha", "lol", "lmao", "xd", "😂", "🤣", "scherzo", "ironico", "meme", "jk", "kappa", "xD",
]
AFFECTIONATE_MARKERS = [
    "tvb", "ti voglio bene", "bro", "fra", "tesoro", "amore", "❤️", "💙", "💚", "🫶",
]

DEFAULT_SCORE_WEIGHTS = {
    "msg_rate": {"threshold": 5, "scale": 2, "cap": 30},
    "caps": {"threshold": 0.3, "scale": 50, "cap": 20},
    "negativity": {"per_hit": 5, "cap": 25},
    "mentions": {"threshold": 1, "scale": 5, "cap": 20},
    "reply_war": {"penalty": 15},
    "top1_author_share": {"threshold": 0.4, "penalty": 8},
    "top3_author_share": {"threshold": 0.75, "penalty": 10},
    "burst_ratio": {"threshold": 2.5, "penalty": 8, "max_threshold": 4.0, "max_penalty": 12},
    "contrast_per_msg": {"threshold": 0.25, "penalty": 6},
    "challenge_per_msg": {"threshold": 0.08, "penalty": 6},
}

DEFAULT_WEIGHT_MULTIPLIERS = {
    "msg_rate": 1.0,
    "caps": 1.0,
    "mentions": 1.0,
    "negativity": 1.0,
    "top3": 1.0,
    "burst": 1.0,
    "contrast": 1.0,
    "challenge": 1.0,
}

DEFAULT_MITIGATION_FACTORS = {
    "msg_rate_factor": 0.8,
    "caps_factor": 0.7,
}


@dataclass(frozen=True)
class BarcelloResult:
    score: int
    color: str
    window_start_ts: str = ""
    window_end_ts: str = ""
    reasons: list[dict[str, Any]] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    trend: Optional[dict[str, Any]] = None
    advice: Optional[list[str]] = None


class BarcelloService:
    def __init__(self, database: PostgresRepository, *, cache_ttl_seconds: int = 60) -> None:
        self._database = database
        self._cache_ttl = cache_ttl_seconds
        self._cache: dict[tuple[str, str, int, str], tuple[float, BarcelloResult]] = {}
        self._metrics = {
            "cache_hit": 0,
            "last_compute_ts": None,
            "last_score_by_channel": {},
            "last_score_by_pair": {},
        }

    def _mget(self, message: Any, key: str, default: Any = None) -> Any:
        try:
            return message[key]
        except Exception:
            try:
                return message.get(key, default)
            except Exception:
                return default

    def _parse_embeds_payload(self, message: Any) -> list[dict[str, Any]]:
        raw = self._mget(message, "embeds_json")
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, dict)]
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [item for item in parsed if isinstance(item, dict)]
            except json.JSONDecodeError:
                return []
        return []

    def _extract_audio_embed_parts(self, embeds: list[dict[str, Any]]) -> dict[str, Any]:
        transcription_chunks: list[str] = []
        summary_chunks: list[str] = []
        speaker_id = ""
        speaker_confidence = 0.0

        def _norm(value: Any) -> str:
            return self._normalize_text(str(value or ""))

        def _maybe_extract_user_id(text: str) -> str:
            match = re.search(r"<@!?(\d+)>", text or "")
            return str(match.group(1)) if match else ""

        for embed in embeds:
            if not isinstance(embed, dict):
                continue
            for candidate in (
                str(embed.get("description") or ""),
                str((embed.get("author") or {}).get("name") or ""),
                str(embed.get("title") or ""),
            ):
                extracted_id = _maybe_extract_user_id(candidate)
                if extracted_id:
                    speaker_id = extracted_id
                    speaker_confidence = max(speaker_confidence, 0.95)

            fields = embed.get("fields") if isinstance(embed.get("fields"), list) else []
            for field in fields:
                if not isinstance(field, dict):
                    continue
                name_raw = str(field.get("name") or "")
                value_raw = str(field.get("value") or "")
                name = _norm(name_raw)
                if not value_raw.strip():
                    continue
                if "trascrizione" in name or "transcript" in name or "transcription" in name:
                    transcription_chunks.append(value_raw.strip())
                elif "riassunto" in name or "summary" in name:
                    summary_chunks.append(value_raw.strip())
                elif ("speaker" in name or "autore" in name or "utente" in name) and not speaker_id:
                    extracted_id = _maybe_extract_user_id(value_raw)
                    if extracted_id:
                        speaker_id = extracted_id
                        speaker_confidence = max(speaker_confidence, 0.9)

        transcription_text = "\n".join(chunk for chunk in transcription_chunks if chunk).strip()
        summary_text = "\n".join(chunk for chunk in summary_chunks if chunk).strip()
        return {
            "transcription_text": transcription_text,
            "summary_text": summary_text,
            "speaker_id": speaker_id,
            "speaker_confidence": round(speaker_confidence, 3),
        }

    def _normalize_message_for_analysis(self, message: Any) -> dict[str, Any]:
        author_id = str(self._mget(message, "author_id") or "unknown")
        content = (self._mget(message, "content", "") or "").strip()
        embeds = self._parse_embeds_payload(message)
        has_audio_source = any(str(embed.get("source") or "").lower() in {"audio_note_stt", "audio_note_it"} for embed in embeds)
        extracted_audio = self._extract_audio_embed_parts(embeds) if embeds else {}
        transcription_text = str(extracted_audio.get("transcription_text") or "").strip()
        speaker_id = str(extracted_audio.get("speaker_id") or "").strip()
        speaker_confidence = float(extracted_audio.get("speaker_confidence") or 0.0)
        is_audio_service = bool(has_audio_source or transcription_text)

        normalized_author_id = author_id
        normalized_content = content
        speaker_reliable = False
        if has_audio_source:
            normalized_content = content
            normalized_author_id = author_id
            speaker_reliable = True
        elif is_audio_service:
            normalized_content = transcription_text
            if speaker_id and speaker_confidence >= 0.8:
                normalized_author_id = speaker_id
                speaker_reliable = True
            else:
                normalized_author_id = f"audio_speaker_unresolved:{author_id}"
                speaker_reliable = False

        return {
            "author_id": normalized_author_id,
            "content": normalized_content,
            "is_audio_service": is_audio_service,
            "audio_speaker_reliable": speaker_reliable,
        }

    async def compute_channel(
        self,
        guild_id: str,
        channel_id: str,
        window_minutes: int,
        now_ts: Optional[str] = None,
    ) -> BarcelloResult:
        end_dt = self._parse_ts(now_ts) if now_ts else datetime.now(timezone.utc)
        window_end_ts = end_dt.isoformat()
        cache_key = (guild_id, channel_id, window_minutes, window_end_ts)
        now_epoch = datetime.now(timezone.utc).timestamp()
        cached = self._cache.get(cache_key)
        if cached and cached[0] > now_epoch:
            self._metrics["cache_hit"] += 1
            cached[1].metrics["cache_hit"] = True
            return cached[1]

        snapshot = await self._database.get_barcello_snapshot(
            guild_id=guild_id,
            channel_id=channel_id,
            window_minutes=window_minutes,
            window_end_ts=window_end_ts,
        )
        if snapshot:
            result = await self._result_from_snapshot(snapshot, end_dt, window_minutes)
            self._cache_result(cache_key, result)
            return result

        window_start_dt = end_dt - timedelta(minutes=window_minutes)
        window_start_ts = window_start_dt.isoformat()
        messages = await self._database.fetch_messages_in_range(
            channel_id=channel_id,
            start_ts=window_start_ts,
            end_ts=window_end_ts,
            limit=2000,
        )
        messages = await self._enrich_reply_target_authors(messages)

        previous = await self._database.get_barcello_snapshot_before(
            guild_id=guild_id,
            channel_id=channel_id,
            window_minutes=window_minutes,
            window_end_ts=window_end_ts,
        )
        previous_metrics = json.loads(previous["metrics_json"]) if previous else {}
        member_name_map = await self._database.get_member_name_map(guild_id) if hasattr(self._database, "get_member_name_map") else {}
        metrics = self._compute_metrics(messages, window_minutes, member_name_map=member_name_map)
        metrics["cache_hit"] = False
        self._apply_temporal_context(metrics, previous_metrics=previous_metrics, previous_score=int(previous["score"]) if previous else None)
        score_config = await self._get_score_config()
        reasons, score = self._score_from_metrics(metrics, score_config)
        color = await self.get_color(score)

        trend = await self._compute_trend(guild_id, channel_id, window_minutes, window_end_ts, score, metrics)
        advice = self._build_advice(metrics, score)

        result = BarcelloResult(
            score=score,
            color=color,
            window_start_ts=window_start_ts,
            window_end_ts=window_end_ts,
            reasons=reasons,
            metrics=metrics,
            trend=trend,
            advice=advice,
        )

        computed_ts = datetime.now(timezone.utc).isoformat()
        await self._database.put_barcello_snapshot(
            guild_id=guild_id,
            channel_id=channel_id,
            window_minutes=window_minutes,
            window_end_ts=window_end_ts,
            score=score,
            reasons_json=json.dumps(reasons),
            metrics_json=json.dumps(metrics),
            computed_ts=computed_ts,
        )
        if hasattr(self._database, "put_barcello_window_analysis"):
            await self._database.put_barcello_window_analysis(
                guild_id=guild_id,
                channel_id=channel_id,
                window_end_ts=window_end_ts,
                window_minutes=window_minutes,
                metrics_json=json.dumps(metrics),
                reasons_json=json.dumps(reasons),
            )
        if hasattr(self._database, "put_barcello_message_classifications"):
            await self._database.put_barcello_message_classifications(
                guild_id=guild_id,
                channel_id=channel_id,
                window_end_ts=window_end_ts,
                items_json=json.dumps(metrics.get("message_classifications", [])),
            )
        self._metrics["last_compute_ts"] = computed_ts
        last_scores = self._metrics["last_score_by_channel"]
        last_scores_key = f"{guild_id}:{channel_id}"
        last_scores[last_scores_key] = score
        if len(last_scores) > 20:
            last_scores.pop(next(iter(last_scores)))

        self._cache_result(cache_key, result)
        return result

    async def get_current_color(
        self,
        guild_id: str,
        *,
        channel_id: str,
        window_minutes: int = 180,
    ) -> str:
        result = await self.compute_channel(guild_id, channel_id, window_minutes)
        return str(result.color)

    async def get_current_status(
        self,
        guild_id: str,
        *,
        channel_id: str,
        window_minutes: int = 180,
    ) -> dict[str, object]:
        result = await self.compute_channel(guild_id, channel_id, window_minutes)
        return {
            "score": result.score,
            "color": result.color,
            "reason": self._main_reason_key(result.reasons),
            "metrics": result.metrics,
            "trend": result.trend,
        }

    async def compute_pair(
        self,
        guild_id: str,
        channel_id: str,
        user_a_id: str,
        user_b_id: str,
        window_minutes: int,
        now_ts: Optional[str] = None,
    ) -> BarcelloResult:
        end_dt = self._parse_ts(now_ts) if now_ts else datetime.now(timezone.utc)
        window_end_ts = end_dt.isoformat()
        window_start_dt = end_dt - timedelta(minutes=window_minutes)
        window_start_ts = window_start_dt.isoformat()
        messages = await self._database.fetch_messages_in_range(
            channel_id=channel_id,
            start_ts=window_start_ts,
            end_ts=window_end_ts,
            limit=2000,
        )
        messages = await self._enrich_reply_target_authors(messages)

        user_a_key = str(user_a_id)
        user_b_key = str(user_b_id)
        pair_messages = [
            message
            for message in messages
            if (self._mget(message, "author_id") or "") in {user_a_key, user_b_key}
        ]

        member_name_map = await self._database.get_member_name_map(guild_id) if hasattr(self._database, "get_member_name_map") else {}
        metrics = self._compute_metrics(pair_messages, window_minutes, member_name_map=member_name_map)
        metrics["cache_hit"] = False
        pair_metrics = self._compute_pair_metrics(pair_messages, user_a_key, user_b_key)
        metrics.update(pair_metrics)
        pair_key = ":".join(sorted([user_a_key, user_b_key]))
        previous_score = self._metrics["last_score_by_pair"].get(pair_key)
        self._apply_temporal_context(metrics, previous_metrics={}, previous_score=previous_score)
        score_config = await self._get_score_config()
        reasons, score = self._score_from_metrics(metrics, score_config)
        color = await self.get_color(score)

        last_scores = self._metrics["last_score_by_pair"]
        trend = self._build_trend(score, previous_score) if previous_score is not None else None
        last_scores[pair_key] = score
        if len(last_scores) > 50:
            last_scores.pop(next(iter(last_scores)))

        advice = self._build_advice(metrics, score)

        return BarcelloResult(
            score=score,
            color=color,
            window_start_ts=window_start_ts,
            window_end_ts=window_end_ts,
            reasons=reasons,
            metrics=metrics,
            trend=trend,
            advice=advice,
        )

    async def compute_channel_range(
        self,
        guild_id: str,
        channel_id: str,
        start_ts: str,
        end_ts: str,
    ) -> BarcelloResult:
        start_dt = self._parse_ts(start_ts)
        end_dt = self._parse_ts(end_ts)
        if end_dt < start_dt:
            start_dt, end_dt = end_dt, start_dt
        window_start_ts = start_dt.isoformat()
        window_end_ts = end_dt.isoformat()
        window_minutes = max(1, int((end_dt - start_dt).total_seconds() / 60))
        messages = await self._database.fetch_messages_in_range(
            channel_id=channel_id,
            start_ts=window_start_ts,
            end_ts=window_end_ts,
            limit=2000,
        )
        messages = await self._enrich_reply_target_authors(messages)
        member_name_map = await self._database.get_member_name_map(guild_id) if hasattr(self._database, "get_member_name_map") else {}
        metrics = self._compute_metrics(messages, window_minutes, member_name_map=member_name_map)
        metrics["cache_hit"] = False
        self._apply_temporal_context(metrics, previous_metrics={}, previous_score=None)
        score_config = await self._get_score_config()
        reasons, score = self._score_from_metrics(metrics, score_config)
        color = await self.get_color(score)
        advice = self._build_advice(metrics, score)
        return BarcelloResult(
            score=score,
            color=color,
            window_start_ts=window_start_ts,
            window_end_ts=window_end_ts,
            reasons=reasons,
            metrics=metrics,
            trend=None,
            advice=advice,
        )

    async def compute_pair_range(
        self,
        guild_id: str,
        channel_id: str,
        user_a_id: str,
        user_b_id: str,
        start_ts: str,
        end_ts: str,
    ) -> BarcelloResult:
        start_dt = self._parse_ts(start_ts)
        end_dt = self._parse_ts(end_ts)
        if end_dt < start_dt:
            start_dt, end_dt = end_dt, start_dt
        window_start_ts = start_dt.isoformat()
        window_end_ts = end_dt.isoformat()
        window_minutes = max(1, int((end_dt - start_dt).total_seconds() / 60))
        messages = await self._database.fetch_messages_in_range(
            channel_id=channel_id,
            start_ts=window_start_ts,
            end_ts=window_end_ts,
            limit=2000,
        )
        messages = await self._enrich_reply_target_authors(messages)
        user_a_key = str(user_a_id)
        user_b_key = str(user_b_id)
        pair_messages = [
            message
            for message in messages
            if (self._mget(message, "author_id") or "") in {user_a_key, user_b_key}
        ]
        member_name_map = await self._database.get_member_name_map(guild_id) if hasattr(self._database, "get_member_name_map") else {}
        metrics = self._compute_metrics(pair_messages, window_minutes, member_name_map=member_name_map)
        metrics["cache_hit"] = False
        pair_metrics = self._compute_pair_metrics(pair_messages, user_a_key, user_b_key)
        metrics.update(pair_metrics)
        self._apply_temporal_context(metrics, previous_metrics={}, previous_score=None)
        score_config = await self._get_score_config()
        reasons, score = self._score_from_metrics(metrics, score_config)
        color = await self.get_color(score)
        advice = self._build_advice(metrics, score)
        return BarcelloResult(
            score=score,
            color=color,
            window_start_ts=window_start_ts,
            window_end_ts=window_end_ts,
            reasons=reasons,
            metrics=metrics,
            trend=None,
            advice=advice,
        )

    async def get_color(self, score: int) -> str:
        ranges = await self._get_color_ranges()
        for color_range in ranges:
            if color_range["min"] <= score <= color_range["max"]:
                return color_range.get("label") or color_range["color"]
        return ranges[-1].get("label") or ranges[-1]["color"]

    def status(self) -> dict[str, Any]:
        return {
            "active": True,
            "state": "running",
            "metrics": dict(self._metrics),
        }

    @staticmethod
    def _clamp_score(score: float) -> int:
        return max(0, min(100, int(round(score))))

    async def _get_color_ranges(self) -> list[dict[str, Any]]:
        raw = await self._database.get_setting("barcello.color_ranges")
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list) and parsed:
                    return sorted(parsed, key=lambda item: item.get("min", 0))
            except json.JSONDecodeError:
                logger.warning("Invalid JSON in setting barcello.color_ranges")
        return DEFAULT_COLOR_RANGES

    async def _get_score_config(self) -> dict[str, Any]:
        raw = await self._database.get_setting("barcello.weights_json")
        base = {
            "rules": DEFAULT_SCORE_WEIGHTS,
            "weights": DEFAULT_WEIGHT_MULTIPLIERS,
            "mitigation": DEFAULT_MITIGATION_FACTORS,
        }
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    rules = dict(DEFAULT_SCORE_WEIGHTS)
                    weights = dict(DEFAULT_WEIGHT_MULTIPLIERS)
                    mitigation = dict(DEFAULT_MITIGATION_FACTORS)
                    if "weights" in parsed or "mitigation" in parsed or "rules" in parsed:
                        if isinstance(parsed.get("rules"), dict):
                            for key, value in parsed["rules"].items():
                                if isinstance(value, dict) and isinstance(rules.get(key), dict):
                                    rules[key] = {**rules.get(key, {}), **value}
                                else:
                                    rules[key] = value
                        if isinstance(parsed.get("weights"), dict):
                            weights.update(parsed.get("weights", {}))
                        if isinstance(parsed.get("mitigation"), dict):
                            mitigation.update(parsed.get("mitigation", {}))
                    else:
                        for key, value in parsed.items():
                            if isinstance(value, dict) and isinstance(rules.get(key), dict):
                                rules[key] = {**rules.get(key, {}), **value}
                            else:
                                rules[key] = value
                    return {"rules": rules, "weights": weights, "mitigation": mitigation}
            except json.JSONDecodeError:
                logger.warning("Invalid JSON in setting barcello.weights_json")
        return base

    async def _compute_trend(
        self,
        guild_id: str,
        channel_id: str,
        window_minutes: int,
        window_end_ts: str,
        score: int,
        current_metrics: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        previous = await self._database.get_barcello_snapshot_before(
            guild_id=guild_id,
            channel_id=channel_id,
            window_minutes=window_minutes,
            window_end_ts=window_end_ts,
        )
        if not previous:
            return None
        prev_score = int(previous["score"])
        previous_metrics_raw = previous["metrics_json"] if "metrics_json" in previous.keys() else ""
        previous_metrics = json.loads(previous_metrics_raw) if previous_metrics_raw else {}
        direction = self._build_trend(score, prev_score)["direction"]
        latch_level = float(current_metrics.get("conflict_latch_level") or 0.0)
        if latch_level >= 0.3 and direction == "improving":
            direction = "stable"
        current_color = await self.get_color(score)
        prev_color = await self.get_color(prev_score)
        dominant_driver = self._choose_dominant_driver(
            current_metrics=current_metrics,
            previous_metrics=previous_metrics,
            direction=direction,
            current_color=current_color,
        )
        recovery_type = self._choose_recovery_type(
            direction=direction,
            current_metrics=current_metrics,
            previous_metrics=previous_metrics,
        )
        minutes_since_same_state = await self._minutes_since_last_same_color(
            guild_id=guild_id,
            channel_id=channel_id,
            window_minutes=window_minutes,
            window_end_ts=window_end_ts,
            current_color=current_color,
            fallback_minutes=window_minutes,
        )
        return self._build_trend(
            score,
            prev_score,
            dominant_driver=dominant_driver,
            stored_color=current_color,
            prev_color=prev_color,
            recovery_type=recovery_type,
            message_count_current_window=int(current_metrics.get("message_count") or 0),
            message_count_previous_window=int(previous_metrics.get("message_count") or 0),
            minutes_since_same_state=minutes_since_same_state,
            latch_active=bool(current_metrics.get("conflict_latch_active") or False),
        )

    @staticmethod
    def _build_trend(
        score: int,
        prev_score: int,
        *,
        dominant_driver: str = "",
        stored_color: str = "",
        prev_color: str = "",
        recovery_type: str = "",
        message_count_current_window: int = 0,
        message_count_previous_window: int = 0,
        minutes_since_same_state: int = 0,
        latch_active: bool = False,
    ) -> dict[str, Any]:
        delta = score - prev_score
        if abs(delta) < 5:
            direction = "stable"
        elif delta > 0:
            direction = "improving"
        else:
            direction = "worsening"
        return {
            "direction": direction,
            "delta": delta,
            "delta_score": delta,
            "dominant_driver": dominant_driver,
            "stored_color": stored_color,
            "prev_color": prev_color,
            "recovery_type": recovery_type,
            "message_count_current_window": int(message_count_current_window or 0),
            "message_count_previous_window": int(message_count_previous_window or 0),
            "minutes_since_same_state": int(max(0, minutes_since_same_state or 0)),
            "latch_active": bool(latch_active),
        }

    async def _minutes_since_last_same_color(
        self,
        *,
        guild_id: str,
        channel_id: str,
        window_minutes: int,
        window_end_ts: str,
        current_color: str,
        fallback_minutes: int,
    ) -> int:
        history = []
        if hasattr(self._database, "get_barcello_snapshots_before"):
            history = await self._database.get_barcello_snapshots_before(
                guild_id=guild_id,
                channel_id=channel_id,
                window_minutes=window_minutes,
                window_end_ts=window_end_ts,
                limit=72,
            )
        if not history:
            return int(max(1, fallback_minutes))
        current_dt = self._parse_ts(window_end_ts)
        for row in history:
            candidate_score = int(row["score"])
            candidate_color = await self.get_color(candidate_score)
            if candidate_color != current_color:
                continue
            candidate_dt = self._parse_ts(row["window_end_ts"])
            delta_minutes = int(max(1, round((current_dt - candidate_dt).total_seconds() / 60.0)))
            return delta_minutes
        return int(max(1, fallback_minutes))

    def _cache_result(self, cache_key: tuple[str, str, int, str], result: BarcelloResult) -> None:
        expires = datetime.now(timezone.utc).timestamp() + self._cache_ttl
        self._cache[cache_key] = (expires, result)

    async def _result_from_snapshot(
        self,
        snapshot: Any,
        end_dt: datetime,
        window_minutes: int,
    ) -> BarcelloResult:
        window_end_ts = snapshot["window_end_ts"]
        window_start_ts = (end_dt - timedelta(minutes=window_minutes)).isoformat()
        reasons = json.loads(snapshot["reasons_json"])
        metrics = json.loads(snapshot["metrics_json"])
        metrics["cache_hit"] = False
        score = int(snapshot["score"])
        color = await self.get_color(score)
        trend = await self._compute_trend(
            snapshot["guild_id"],
            snapshot["channel_id"],
            snapshot["window_minutes"],
            window_end_ts,
            score,
            metrics,
        )
        advice = self._build_advice(metrics, score)
        return BarcelloResult(
            score=score,
            color=color,
            window_start_ts=window_start_ts,
            window_end_ts=window_end_ts,
            reasons=reasons,
            metrics=metrics,
            trend=trend,
            advice=advice,
        )

    def _compute_metrics(
        self,
        messages: list[Any],
        window_minutes: int,
        *,
        member_name_map: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        message_count = 0
        timestamps: list[datetime] = []
        authors: list[str] = []
        classifications: list[dict[str, Any]] = []
        total_letters = 0
        uppercase_letters = 0
        mention_count = 0
        reply_count = 0
        directed_conflict_count = 0
        venting_count = 0
        external_conflict_report_count = 0
        deescalation_count = 0
        hostility_sum = 0.0
        calming_sum = 0.0
        aggressive_directed = 0
        toxicity_sum = 0.0
        aggression_sum = 0.0
        profanity_hits_total = 0
        insult_hits_total = 0
        blasphemy_hits_total = 0
        challenge_hits_total = 0
        hostile_mentions_count = 0
        playful_hits_total = 0
        affectionate_hits_total = 0
        directed_pairs: dict[tuple[str, str], int] = {}
        directed_event_flags: list[tuple[datetime, int, int]] = []
        event_records: list[dict[str, Any]] = []
        target_confidence_sum = 0.0
        audio_message_count = 0
        audio_unreliable_speaker_count = 0
        recent_pair_ts: dict[tuple[str, str], datetime] = {}
        known_user_ids = {
            str(self._mget(message, "author_id") or "").strip()
            for message in messages
            if str(self._mget(message, "author_id") or "").strip()
        }
        if member_name_map:
            known_user_ids.update(str(uid).strip() for uid in member_name_map.keys() if str(uid).strip())
        member_name_index = self._build_member_name_index(member_name_map or {})

        for message in messages:
            normalized = self._normalize_message_for_analysis(message)
            author_id = str(normalized["author_id"] or "unknown")
            content = str(normalized["content"] or "").strip()
            is_audio_service = bool(normalized["is_audio_service"])
            audio_speaker_reliable = bool(normalized["audio_speaker_reliable"])
            if is_audio_service:
                audio_message_count += 1
                if not audio_speaker_reliable:
                    audio_unreliable_speaker_count += 1
            if not content:
                continue
            message_count += 1
            ts = self._parse_ts(self._mget(message, "ts"))
            mentions = self._parse_mentions(message, content)
            reply_to_id = str(self._mget(message, "reply_to_author_id") or "").strip()
            if reply_to_id:
                reply_count += 1
            mention_count += len(mentions)
            total_letters += sum(1 for ch in content if ch.isalpha())
            uppercase_letters += sum(1 for ch in content if ch.isalpha() and ch.isupper())

            classification = self._classify_message(
                content=content,
                author_id=author_id,
                mentions=mentions,
                reply_to_id=reply_to_id,
                known_user_ids=known_user_ids,
                member_name_index=member_name_index,
                has_recent_back_and_forth=self._has_recent_back_and_forth(
                    recent_pair_ts=recent_pair_ts,
                    author_id=author_id,
                    mentions=mentions,
                    reply_to_id=reply_to_id,
                    ts=ts,
                ),
                allow_direct_conflict=(not is_audio_service) or audio_speaker_reliable,
            )
            classifications.append(classification)
            target_confidence = float(classification.get("target_confidence") or 0.0)
            target_confidence_sum += target_confidence
            hostility_sum += float(classification["conflict_score"])
            calming_sum += float(classification["calming_score"])
            toxicity_sum += float(classification["toxicity_score"])
            aggression_sum += float(classification["aggression_score"])
            profanity_hits_total += int(classification.get("profanity_hits") or 0)
            insult_hits_total += int(classification.get("insult_hits") or 0)
            blasphemy_hits_total += int(classification.get("blasphemy_hits") or 0)
            challenge_hits_total += int(classification.get("challenge_hits") or 0)
            hostile_mentions_count += int(classification.get("hostile_mention") or 0)
            playful_hits_total += int(classification.get("playful_hits") or 0)
            affectionate_hits_total += int(classification.get("affectionate_hits") or 0)
            is_directed_conflict = (
                classification["classification_label"] == "directed_internal_conflict"
                and target_confidence >= 0.6
            )
            if is_directed_conflict:
                directed_conflict_count += 1
            if classification["classification_label"] == "venting_isolated":
                venting_count += 1
            if classification["classification_label"] in {"external_conflict_report", "external_or_venting"}:
                external_conflict_report_count += 1
            if classification["classification_label"] == "deescalation":
                deescalation_count += 1
            target_id = str(classification.get("primary_target_id") or "")
            if is_directed_conflict and target_id:
                directed_pairs[(author_id, target_id)] = directed_pairs.get((author_id, target_id), 0) + 1
            if (
                is_directed_conflict
                and float(classification["aggression_score"]) > 0.55
                and float(classification["directedness_score"]) >= 0.55
            ):
                aggressive_directed += 1
            if target_id:
                recent_pair_ts[(author_id, target_id)] = ts
            directed_event_flags.append(
                (
                    ts,
                    1 if is_directed_conflict else 0,
                    1 if (is_directed_conflict and float(classification["aggression_score"]) >= 0.6) else 0,
                )
            )
            event_records.append(
                {
                    "ts": ts,
                    "author_id": author_id,
                    "target_id": target_id,
                    "mentions": mentions,
                    "reply_to_id": reply_to_id,
                    "is_directed_conflict": is_directed_conflict,
                    "aggression_score": float(classification["aggression_score"]),
                    "toxicity_score": float(classification["toxicity_score"]),
                    "directedness_score": float(classification["directedness_score"]),
                    "hostile_mention": int(classification.get("hostile_mention") or 0),
                    "target_confidence": round(target_confidence, 3),
                    "profanity_hits": int(classification.get("profanity_hits") or 0),
                    "insult_hits": int(classification.get("insult_hits") or 0),
                    "second_person": int(bool(re.search(r"\b(tu|voi|sei|stai|fai|dici|ti)\b", self._normalize_text(content)))),
                }
            )

            timestamps.append(ts)
            authors.append(author_id)

        duration_minutes = max(window_minutes, 1)
        msg_per_min = message_count / duration_minutes
        caps_ratio = (uppercase_letters / total_letters) if total_letters else 0.0
        mention_per_min = mention_count / duration_minutes
        unique_users = len(set(authors))
        reply_density = (reply_count / message_count) if message_count else 0.0
        hostility_index = (hostility_sum / message_count) if message_count else 0.0
        toxicity_index = (toxicity_sum / message_count) if message_count else 0.0
        aggression_index = (aggression_sum / message_count) if message_count else 0.0
        venting_index = (venting_count / message_count) if message_count else 0.0
        direct_conflict_index = (directed_conflict_count / message_count) if message_count else 0.0
        calming_index = (calming_sum / message_count) if message_count else 0.0
        challenge_index = (challenge_hits_total / message_count) if message_count else 0.0
        hostile_mentions_index = (hostile_mentions_count / message_count) if message_count else 0.0
        playful_index = (playful_hits_total / message_count) if message_count else 0.0
        affectionate_index = (affectionate_hits_total / message_count) if message_count else 0.0
        reply_conflict_density = (directed_conflict_count / max(reply_count, 1)) if message_count else 0.0
        proportion_of_deescalation = (deescalation_count / message_count) if message_count else 0.0
        reciprocal_conflict_pairs = self._count_reciprocal_pairs(directed_pairs)
        reciprocal_conflict_pairs_high_intensity = self._count_reciprocal_pairs(directed_pairs, min_each_direction=2)
        aggressive_directed += reciprocal_conflict_pairs_high_intensity * 2

        avg_target_confidence = (target_confidence_sum / message_count) if message_count else 0.0

        author_counts: dict[str, int] = {}
        for author in authors:
            author_counts[author] = author_counts.get(author, 0) + 1
        top_counts = sorted(author_counts.values(), reverse=True)
        top1_author_share = (top_counts[0] / message_count) if message_count and top_counts else 0
        top3_author_share = (sum(top_counts[:3]) / message_count) if message_count and top_counts else 0

        max_msgs_per_minute = 0
        std_msgs_per_minute = 0.0
        burst_ratio = 0.0
        if timestamps:
            end_dt = max(timestamps)
            start_dt = end_dt - timedelta(minutes=duration_minutes)
            buckets = [0 for _ in range(duration_minutes)]
            for ts in timestamps:
                index = int((ts - start_dt).total_seconds() // 60)
                if 0 <= index < duration_minutes:
                    buckets[index] += 1
            max_msgs_per_minute = max(buckets) if buckets else 0
            if buckets:
                std_msgs_per_minute = statistics.pstdev(buckets)
            if msg_per_min > 0:
                burst_ratio = max_msgs_per_minute / msg_per_min
        direct_conflict_burst_peak, aggressive_directed_burst_peak = self._compute_direct_conflict_burst_peaks(
            directed_event_flags=directed_event_flags,
            window_minutes=duration_minutes,
        )
        mutual_direct_conflict_burst = reciprocal_conflict_pairs_high_intensity
        micro_window = self._compute_local_worst_segment(event_records)
        conflict_bursts = self._detect_conflict_bursts(event_records)
        active_burst = conflict_bursts[-1] if conflict_bursts else None

        return {
            "message_count": message_count,
            "unique_users": unique_users,
            "window_minutes": window_minutes,
            "msg_per_min": round(msg_per_min, 2),
            "caps_ratio": round(caps_ratio, 3),
            "mention_count": mention_count,
            "mention_per_min": round(mention_per_min, 2),
            "reply_density": round(reply_density, 3),
            "hostility_index": round(hostility_index, 3),
            "toxicity_index": round(toxicity_index, 3),
            "aggression_index": round(aggression_index, 3),
            "venting_index": round(venting_index, 3),
            "direct_conflict_index": round(direct_conflict_index, 3),
            "calming_index": round(calming_index, 3),
            "challenge_signals": round(challenge_index, 3),
            "hostile_mentions": round(hostile_mentions_index, 3),
            "avg_target_confidence": round(avg_target_confidence, 3),
            "playful_index": round(playful_index, 3),
            "affectionate_index": round(affectionate_index, 3),
            "reply_conflict_density": round(reply_conflict_density, 3),
            "profanity_hits": profanity_hits_total,
            "insult_hits": insult_hits_total,
            "blasphemy_hits": blasphemy_hits_total,
            "proportion_of_directed_conflict": round(direct_conflict_index, 3),
            "proportion_of_venting": round(venting_index, 3),
            "external_conflict_report_index": round((external_conflict_report_count / message_count) if message_count else 0.0, 3),
            "proportion_of_deescalation": round(proportion_of_deescalation, 3),
            "reciprocal_conflict_pairs": reciprocal_conflict_pairs,
            "reciprocal_conflict_pairs_high_intensity": reciprocal_conflict_pairs_high_intensity,
            "aggressive_directed_count": aggressive_directed,
            "direct_conflict_burst_peak": direct_conflict_burst_peak,
            "aggressive_directed_burst_peak": aggressive_directed_burst_peak,
            "mutual_direct_conflict_burst": mutual_direct_conflict_burst,
            "local_worst_segment": micro_window,
            "local_worst_segment_score": round(float(micro_window.get("severity", 0.0)), 3),
            "local_worst_segment_directed_conflict": int(micro_window.get("directed_conflict_count", 0)),
            "conflict_bursts": conflict_bursts,
            "conflict_burst_count": len(conflict_bursts),
            "active_conflict_burst_severity": round(float(active_burst.get("severity", 0.0)) if active_burst else 0.0, 3),
            "active_conflict_burst_reciprocity": bool(active_burst.get("reciprocity")) if active_burst else False,
            "top1_author_share": round(top1_author_share, 3),
            "top3_author_share": round(top3_author_share, 3),
            "max_msgs_per_minute": max_msgs_per_minute,
            "std_msgs_per_minute": round(std_msgs_per_minute, 2),
            "burst_ratio": round(burst_ratio, 2),
            "reply_war": reciprocal_conflict_pairs > 0 and avg_target_confidence >= 0.6,
            "audio_message_count": audio_message_count,
            "audio_unreliable_speaker_count": audio_unreliable_speaker_count,
            "message_classifications": classifications,
        }

    def _compute_pair_metrics(
        self,
        messages: list[Any],
        user_a_id: str,
        user_b_id: str,
    ) -> dict[str, Any]:
        msg_count_user_a = 0
        msg_count_user_b = 0
        mentions_a_to_b = 0
        mentions_b_to_a = 0
        total_len_a = 0
        total_len_b = 0

        for message in messages:
            author_id = self._mget(message, "author_id") or ""
            content = (self._mget(message, "content", "") or "").strip()
            mentions_raw = self._mget(message, "mentions_json")
            mentions_list: list[str] = []
            if mentions_raw:
                try:
                    parsed = json.loads(mentions_raw)
                    if isinstance(parsed, list):
                        mentions_list = [str(item) for item in parsed]
                except json.JSONDecodeError:
                    mentions_list = []

            if author_id == user_a_id:
                msg_count_user_a += 1
                total_len_a += len(content)
                if mentions_list:
                    mentions_a_to_b += mentions_list.count(user_b_id)
                else:
                    mentions_a_to_b += content.count(f"<@{user_b_id}>")
            elif author_id == user_b_id:
                msg_count_user_b += 1
                total_len_b += len(content)
                if mentions_list:
                    mentions_b_to_a += mentions_list.count(user_a_id)
                else:
                    mentions_b_to_a += content.count(f"<@{user_a_id}>")

        max_msgs = max(msg_count_user_a, msg_count_user_b)
        min_msgs = min(msg_count_user_a, msg_count_user_b)
        balance_ratio = round((min_msgs / max_msgs), 3) if max_msgs else 0.0

        avg_msg_len_a = round(total_len_a / msg_count_user_a, 1) if msg_count_user_a else 0.0
        avg_msg_len_b = round(total_len_b / msg_count_user_b, 1) if msg_count_user_b else 0.0

        return {
            "msg_count_user_a": msg_count_user_a,
            "msg_count_user_b": msg_count_user_b,
            "balance_ratio": balance_ratio,
            "mentions_a_to_b": mentions_a_to_b,
            "mentions_b_to_a": mentions_b_to_a,
            "avg_msg_len_a": avg_msg_len_a,
            "avg_msg_len_b": avg_msg_len_b,
        }

    def _score_from_metrics(self, metrics: dict[str, Any], score_config: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
        del score_config
        penalties: list[dict[str, Any]] = []
        msg_per_min = float(metrics.get("msg_per_min") or 0.0)
        burst_ratio = float(metrics.get("burst_ratio") or 0.0)
        top1_author_share = float(metrics.get("top1_author_share") or 0.0)
        top3_author_share = float(metrics.get("top3_author_share") or 0.0)
        hostility_index = float(metrics.get("hostility_index") or 0.0)
        toxicity_index = float(metrics.get("toxicity_index") or 0.0)
        aggression_index = float(metrics.get("aggression_index") or 0.0)
        direct_conflict_index = float(metrics.get("direct_conflict_index") or 0.0)
        venting_index = float(metrics.get("venting_index") or 0.0)
        calming_index = float(metrics.get("calming_index") or 0.0)
        reply_density = float(metrics.get("reply_density") or 0.0)
        reply_conflict_density = float(metrics.get("reply_conflict_density") or 0.0)
        hostile_mentions = float(metrics.get("hostile_mentions") or 0.0)
        challenge_signals = float(metrics.get("challenge_signals") or 0.0)
        playful_index = float(metrics.get("playful_index") or 0.0)
        affectionate_index = float(metrics.get("affectionate_index") or 0.0)
        caps_ratio = float(metrics.get("caps_ratio") or 0.0)
        aggressive_directed_count = int(metrics.get("aggressive_directed_count") or 0)
        reciprocal_conflict_pairs = int(metrics.get("reciprocal_conflict_pairs") or 0)
        reciprocal_conflict_pairs_high_intensity = int(metrics.get("reciprocal_conflict_pairs_high_intensity") or 0)
        direct_conflict_burst_peak = int(metrics.get("direct_conflict_burst_peak") or 0)
        aggressive_directed_burst_peak = int(metrics.get("aggressive_directed_burst_peak") or 0)
        mutual_direct_conflict_burst = int(metrics.get("mutual_direct_conflict_burst") or 0)
        persistence_conflict = float(metrics.get("persistence_of_conflict_vs_previous_window") or 0.0)
        local_worst_segment_score = float(metrics.get("local_worst_segment_score") or 0.0)
        local_worst_segment_directed = int(metrics.get("local_worst_segment_directed_conflict") or 0)
        conflict_burst_count = int(metrics.get("conflict_burst_count") or 0)
        active_conflict_burst_severity = float(metrics.get("active_conflict_burst_severity") or 0.0)
        active_conflict_burst_reciprocity = bool(metrics.get("active_conflict_burst_reciprocity") or False)
        conflict_latch_level = float(metrics.get("conflict_latch_level") or 0.0)
        conflict_latch_active = bool(metrics.get("conflict_latch_active") or False)
        external_conflict_report_index = float(metrics.get("external_conflict_report_index") or 0.0)
        avg_target_confidence = float(metrics.get("avg_target_confidence") or 0.0)
        message_count = int(metrics.get("message_count") or 0)
        previous_score = metrics.get("previous_score")
        strong_target_gate = avg_target_confidence >= 0.6

        intensity_index = min(
            1.0,
            (0.34 * min(msg_per_min / 10.0, 1.0))
            + (0.18 * min(burst_ratio / 3.5, 1.0))
            + (0.18 * min(reply_density / 0.75, 1.0))
            + (0.15 * min(top1_author_share / 0.75, 1.0))
            + (0.15 * min(top3_author_share / 0.95, 1.0)),
        )
        challenge_pressure = challenge_signals * min(
            1.0,
            (0.35 + (0.75 * direct_conflict_index) + (0.45 * hostile_mentions) + (0.35 * aggression_index)),
        )
        hostility_core = min(
            1.0,
            (0.30 * hostility_index)
            + (0.22 * toxicity_index)
            + (0.18 * aggression_index)
            + (0.18 * direct_conflict_index)
            + (0.05 * challenge_pressure)
            + (0.05 * hostile_mentions),
        )
        metrics["intensity_index"] = round(intensity_index, 3)

        global_window_score = int(
            round(
                (42 * hostility_core)
                + (8 * min(max(0.0, burst_ratio - 1.0) / 3.0, 1.0))
                + (6 * max(0.0, top1_author_share - 0.45))
            )
        )
        if global_window_score > 0:
            penalties.append({"key": "global_window_score", "label": "Pressione globale finestra", "weight": global_window_score, "summary": f"indice {hostility_core:.2f}"})

        target_confidence = min(
            1.0,
            (0.52 * direct_conflict_index)
            + (0.26 * hostile_mentions)
            + (0.08 * min(aggressive_directed_count / 4.0, 1.0))
            + (0.08 * min(direct_conflict_burst_peak / 4.0, 1.0))
            + (0.06 * min(mutual_direct_conflict_burst, 1.0)),
        )
        target_confidence = max(target_confidence, avg_target_confidence)
        directed_conflict_penalty = int(
            round((62 * direct_conflict_index * max(0.35, target_confidence)) + (22 * hostile_mentions) + (5 * aggressive_directed_count))
        )
        if not strong_target_gate:
            directed_conflict_penalty = int(round(directed_conflict_penalty * 0.2))
        directed_conflict_penalty = min(78, directed_conflict_penalty)
        if directed_conflict_penalty > 0:
            penalties.append({"key": "directed_conflict_penalty", "label": "Attacco diretto / dissing", "weight": directed_conflict_penalty, "summary": f"indice {direct_conflict_index:.2f}"})

        escalation_penalty = int(
            round(
                (18 * min(reciprocal_conflict_pairs, 3))
                + (18 * min(reciprocal_conflict_pairs_high_intensity, 2))
                + (26 * reply_conflict_density * max(0.35, target_confidence))
                + (10 * max(0.0, persistence_conflict))
                + (20 * conflict_latch_level)
            )
        )
        if not strong_target_gate:
            escalation_penalty = 0
        escalation_penalty = min(46, escalation_penalty)
        if escalation_penalty > 0:
            penalties.append({"key": "escalation_penalty", "label": "Escalation reale", "weight": escalation_penalty, "summary": f"coppie {reciprocal_conflict_pairs}"})

        local_burst_penalty = int(
            round(
                (12 * min(direct_conflict_burst_peak / 3.0, 1.0))
                + (16 * min(aggressive_directed_burst_peak / 2.0, 1.0))
                + (24 * local_worst_segment_score)
                + (8 * min(local_worst_segment_directed / 2.0, 1.0))
                + (8 * min(conflict_burst_count / 2.0, 1.0))
                + (10 * active_conflict_burst_severity)
                + (8 if active_conflict_burst_reciprocity else 0)
            )
        )
        local_burst_penalty = min(56, local_burst_penalty)
        if local_burst_penalty > 0:
            penalties.append(
                {
                    "key": "local_burst_penalty",
                    "label": "Picco breve ma tossico",
                    "weight": local_burst_penalty,
                    "summary": f"picco {direct_conflict_burst_peak}/3m",
                }
            )

        mutual_direct_conflict_burst_penalty = int(round(22 * min(mutual_direct_conflict_burst, 2)))
        if not strong_target_gate:
            mutual_direct_conflict_burst_penalty = 0
        mutual_direct_conflict_burst_penalty = min(44, mutual_direct_conflict_burst_penalty)
        if mutual_direct_conflict_burst_penalty > 0:
            penalties.append(
                {
                    "key": "mutual_direct_conflict_burst_penalty",
                    "label": "Scambio ostile reciproco",
                    "weight": mutual_direct_conflict_burst_penalty,
                    "summary": f"coppie {mutual_direct_conflict_burst}",
                }
            )

        venting_penalty = int(round(10 * venting_index * max(0.25, 1.0 - (direct_conflict_index * 1.35))))
        if direct_conflict_index < 0.12 and external_conflict_report_index > 0:
            venting_penalty = int(round(venting_penalty * 0.65))
        venting_penalty = min(12, venting_penalty)
        if venting_penalty > 0:
            penalties.append({"key": "venting_penalty", "label": "Sfogo personale", "weight": venting_penalty, "summary": f"indice {venting_index:.2f}"})

        hostility_gate = min(1.0, (0.52 * hostility_core) + (0.48 * direct_conflict_index))
        density_modifier = int(round(14 * intensity_index * hostility_gate * max(0.2, target_confidence)))
        density_modifier = min(18, density_modifier)
        if density_modifier > 0:
            penalties.append({"key": "density_modifier", "label": "Intensità amplifica tensione", "weight": density_modifier, "summary": f"intensità {intensity_index:.2f}"})

        playful_signal = min(1.0, (0.78 * playful_index) + (0.45 * affectionate_index))
        playful_mitigation = int(
            round(24 * intensity_index * playful_signal * max(0.0, 1.0 - (hostility_gate * 1.5)) * max(0.0, 1.0 - (direct_conflict_index * 2.2)))
        )
        if playful_mitigation > 0 and msg_per_min >= 2.0 and direct_conflict_index < 0.24:
            penalties.append({"key": "playful_mitigation", "label": "Chat attiva ma serena", "weight": -playful_mitigation, "summary": f"{msg_per_min:.1f} msg/min"})

        recovery_adjustment = int(round(26 * calming_index * max(0.2, 1.0 - direct_conflict_index) * max(0.2, 1.0 - (conflict_latch_level * 1.4))))
        if conflict_latch_active and msg_per_min < 0.2:
            recovery_adjustment = int(round(recovery_adjustment * 0.4))
        recovery_adjustment = min(24, recovery_adjustment)
        if recovery_adjustment > 0:
            penalties.append({"key": "recovery_adjustment", "label": "Segnali di de-escalation", "weight": -recovery_adjustment, "summary": f"indice {calming_index:.2f}"})

        hysteresis_penalty = 0
        if previous_score is not None and conflict_latch_level > 0.28 and int(previous_score) < 61:
            hysteresis_penalty = int(round(12 * conflict_latch_level))
        if hysteresis_penalty > 0:
            penalties.append({"key": "hysteresis_penalty", "label": "Hysteresis stato", "weight": hysteresis_penalty, "summary": "recupero prudente"})

        if caps_ratio > 0.45 and hostility_gate > 0.35:
            penalties.append({"key": "heated_style", "label": "Linguaggio acceso", "weight": int(round(9 * min(caps_ratio, 1.0))), "summary": f"caps {caps_ratio:.2f}"})
        if msg_per_min < 0.12 and hostility_core < 0.08:
            penalties.append({"key": "empty_chat_flatness", "label": "Calma apparente (chat vuota)", "weight": 4, "summary": "attività molto bassa"})

        penalties.sort(key=lambda item: abs(int(item["weight"])), reverse=True)
        total_penalty = sum(int(item["weight"]) for item in penalties)
        score = self._clamp_score(100 - total_penalty)
        black_gate_ok = self._black_state_gate_passed(
            metrics=metrics,
            direct_conflict_index=direct_conflict_index,
            reciprocal_conflict_pairs=reciprocal_conflict_pairs,
            reply_conflict_density=reply_conflict_density,
            persistence_conflict=persistence_conflict,
            local_worst_segment_directed=local_worst_segment_directed,
            conflict_burst_count=conflict_burst_count,
            message_count=message_count,
            avg_target_confidence=avg_target_confidence,
        )
        metrics["black_gate_passed"] = black_gate_ok
        if score <= 20 and not black_gate_ok:
            penalties.append(
                {
                    "key": "black_gate_block",
                    "label": "Gate anti-collasso (assenza escalation reciproca)",
                    "weight": -21,
                    "summary": "NERO richiede conflitto interno cumulativo",
                }
            )
            score = max(21, score)
        return penalties, score

    @staticmethod
    def _black_state_gate_passed(
        *,
        metrics: dict[str, Any],
        direct_conflict_index: float,
        reciprocal_conflict_pairs: int,
        reply_conflict_density: float,
        persistence_conflict: float,
        local_worst_segment_directed: int,
        conflict_burst_count: int,
        message_count: int,
        avg_target_confidence: float,
    ) -> bool:
        has_direct_internal_conflict = direct_conflict_index >= 0.22 and local_worst_segment_directed >= 2
        has_targeting_signal = float(metrics.get("hostile_mentions") or 0.0) >= 0.08 or reply_conflict_density >= 0.55
        has_reciprocity = reciprocal_conflict_pairs >= 1
        has_persistence = persistence_conflict > 0.04 or conflict_burst_count >= 2 or message_count >= 12
        return bool(
            has_direct_internal_conflict
            and has_targeting_signal
            and has_reciprocity
            and has_persistence
            and avg_target_confidence >= 0.7
        )

    def _parse_mentions(self, message: Any, content: str) -> list[str]:
        mentions_raw = self._mget(message, "mentions_json")
        if mentions_raw:
            try:
                parsed = json.loads(mentions_raw)
                if isinstance(parsed, list):
                    return [str(item) for item in parsed]
            except json.JSONDecodeError:
                logger.debug("Invalid mentions JSON in message payload")
        return re.findall(r"<@!?(\d+)>", content)

    def _classify_message(
        self,
        *,
        content: str,
        author_id: str,
        mentions: list[str],
        reply_to_id: str,
        known_user_ids: set[str],
        member_name_index: dict[str, str],
        has_recent_back_and_forth: bool,
        allow_direct_conflict: bool = True,
    ) -> dict[str, Any]:
        text = self._normalize_text(content)
        profanity_hits = self._count_keyword_hits(text, PROFANITY_KEYWORDS)
        insult_hits = self._count_keyword_hits(text, INSULT_KEYWORDS)
        blasphemy_hits = sum(1 for pattern in BLASPHEMY_PATTERNS if re.search(pattern, text))
        challenge_hits = sum(1 for pattern in CHALLENGE_PATTERNS if re.search(pattern, text))
        aggressive_hits = sum(1 for pattern in AGGRESSIVE_PATTERNS if re.search(pattern, text))
        negative_hits = self._count_keyword_hits(text, NEGATIVE_KEYWORDS)
        calming_hits = sum(text.count(word) for word in CALMING_KEYWORDS)
        venting_hits = sum(1 for pattern in VENTING_PATTERNS if re.search(pattern, text))
        external_conflict_hits = sum(1 for marker in EXTERNAL_CONFLICT_MARKERS if marker in text)
        second_person_hits = sum(1 for pattern in SECOND_PERSON_PATTERNS if re.search(pattern, text))
        playful_hits = sum(1 for marker in PLAYFUL_MARKERS if marker in text)
        affectionate_hits = sum(1 for marker in AFFECTIONATE_MARKERS if marker in text)
        repeated_punctuation = content.count("!!") + content.count("??")
        caps_ratio = self._caps_ratio(content)
        has_direct_target = bool(mentions or reply_to_id or second_person_hits > 0)
        has_hard_target = bool(mentions or reply_to_id)
        target_type = "none"
        primary_target_id = ""
        matched_user_id = self._match_user_in_text(text=text, author_id=author_id, known_user_ids=known_user_ids, member_name_index=member_name_index)
        unmatched_name_signal = 1 if self._has_unmatched_name_signal(content=content, matched_user_id=matched_user_id) else 0
        if mentions:
            target_type = "user"
            primary_target_id = mentions[0]
        elif reply_to_id:
            target_type = "user"
            primary_target_id = reply_to_id
        elif matched_user_id:
            target_type = "user"
            primary_target_id = matched_user_id
        elif second_person_hits > 0:
            target_type = "generic"
        if "ragazzi" in text or "raga" in text or "voi" in text:
            target_type = "group"

        directed_language_pressure = min(
            1.0,
            (0.45 if has_hard_target else 0.0)
            + (0.14 if second_person_hits > 0 and (insult_hits > 0 or profanity_hits > 0 or aggressive_hits > 0) else 0.0)
            + (0.08 if challenge_hits > 0 and (insult_hits > 0 or profanity_hits > 0 or aggressive_hits > 0) else 0.0),
        )
        target_confidence = min(
            1.0,
            max(
                0.0,
                (0.9 if mentions else 0.0)
                + (0.7 if reply_to_id else 0.0)
                + (0.6 if matched_user_id else 0.0)
                + (0.5 if has_recent_back_and_forth else 0.0)
                - (0.4 if unmatched_name_signal else 0.0),
            ),
        )
        playful_confidence = min(1.0, (0.25 * playful_hits) + (0.2 * affectionate_hits))
        direct_conflict_confidence = min(
            1.0,
            (0.45 * target_confidence)
            + (0.28 if insult_hits > 0 else 0.0)
            + (0.16 if has_hard_target and (profanity_hits > 0 or blasphemy_hits > 0) else 0.0)
            + (0.08 if aggressive_hits > 0 and has_hard_target else 0.0)
            + (0.08 if challenge_hits > 0 and (insult_hits > 0 or profanity_hits > 0) else 0.0)
            + (0.17 if has_hard_target and second_person_hits > 0 and (insult_hits > 0 or profanity_hits > 0 or blasphemy_hits > 0) else 0.0)
            - (0.22 if playful_confidence > 0.3 and insult_hits <= 1 else 0.0),
        )

        toxicity_base = (
            0.07 * profanity_hits
            + 0.27 * insult_hits
            + 0.11 * blasphemy_hits
            + 0.08 * negative_hits
        )
        directed_toxic_boost = (
            (0.16 if profanity_hits > 0 and second_person_hits > 0 else 0.0)
            + (0.18 if profanity_hits > 0 and has_hard_target else 0.0)
            + (0.2 if insult_hits > 0 and has_hard_target else 0.0)
            + (0.1 if blasphemy_hits > 0 and has_hard_target else 0.0)
        )
        playful_softener = (0.13 if playful_hits > 0 and not has_hard_target else 0.0) + (
            0.08 if affectionate_hits > 0 and insult_hits == 0 else 0.0
        )
        toxicity_score = min(1.0, max(0.0, toxicity_base + directed_toxic_boost - playful_softener))
        aggression_score = min(
            1.0,
            (0.62 * toxicity_score)
            + (0.26 if repeated_punctuation else 0.0)
            + (0.22 if caps_ratio > 0.35 else 0.0)
            + (0.14 * aggressive_hits)
            + (0.06 * challenge_hits)
            + (0.22 * directed_language_pressure),
        )
        directedness_score = min(1.0, directed_language_pressure + (0.1 if target_type == "group" else 0.0))
        profanity_score = min(1.0, 0.2 * profanity_hits + 0.4 * blasphemy_hits)
        venting_score = min(1.0, 0.5 * venting_hits + (0.15 if "io" in text and not has_direct_target else 0.0))
        calming_score = min(1.0, 0.45 * calming_hits)
        conflict_score = min(
            1.0,
            (aggression_score * 0.38)
            + (directedness_score * 0.38)
            + (toxicity_score * 0.24),
        )
        hostile_mentions = 1 if has_hard_target and (insult_hits > 0 or profanity_hits > 0 or aggressive_hits > 0) else 0

        label = "neutral"
        target_bucket = "external_or_venting"
        if target_confidence >= 0.75:
            target_bucket = "directed_internal_conflict"
        elif target_confidence >= 0.4:
            target_bucket = "ambiguous_target"

        if calming_score >= 0.35:
            label = "deescalation"
        elif (
            allow_direct_conflict
            and target_bucket == "directed_internal_conflict"
            and direct_conflict_confidence >= 0.58
            and directedness_score >= 0.5
            and (
            insult_hits > 0
            or (profanity_hits > 0 and second_person_hits > 0)
            or (profanity_hits > 0 and has_hard_target)
            or (challenge_hits > 0 and (insult_hits > 0 or aggressive_hits > 0))
            )
        ):
            label = "directed_internal_conflict"
        elif (
            allow_direct_conflict
            and target_bucket == "directed_internal_conflict"
            and conflict_score >= 0.55
            and direct_conflict_confidence >= 0.52
            and directedness_score >= 0.5
            and (
            aggression_score >= 0.35 or insult_hits > 0 or (profanity_hits > 0 and has_hard_target)
            )
        ):
            label = "directed_internal_conflict"
        elif target_bucket == "ambiguous_target" and (aggression_score >= 0.35 or toxicity_score >= 0.35):
            label = "ambiguous_target"
        elif (external_conflict_hits > 0 or (venting_hits > 0 and "mi " in text)) and not has_hard_target:
            label = "external_or_venting"
        elif blasphemy_hits > 0 and not has_direct_target:
            label = "venting_isolated"
        elif venting_score >= 0.4 and directedness_score < 0.4:
            label = "venting_isolated"
        elif aggression_score >= 0.4 and directedness_score < 0.5:
            label = "heated_non_conflict"
        elif "grazie" in text or "brav" in text:
            label = "positive"

        result = {
            "author_id": author_id,
            "target_type": target_type,
            "primary_target_id": primary_target_id,
            "toxicity_score": round(toxicity_score, 3),
            "aggression_score": round(aggression_score, 3),
            "directedness_score": round(directedness_score, 3),
            "profanity_score": round(profanity_score, 3),
            "venting_score": round(venting_score, 3),
            "calming_score": round(calming_score, 3),
            "conflict_score": round(conflict_score, 3),
            "negative_hits": int(negative_hits),
            "profanity_hits": int(profanity_hits),
            "insult_hits": int(insult_hits),
            "blasphemy_hits": int(blasphemy_hits),
            "challenge_hits": int(challenge_hits),
            "hostile_mention": int(hostile_mentions),
            "playful_hits": int(playful_hits),
            "affectionate_hits": int(affectionate_hits),
            "target_confidence": round(target_confidence, 3),
            "target_bucket": target_bucket,
            "direct_conflict_confidence": round(direct_conflict_confidence, 3),
            "classification_label": label,
        }
        return self._maybe_ai_fallback(result, content)

    @staticmethod
    def _build_member_name_index(member_name_map: dict[str, str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for user_id, raw_name in member_name_map.items():
            normalized_name = BarcelloService._normalize_text(str(raw_name or ""))
            if not normalized_name:
                continue
            for token in re.findall(r"\b[a-z0-9_]{3,}\b", normalized_name):
                out.setdefault(token, str(user_id))
        return out

    @staticmethod
    def _match_user_in_text(
        *,
        text: str,
        author_id: str,
        known_user_ids: set[str],
        member_name_index: dict[str, str],
    ) -> str:
        for token in re.findall(r"\b[a-z0-9_]{3,}\b", text):
            matched_id = member_name_index.get(token)
            if matched_id and matched_id != author_id and matched_id in known_user_ids:
                return matched_id
        return ""

    @staticmethod
    def _has_unmatched_name_signal(content: str, matched_user_id: str) -> bool:
        if matched_user_id:
            return False
        return bool(re.search(r"\b[A-Z][a-z]{2,}\b", content or ""))

    @staticmethod
    def _has_recent_back_and_forth(
        *,
        recent_pair_ts: dict[tuple[str, str], datetime],
        author_id: str,
        mentions: list[str],
        reply_to_id: str,
        ts: datetime,
    ) -> bool:
        candidate_targets = [target for target in mentions if target]
        if reply_to_id:
            candidate_targets.append(reply_to_id)
        for target_id in candidate_targets:
            reverse_key = (target_id, author_id)
            previous_ts = recent_pair_ts.get(reverse_key)
            if previous_ts and (ts - previous_ts) <= timedelta(minutes=8):
                return True
        return False

    @staticmethod
    def _normalize_text(content: str) -> str:
        lowered = (content or "").lower()
        normalized = unicodedata.normalize("NFKD", lowered)
        stripped = "".join(ch for ch in normalized if not unicodedata.combining(ch))
        return re.sub(r"\s+", " ", stripped).strip()

    @staticmethod
    def _count_keyword_hits(text: str, keywords: list[str]) -> int:
        hits = 0
        for token in keywords:
            if len(token) <= 3:
                hits += len(re.findall(rf"\b{re.escape(token)}\b", text))
                continue
            if token.endswith(("at", "it", "zz", "rd", "stronz", "merd", "incazzat")):
                if token in text:
                    hits += 1
                continue
            hits += len(re.findall(rf"\b{re.escape(token)}\w*\b", text))
        return hits

    def _maybe_ai_fallback(self, classification: dict[str, Any], content: str) -> dict[str, Any]:
        del content
        conflict_score = float(classification.get("conflict_score") or 0.0)
        venting_score = float(classification.get("venting_score") or 0.0)
        if 0.35 <= conflict_score <= 0.55 and 0.25 <= venting_score <= 0.55:
            classification["ai_fallback_candidate"] = True
        else:
            classification["ai_fallback_candidate"] = False
        return classification

    @staticmethod
    def _caps_ratio(content: str) -> float:
        total_letters = sum(1 for ch in content if ch.isalpha())
        if total_letters == 0:
            return 0.0
        uppercase_letters = sum(1 for ch in content if ch.isalpha() and ch.isupper())
        return uppercase_letters / total_letters

    @staticmethod
    def _count_reciprocal_pairs(directed_pairs: dict[tuple[str, str], int], min_each_direction: int = 1) -> int:
        count = 0
        seen: set[tuple[str, str]] = set()
        for pair, value in directed_pairs.items():
            reverse = (pair[1], pair[0])
            if pair in seen or reverse in seen:
                continue
            if value >= min_each_direction and directed_pairs.get(reverse, 0) >= min_each_direction:
                count += 1
                seen.add(pair)
                seen.add(reverse)
        return count

    async def _enrich_reply_target_authors(self, messages: list[Any]) -> list[Any]:
        if not messages:
            return messages
        local_author_by_message_id: dict[str, str] = {}
        unresolved_reply_message_ids: set[str] = set()
        normalized_messages: list[dict[str, Any]] = []
        for message in messages:
            normalized = dict(message)
            message_id = str(self._mget(message, "message_id") or "").strip()
            author_id = str(self._mget(message, "author_id") or "").strip()
            if message_id and author_id:
                local_author_by_message_id[message_id] = author_id
            if not str(self._mget(message, "reply_to_author_id") or "").strip():
                reply_message_id = str(self._mget(message, "reply_to_message_id") or "").strip()
                if reply_message_id and reply_message_id not in local_author_by_message_id:
                    unresolved_reply_message_ids.add(reply_message_id)
            normalized_messages.append(normalized)
        remote_author_by_message_id: dict[str, str] = {}
        fetch_authors = getattr(self._database, "fetch_message_authors_by_ids", None)
        if unresolved_reply_message_ids and callable(fetch_authors):
            remote_author_by_message_id = await fetch_authors(list(unresolved_reply_message_ids))
        for message in normalized_messages:
            if str(message.get("reply_to_author_id") or "").strip():
                continue
            reply_message_id = str(message.get("reply_to_message_id") or "").strip()
            if not reply_message_id:
                continue
            resolved_author = local_author_by_message_id.get(reply_message_id) or remote_author_by_message_id.get(reply_message_id)
            if resolved_author:
                message["reply_to_author_id"] = resolved_author
        return normalized_messages

    def _compute_direct_conflict_burst_peaks(
        self,
        *,
        directed_event_flags: list[tuple[datetime, int, int]],
        window_minutes: int,
    ) -> tuple[int, int]:
        if not directed_event_flags:
            return 0, 0
        bucket_count = max(1, window_minutes)
        min_ts = min(item[0] for item in directed_event_flags)
        directed_buckets = [0 for _ in range(bucket_count)]
        aggressive_buckets = [0 for _ in range(bucket_count)]
        for ts, directed_flag, aggressive_flag in directed_event_flags:
            idx = int((ts - min_ts).total_seconds() // 60)
            idx = max(0, min(bucket_count - 1, idx))
            directed_buckets[idx] += directed_flag
            aggressive_buckets[idx] += aggressive_flag
        window = 3
        directed_peak = 0
        aggressive_peak = 0
        for idx in range(bucket_count):
            end = min(bucket_count, idx + window)
            directed_peak = max(directed_peak, sum(directed_buckets[idx:end]))
            aggressive_peak = max(aggressive_peak, sum(aggressive_buckets[idx:end]))
        return directed_peak, aggressive_peak

    def _compute_local_worst_segment(self, event_records: list[dict[str, Any]]) -> dict[str, Any]:
        if not event_records:
            return {
                "segment_seconds": 60,
                "start_ts": "",
                "end_ts": "",
                "severity": 0.0,
                "directed_conflict_count": 0,
                "hostile_mentions": 0,
                "reciprocal_pairs": 0,
                "aggressive_mentions": 0,
            }
        sorted_events = sorted(event_records, key=lambda item: item["ts"])
        segment_sizes = [60, 90, 120]
        worst: dict[str, Any] = {}
        for segment_seconds in segment_sizes:
            for idx, start_event in enumerate(sorted_events):
                start = start_event["ts"]
                end = start + timedelta(seconds=segment_seconds)
                chunk = [item for item in sorted_events[idx:] if item["ts"] <= end]
                directed = sum(1 for item in chunk if item["is_directed_conflict"])
                hostile_mentions = sum(int(item["hostile_mention"]) for item in chunk)
                aggressive_mentions = sum(
                    1 for item in chunk
                    if item["is_directed_conflict"]
                    and item["aggression_score"] >= 0.58
                    and (item["target_id"] or item["mentions"] or item["reply_to_id"])
                )
                pair_counts: dict[tuple[str, str], int] = {}
                for item in chunk:
                    src = str(item["author_id"] or "")
                    dst = str(item["target_id"] or "")
                    if item["is_directed_conflict"] and src and dst:
                        pair_counts[(src, dst)] = pair_counts.get((src, dst), 0) + 1
                reciprocal = self._count_reciprocal_pairs(pair_counts)
                severity = min(
                    1.0,
                    (0.45 * min(directed / 3.0, 1.0))
                    + (0.25 * min(aggressive_mentions / 2.0, 1.0))
                    + (0.2 * min(hostile_mentions / 2.0, 1.0))
                    + (0.1 * min(reciprocal, 1.0)),
                )
                candidate = {
                    "segment_seconds": segment_seconds,
                    "start_ts": start.isoformat(),
                    "end_ts": min(end, sorted_events[-1]["ts"]).isoformat(),
                    "severity": round(severity, 3),
                    "directed_conflict_count": directed,
                    "hostile_mentions": hostile_mentions,
                    "reciprocal_pairs": reciprocal,
                    "aggressive_mentions": aggressive_mentions,
                }
                if not worst or candidate["severity"] > float(worst.get("severity", 0.0)):
                    worst = candidate
        return worst

    def _detect_conflict_bursts(self, event_records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        bursts: list[dict[str, Any]] = []
        sorted_events = sorted(event_records, key=lambda item: item["ts"])
        current: dict[str, Any] | None = None
        for event in sorted_events:
            is_hostile = bool(
                event["is_directed_conflict"]
                or (
                    (int(event["insult_hits"]) > 0 or int(event["profanity_hits"]) > 0)
                    and int(event["second_person"]) > 0
                    and (event["target_id"] or event["mentions"] or event["reply_to_id"])
                )
            )
            if not is_hostile:
                continue
            if current is None or (event["ts"] - current["last_seen_dt"]).total_seconds() > 120:
                if current:
                    bursts.append(current)
                current = {
                    "start_dt": event["ts"],
                    "last_seen_dt": event["ts"],
                    "participants": set([str(event["author_id"] or "")]),
                    "pairs": {},
                    "message_count": 0,
                    "hostile_mentions": 0,
                    "directed_messages": 0,
                    "aggressive_messages": 0,
                }
            current["last_seen_dt"] = event["ts"]
            current["message_count"] += 1
            current["hostile_mentions"] += int(event["hostile_mention"])
            current["directed_messages"] += 1 if event["is_directed_conflict"] else 0
            current["aggressive_messages"] += 1 if (event["aggression_score"] >= 0.58 and event["directedness_score"] >= 0.5) else 0
            src = str(event["author_id"] or "")
            dst = str(event["target_id"] or "")
            if src:
                current["participants"].add(src)
            if dst:
                current["participants"].add(dst)
                key = (src, dst)
                current["pairs"][key] = current["pairs"].get(key, 0) + 1
        if current:
            bursts.append(current)

        out: list[dict[str, Any]] = []
        for burst in bursts:
            reciprocal = self._count_reciprocal_pairs(burst["pairs"]) > 0
            severity = min(
                1.0,
                (0.4 * min(burst["directed_messages"] / 3.0, 1.0))
                + (0.25 * min(burst["aggressive_messages"] / 2.0, 1.0))
                + (0.2 * min(burst["hostile_mentions"] / 2.0, 1.0))
                + (0.15 if reciprocal else 0.0),
            )
            out.append(
                {
                    "start_ts": burst["start_dt"].isoformat(),
                    "end_ts": burst["last_seen_dt"].isoformat(),
                    "participants": sorted(item for item in burst["participants"] if item),
                    "severity": round(severity, 3),
                    "message_count": int(burst["message_count"]),
                    "reciprocity": reciprocal,
                }
            )
        return out

    def _apply_temporal_context(
        self,
        metrics: dict[str, Any],
        *,
        previous_metrics: dict[str, Any],
        previous_score: int | None,
    ) -> None:
        current_conflict = float(metrics.get("direct_conflict_index") or 0.0)
        previous_conflict = float(previous_metrics.get("direct_conflict_index") or 0.0)
        metrics["persistence_of_conflict_vs_previous_window"] = round(current_conflict - previous_conflict, 3)
        current_burst = max(
            float(metrics.get("active_conflict_burst_severity") or 0.0),
            float(metrics.get("local_worst_segment_score") or 0.0),
        )
        previous_latch = float(previous_metrics.get("conflict_latch_level") or 0.0)
        decayed_previous = previous_latch * 0.72
        latch_level = min(1.0, max(current_burst, decayed_previous + (current_burst * 0.55)))
        metrics["conflict_latch_level"] = round(latch_level, 3)
        metrics["conflict_latch_active"] = bool(latch_level >= 0.3)
        metrics["previous_score"] = int(previous_score) if previous_score is not None else None

    @staticmethod
    def _main_reason_key(reasons: list[dict[str, Any]]) -> str | None:
        if not reasons:
            return None
        return str(reasons[0].get("key") or "")

    @staticmethod
    def _extract_dominant_driver(reasons: list[dict[str, Any]]) -> str:
        if not reasons:
            return ""
        return str(reasons[0].get("key") or "")

    @staticmethod
    def _choose_recovery_type(
        *,
        direction: str,
        current_metrics: dict[str, Any],
        previous_metrics: dict[str, Any],
    ) -> str:
        if direction != "improving":
            return ""
        msg_current = int(current_metrics.get("message_count") or 0)
        msg_prev = int(previous_metrics.get("message_count") or 0)
        if msg_current <= max(2, int(msg_prev * 0.6)):
            return "passive_recovery"
        return "active_recovery"

    @staticmethod
    def _choose_dominant_driver(
        *,
        current_metrics: dict[str, Any],
        previous_metrics: dict[str, Any],
        direction: str,
        current_color: str,
    ) -> str:
        direct = float(current_metrics.get("direct_conflict_index") or 0.0)
        venting = float(current_metrics.get("venting_index") or 0.0)
        calming = float(current_metrics.get("calming_index") or 0.0)
        hostility = float(current_metrics.get("hostility_index") or 0.0)
        intensity = float(current_metrics.get("intensity_index") or 0.0)
        playful = float(current_metrics.get("playful_index") or 0.0)
        affectionate = float(current_metrics.get("affectionate_index") or 0.0)
        persistence = float(current_metrics.get("persistence_of_conflict_vs_previous_window") or 0.0)
        local_burst = float(current_metrics.get("local_worst_segment_score") or 0.0)
        latch = float(current_metrics.get("conflict_latch_level") or 0.0)
        msg_current = int(current_metrics.get("message_count") or 0)
        msg_prev = int(previous_metrics.get("message_count") or 0)

        if current_color == "nero" and (direct >= 0.42 or persistence > 0.1 or local_burst > 0.6):
            return "escalation"
        if local_burst >= 0.55:
            return "burst_conflict"
        if latch >= 0.3 and direction == "improving":
            return "recovery_latched"
        if direct >= 0.3:
            return "directed_conflict"
        if direction == "improving" and calming >= 0.12 and direct < 0.24:
            return "deescalation"
        if direction == "improving":
            if msg_current <= max(2, int(msg_prev * 0.6)):
                return "passive_recovery"
            return "active_recovery"
        if direction == "worsening" and (hostility >= 0.22 or persistence > 0.04):
            return "rising_tension"
        if venting >= 0.18 and direct < 0.26:
            return "venting"
        if (playful + affectionate) >= 0.18 and intensity >= 0.35 and direct < 0.2 and hostility < 0.2:
            return "playful_activity"
        return "stable_balance"

    def _build_advice(self, metrics: dict[str, Any], score: int) -> list[str]:
        advice: list[str] = []
        if score < 40 and metrics["msg_per_min"] > 5:
            advice.append("Rallentare il ritmo e evitare botta e risposta.")
        if metrics["mention_per_min"] > 1:
            advice.append("Evitare callout e menzioni a caldo.")
        if metrics.get("direct_conflict_index", 0) > 0.15:
            advice.append("Abbassare i toni e chiarire in privato se necessario.")
        elif metrics.get("venting_index", 0) > 0.2:
            advice.append("Valorizzare ascolto e de-escalation senza personalizzare i toni.")
        return advice[:3]

    @staticmethod
    def _parse_ts(raw: Optional[str]) -> datetime:
        if not raw:
            return datetime.now(timezone.utc)
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed

    def _detect_reply_war(self, authors: list[str], timestamps: list[datetime]) -> bool:
        if len(authors) < 10:
            return False
        counts: dict[str, int] = {}
        for author in authors:
            counts[author] = counts.get(author, 0) + 1
        top_authors = sorted(counts.items(), key=lambda item: item[1], reverse=True)[:3]
        if len(top_authors) < 2:
            return False
        total = len(authors)
        top_ratio = sum(count for _, count in top_authors[:2]) / total
        if top_ratio < 0.7:
            return False
        close_bursts = 0
        for idx in range(1, len(authors)):
            if authors[idx] in {top_authors[0][0], top_authors[1][0]}:
                delta = (timestamps[idx] - timestamps[idx - 1]).total_seconds()
                if delta <= 90:
                    close_bursts += 1
        return close_bursts >= 5
