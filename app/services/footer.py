from __future__ import annotations

import json
import logging
import re
from urllib.parse import urlparse
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Awaitable, Callable, Iterable

import discord

from app.services.database_runtime import is_database_contention, is_postgres
from app.services.postgres_repository import PostgresRepository
from app.services.embed_status_placeholders import render_supported_placeholders

logger = logging.getLogger(__name__)

FOOTER_VERSION_KEY = "footer.version"
FOOTER_GLOBAL_PHRASE_KEY = "footer.global_phrase"
FOOTER_GLOBAL_THUMBNAIL_KEY = "footer.global_thumbnail"
FOOTER_SERVICE_PHRASE_PREFIX = "footer.service_phrase."
FOOTER_SERVICE_THUMBNAIL_PREFIX = "footer.service_thumbnail."
FOOTER_KNOWN_SERVICES_KEY = "footer.known_services"
FOOTER_KNOWN_SERVICE_SOURCES_KEY = "footer.known_service_sources"
FOOTER_LAST_META_PREFIX = "footer.last_meta."
FOOTER_VARIANTS_PREFIX = "footer.variants."
FOOTER_SEPARATOR = " · "
FOOTER_MAX_LEN = 2048
CUSTOM_EMOJI_RE = re.compile(r"<(?P<animated>a?):(?P<name>[A-Za-z0-9_]+):(?P<emoji_id>\d+)>")

SUPPORTED_FOOTER_SERVICES: tuple[str, ...] = (
    "riassunto",
    "resoconto",
    "audio_notes",
    "aura",
    "attivita",
    "barcello",
    "qna",
    "frasi",
    "campagne_notizie",
    "campagne_meteo",
    "campagne_oroscopo",
    "campagne_prompt",
    "campagne_timer",
    "status",
    "privacy",
    "voice_ingest",
    "triggers",
    "message_scheduler",
    "daily_resoconto",
    "daily_activity_report",
    "activity_dm",
    "user_activity",
    "channel_summary",
    "inactivity_moderation",
    "member_flow_notifications",
)

_STARTUP_SERVICE_SCAN_DIRS: tuple[Path, ...] = (
    Path("app/plugins"),
    Path("app/plugins/commands_modular"),
    Path("app/services"),
    Path("app/renderers"),
)

_SERVICE_NAME_OVERRIDES: dict[str, str | None] = {
    "audio_notes_transcribe": "audio_notes",
    "voice_ingest": "voice_ingest",
    "daily_resoconto_renderer": "daily_resoconto",
    "daily_activity_report_renderer": "daily_activity_report",
    "activity_daily_report_renderer": "daily_activity_report",
    "activity_dm_renderer": "activity_dm",
    "user_activity_renderer": "user_activity",
    "channel_summary": "channel_summary",
    "triggers": "triggers",
    "riassunto": "riassunto",
    "resoconto": "resoconto",
    "aura": "aura",
    "aura_render": "aura",
    "attivita": "attivita",
    "barcello": "barcello",
    "message_scheduler": "message_scheduler",
    "inactive_members_moderation": "inactivity_moderation",
    "member_flow_notifications": "member_flow_notifications",
    "admin": None,
    "commands": None,
    "ctx": None,
    "settings": None,
    "permissions": None,
    "__init__": None,
}


@dataclass(slots=True)
class FooterMeta:
    service_name: str
    contributors: list[str]
    used_local_processing: bool = False
    footer_icon_url: str | None = None
    minimal: bool = False


@dataclass(slots=True)
class ServiceFooterProfile:
    service_name: str
    contributors: list[str]
    used_local_processing: bool
    last_rendered_footer: str | None = None
    updated_at: str | None = None
    origins: set[str] | None = None


@dataclass(slots=True)
class ServiceFooterVariant:
    service_name: str
    variant_key: str
    contributors: list[str]
    used_local_processing: bool
    last_rendered_footer: str | None = None
    updated_at: str | None = None
    origins: set[str] | None = None


@dataclass(slots=True)
class FooterStatusServiceEntry:
    service_name: str
    category: int
    known_sources: list[str]
    phrase: str | None
    phrase_origin: str
    persisted_variants: list[ServiceFooterVariant]
    service_phrase_override: bool = False
    service_thumbnail_override: bool = False
    persisted_profile: ServiceFooterProfile | None = None
    inferred_profile: ServiceFooterProfile | None = None
    rendered_footer: str | None = None


@dataclass(slots=True)
class FooterStatusSnapshot:
    enabled: bool
    global_phrase: str | None
    global_thumbnail: str | None
    services: list[FooterStatusServiceEntry]


_EMBED_META: dict[int, tuple[discord.Embed, FooterMeta]] = {}
_MINIMAL_FOOTERS: dict[int, tuple[discord.Embed, str, str | None]] = {}


def _clean(value: str | None) -> str:
    return (value or "").strip()


def _clean_footer_text(value: str | None) -> str:
    return _clean(value)


def _truncate(text: str, max_len: int = FOOTER_MAX_LEN) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


class InvalidFooterThumbnailError(ValueError):
    pass


def _dedupe_footer_contributors(contributors: Iterable[str] | None) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for entry in contributors or []:
        item = _clean(entry)
        if not item or item in seen:
            continue
        seen.add(item)
        deduped.append(item)
    return deduped


def render_footer_text(
    *,
    version: str | None = None,
    phrase: str | None = None,
    contributors: Iterable[str] | None = None,
) -> tuple[str, str | None]:
    clean_version = _clean(version)
    brand = "Barcellometro"
    if clean_version:
        brand = f"{brand} {clean_version}"
    clean_phrase = _clean_footer_text(phrase) if phrase else ""
    contributors_deduped = _dedupe_footer_contributors(contributors)
    processing: str | None = None
    if len(contributors_deduped) == 1:
        processing = f"Dati elaborati con {contributors_deduped[0]}"
    elif len(contributors_deduped) == 2:
        processing = f"Dati elaborati con {contributors_deduped[0]} e {contributors_deduped[1]}"
    elif len(contributors_deduped) > 2:
        processing = f"Dati elaborati con {', '.join(contributors_deduped[:-1])} e {contributors_deduped[-1]}"

    parts = [brand]
    if clean_phrase:
        parts.append(clean_phrase)
    if processing:
        parts.append(processing)
    footer_text = _truncate(FOOTER_SEPARATOR.join(parts))
    return footer_text, clean_phrase or None


def _human_footer_service_label(service_name: str) -> str:
    labels = {
        "audio_notes": "AUDIO",
        "aura": "AURA",
        "riassunto": "RIASSUNTO",
        "resoconto": "RESOCONTO",
        "attivita": "ATTIVITÀ",
        "barcello": "BARCELLO",
        "campagne_notizie": "CAMPAGNE",
        "campagne_meteo": "CAMPAGNE",
        "campagne_oroscopo": "CAMPAGNE",
        "campagne_prompt": "CAMPAGNE",
        "campagne_timer": "CAMPAGNE",
        "qna": "QNA",
        "status": "STATUS",
    }
    return labels.get(service_name, service_name.replace("_", " ").upper())


def _render_footer_phrase_template(phrase: str | None, *, service_name: str, version: str | None) -> str | None:
    cleaned = _clean(phrase)
    if not cleaned:
        return None
    values = {
        "service_name": _clean(service_name) or "unknown",
        "service_label": _human_footer_service_label(service_name),
        "bot_version": _clean(version) or "—",
    }
    return render_supported_placeholders(cleaned, values, system="footer")


def _custom_emoji_icon_url(match: re.Match[str]) -> str:
    extension = "gif" if match.group("animated") else "png"
    emoji_id = match.group("emoji_id")
    return f"https://cdn.discordapp.com/emojis/{emoji_id}.{extension}"


def normalize_footer_thumbnail(value: str | None) -> str:
    cleaned = _clean(value)
    if not cleaned:
        raise InvalidFooterThumbnailError("Thumbnail must be a Discord custom emoji or an http/https image URL")

    emoji_match = CUSTOM_EMOJI_RE.fullmatch(cleaned)
    if emoji_match is not None:
        return _custom_emoji_icon_url(emoji_match)

    parsed = urlparse(cleaned)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return cleaned

    raise InvalidFooterThumbnailError("Thumbnail must be a Discord custom emoji or an http/https image URL")


def _normalize_optional_thumbnail(value: str | None) -> str | None:
    cleaned = _clean(value)
    if not cleaned:
        return None
    return normalize_footer_thumbnail(cleaned)


def _is_persistable_service_name(name: str | None) -> bool:
    service = _clean(name)
    return bool(service and service not in {"unknown", "default", "fallback"})


def footer_service_category(service_name: str) -> int:
    service = _clean(service_name)
    if service in {"campagne_notizie", "campagne_meteo", "campagne_oroscopo"}:
        return 1
    if service == "campagne_prompt":
        return 2
    if service == "campagne_timer":
        return 3
    return 0


def _normalize_service_name_from_stem(stem: str) -> str | None:
    override = _SERVICE_NAME_OVERRIDES.get(stem)
    if override is not None:
        return override
    if stem in _SERVICE_NAME_OVERRIDES and override is None:
        return None

    name = stem
    for suffix in ("_renderer", "_service", "_transcribe", "_render"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    name = name.strip("_")
    return name or None


def attach_footer_meta(
    embed: discord.Embed,
    *,
    service_name: str,
    contributors: Iterable[str] | None = None,
    used_local_processing: bool = False,
    footer_icon_url: str | None = None,
    minimal: bool = False,
) -> discord.Embed:
    if embed is None:
        raise ValueError("attach_footer_meta requires a discord.Embed instance, got None")

    deduped = _dedupe_footer_contributors(contributors)
    _EMBED_META[id(embed)] = (
        embed,
        FooterMeta(
            service_name=_clean(service_name) or "unknown",
            contributors=deduped,
            used_local_processing=used_local_processing,
            footer_icon_url=_clean(footer_icon_url) or None,
            minimal=minimal,
        ),
    )
    return embed


def attach_footer_meta_to_all(
    embeds: Iterable[discord.Embed] | None,
    *,
    service_name: str,
    contributors: Iterable[str] | None = None,
    used_local_processing: bool = False,
    footer_icon_url: str | None = None,
    minimal: bool = False,
) -> list[discord.Embed]:
    embed_list = list(embeds or [])
    for embed in embed_list:
        attach_footer_meta(
            embed,
            service_name=service_name,
            contributors=contributors,
            used_local_processing=used_local_processing,
            footer_icon_url=footer_icon_url,
            minimal=minimal,
        )
    return embed_list


def get_footer_meta(embed: discord.Embed) -> FooterMeta | None:
    if embed is None:
        return None
    stored = _EMBED_META.get(id(embed))
    if stored is None:
        return None
    stored_embed, meta = stored
    if stored_embed is not embed:
        _EMBED_META.pop(id(embed), None)
        return None
    return meta


def pop_footer_meta(embed: discord.Embed) -> FooterMeta | None:
    if embed is None:
        return None
    stored = _EMBED_META.pop(id(embed), None)
    if stored is None:
        return None
    stored_embed, meta = stored
    if stored_embed is not embed:
        return None
    return meta




def attach_minimal_footer(embed: discord.Embed, *, text: str, icon_url: str | None = None) -> discord.Embed:
    if embed is None:
        raise ValueError("attach_minimal_footer requires a discord.Embed instance, got None")
    footer_text = _truncate(_clean(text) or "Barcellometro")
    clean_icon_url = _clean(icon_url) or None
    footer_text = footer_text or "Barcellometro"
    attach_footer_meta(
        embed,
        service_name="unknown",
        contributors=[],
        used_local_processing=True,
        footer_icon_url=clean_icon_url,
        minimal=True,
    )
    _MINIMAL_FOOTERS[id(embed)] = (embed, footer_text, clean_icon_url)
    return embed


def pop_minimal_footer(embed: discord.Embed) -> tuple[str, str | None] | None:
    if embed is None:
        return None
    stored = _MINIMAL_FOOTERS.pop(id(embed), None)
    if stored is None:
        return None
    stored_embed, text, icon_url = stored
    if stored_embed is not embed:
        return None
    return text, icon_url

def copy_footer_meta(source: discord.Embed, target: discord.Embed) -> discord.Embed:
    meta = get_footer_meta(source)
    if meta is None:
        return target
    return attach_footer_meta(
        target,
        service_name=meta.service_name,
        contributors=meta.contributors,
        used_local_processing=meta.used_local_processing,
        footer_icon_url=meta.footer_icon_url,
        minimal=meta.minimal,
    )


class FooterService:
    def __init__(self, database: PostgresRepository) -> None:
        self._database = database
        self._known_services: set[str] = set()
        self._known_service_sources: dict[str, set[str]] = {}
        self._service_profiles: dict[str, ServiceFooterProfile] = {}
        self._service_variants: dict[str, dict[str, ServiceFooterVariant]] = {}
        self._known_services_loaded = False

    async def set_enabled(self, enabled: bool) -> None:
        await self._database.set_setting("footer.enabled", "true" if enabled else "false")

    async def is_enabled(self) -> bool:
        stored = await self._database.get_setting("footer.enabled")
        if stored is None:
            await self._database.set_setting("footer.enabled", "true")
            return True
        return stored.lower() in {"1", "true", "yes", "y"}

    async def set_version(self, version: str | None) -> None:
        await self._set_or_clear(FOOTER_VERSION_KEY, version)

    async def set_global_phrase(self, phrase: str | None) -> None:
        await self._set_or_clear(FOOTER_GLOBAL_PHRASE_KEY, phrase)

    async def set_global_thumbnail(self, thumbnail: str | None) -> None:
        await self._set_or_clear(FOOTER_GLOBAL_THUMBNAIL_KEY, _normalize_optional_thumbnail(thumbnail))

    async def set_service_phrase(self, service_name: str, phrase: str | None) -> None:
        service = _clean(service_name)
        if not service:
            return
        await self._set_or_clear(f"{FOOTER_SERVICE_PHRASE_PREFIX}{service}", phrase)
        await self.register_known_service(service, source="db")

    async def set_service_thumbnail(self, service_name: str, thumbnail: str | None) -> None:
        service = _clean(service_name)
        if not service:
            return
        await self._set_or_clear(f"{FOOTER_SERVICE_THUMBNAIL_PREFIX}{service}", _normalize_optional_thumbnail(thumbnail))
        await self.register_known_service(service, source="db")

    async def get_version(self) -> str | None:
        return _clean(await self._database.get_setting(FOOTER_VERSION_KEY)) or None

    async def get_global_phrase(self) -> str | None:
        return _clean(await self._database.get_setting(FOOTER_GLOBAL_PHRASE_KEY)) or None

    async def get_global_thumbnail(self) -> str | None:
        return _clean(await self._database.get_setting(FOOTER_GLOBAL_THUMBNAIL_KEY)) or None

    async def get_service_phrases(self) -> dict[str, str]:
        if is_postgres(self._database):
            rows = await self._database.list_settings_by_prefix(FOOTER_SERVICE_PHRASE_PREFIX)
        else:
            rows = await self._database.fetchall(
                "SELECT key, value FROM settings WHERE key LIKE ? ORDER BY key",
                (f"{FOOTER_SERVICE_PHRASE_PREFIX}%",),
            )
        out: dict[str, str] = {}
        for row in rows:
            key = row["key"]
            value = _clean(row["value"])
            if not value:
                continue
            out[key.replace(FOOTER_SERVICE_PHRASE_PREFIX, "", 1)] = value
        return out

    async def get_service_thumbnails(self) -> dict[str, str]:
        if is_postgres(self._database):
            rows = await self._database.list_settings_by_prefix(FOOTER_SERVICE_THUMBNAIL_PREFIX)
        else:
            rows = await self._database.fetchall(
                "SELECT key, value FROM settings WHERE key LIKE ? ORDER BY key",
                (f"{FOOTER_SERVICE_THUMBNAIL_PREFIX}%",),
            )
        out: dict[str, str] = {}
        for row in rows:
            key = row["key"]
            value = _clean(row["value"])
            if not value:
                continue
            out[key.replace(FOOTER_SERVICE_THUMBNAIL_PREFIX, "", 1)] = value
        return out

    async def sync_known_services_on_startup(self) -> list[str]:
        startup_services = self._scan_services_from_codebase()
        db_services = await self._load_services_from_template_keys()
        persisted_services, persisted_sources = await self._load_known_services_from_settings()

        merged: set[str] = {
            service
            for service in (set(startup_services) | set(db_services) | set(persisted_services) | set(SUPPORTED_FOOTER_SERVICES))
            if _is_persistable_service_name(service)
        }
        sources: dict[str, set[str]] = {}
        for service in merged:
            origins: set[str] = set()
            if service in startup_services:
                origins.add("startup")
            if service in db_services:
                origins.add("db")
            if service in persisted_services:
                origins.update(persisted_sources.get(service, {"db"}))
            sources[service] = origins or {"startup"}

        self._known_services = merged
        self._known_service_sources = sources
        self._known_services_loaded = True
        await self._persist_known_services()
        logger.info("footer known services sync completed: count=%s", len(self._known_services))
        return self.get_known_services_cached()

    async def register_known_service(self, service_name: str, *, source: str) -> None:
        service = _clean(service_name)
        if not _is_persistable_service_name(service):
            return
        if not self._known_services_loaded:
            persisted, persisted_sources = await self._load_known_services_from_settings()
            self._known_services = set(persisted)
            self._known_service_sources = {k: set(v) for k, v in persisted_sources.items()}
            self._known_services_loaded = True

        before = service in self._known_services and source in self._known_service_sources.get(service, set())
        self._known_services.add(service)
        self._known_service_sources.setdefault(service, set()).add(source)
        if before:
            return
        await self._persist_known_services()

    async def get_known_services(self) -> list[str]:
        if not self._known_services_loaded:
            persisted, persisted_sources = await self._load_known_services_from_settings()
            self._known_services = set(persisted)
            self._known_service_sources = {k: set(v) for k, v in persisted_sources.items()}
            self._known_services_loaded = True
        return self.get_known_services_cached()

    def get_known_services_cached(self) -> list[str]:
        return sorted(service for service in self._known_services if _is_persistable_service_name(service))

    async def get_known_service_sources(self) -> dict[str, list[str]]:
        await self.get_known_services()
        return {
            service: sorted(origins)
            for service, origins in sorted(self._known_service_sources.items())
            if _is_persistable_service_name(service)
        }

    def _build_variant_key(self, *, service_name: str, contributors: Iterable[str], used_local_processing: bool) -> str:
        deduped_sorted = sorted(set(self._dedupe_contributors(contributors)))
        mode = "local" if used_local_processing else "remote"
        contributors_token = "+".join(deduped_sorted) if deduped_sorted else "none"
        return f"{service_name}|{mode}|{contributors_token}"

    async def record_service_footer_variant(
        self,
        *,
        service_name: str,
        contributors: Iterable[str],
        used_local_processing: bool,
        last_rendered_footer: str | None = None,
        origin: str = "runtime",
    ) -> ServiceFooterVariant | None:
        service = _clean(service_name)
        if not _is_persistable_service_name(service):
            return None
        deduped = self._dedupe_contributors(contributors)
        variant_key = self._build_variant_key(
            service_name=service,
            contributors=deduped,
            used_local_processing=used_local_processing,
        )
        existing = (await self.get_service_footer_variants(service)).get(variant_key)
        origins = set(existing.origins) if existing and existing.origins else set()
        if origin:
            origins.add(_clean(origin) or origin)
        variant = ServiceFooterVariant(
            service_name=service,
            variant_key=variant_key,
            contributors=deduped,
            used_local_processing=used_local_processing,
            last_rendered_footer=_clean(last_rendered_footer) or None,
            updated_at=datetime.now(timezone.utc).isoformat(),
            origins=origins or {"runtime"},
        )
        service_variants = await self.get_service_footer_variants(service)
        service_variants[variant_key] = variant
        await self._database.set_setting(
            f"{FOOTER_VARIANTS_PREFIX}{service}",
            json.dumps([self._variant_to_dict(item) for item in service_variants.values()], ensure_ascii=False),
        )
        await self.register_known_service(service, source=origin)
        return variant

    async def record_service_footer_profile(
        self,
        *,
        service_name: str,
        contributors: Iterable[str],
        used_local_processing: bool,
        last_rendered_footer: str | None = None,
        origin: str = "runtime",
    ) -> ServiceFooterProfile:
        service = _clean(service_name) or "unknown"
        if not _is_persistable_service_name(service):
            return ServiceFooterProfile(
                service_name=service,
                contributors=self._dedupe_contributors(contributors),
                used_local_processing=used_local_processing,
                last_rendered_footer=_clean(last_rendered_footer) or None,
                updated_at=datetime.now(timezone.utc).isoformat(),
                origins={origin} if origin else {"runtime"},
            )
        deduped = self._dedupe_contributors(contributors)
        existing = await self.get_service_footer_profile(service)
        origins = set(existing.origins) if existing and existing.origins else set()
        if origin:
            origins.add(_clean(origin) or origin)
        profile = ServiceFooterProfile(
            service_name=service,
            contributors=deduped,
            used_local_processing=used_local_processing,
            last_rendered_footer=_clean(last_rendered_footer) or None,
            updated_at=datetime.now(timezone.utc).isoformat(),
            origins=origins or {"runtime"},
        )
        self._service_profiles[service] = profile
        await self._database.set_setting(
            f"{FOOTER_LAST_META_PREFIX}{service}",
            json.dumps(self._profile_to_dict(profile), ensure_ascii=False),
        )
        await self.register_known_service(service, source=origin)
        await self.record_service_footer_variant(
            service_name=service,
            contributors=deduped,
            used_local_processing=used_local_processing,
            last_rendered_footer=last_rendered_footer,
            origin=origin,
        )
        return profile

    async def get_service_footer_variants(self, service_name: str) -> dict[str, ServiceFooterVariant]:
        service = _clean(service_name)
        if not _is_persistable_service_name(service):
            return {}
        if service in self._service_variants:
            return self._service_variants[service]
        parsed_variants = await self.get_persisted_service_footer_variants(service)
        if not parsed_variants:
            profile = await self.get_service_footer_profile(service)
            if profile is not None:
                key = self._build_variant_key(
                    service_name=service,
                    contributors=profile.contributors,
                    used_local_processing=profile.used_local_processing,
                )
                parsed_variants[key] = ServiceFooterVariant(
                    service_name=service,
                    variant_key=key,
                    contributors=profile.contributors,
                    used_local_processing=profile.used_local_processing,
                    last_rendered_footer=profile.last_rendered_footer,
                    updated_at=profile.updated_at,
                    origins=profile.origins,
                )
        self._service_variants[service] = parsed_variants
        return parsed_variants

    async def get_persisted_service_footer_variants(self, service_name: str) -> dict[str, ServiceFooterVariant]:
        service = _clean(service_name)
        if not _is_persistable_service_name(service):
            return {}
        raw = await self._database.get_setting(f"{FOOTER_VARIANTS_PREFIX}{service}")
        parsed_variants: dict[str, ServiceFooterVariant] = {}
        if not raw:
            return parsed_variants
        try:
            payload = json.loads(raw)
            if isinstance(payload, list):
                for item in payload:
                    variant = self._parse_variant(service, item)
                    if variant is not None:
                        parsed_variants[variant.variant_key] = variant
        except json.JSONDecodeError:
            logger.warning("invalid JSON in %s%s", FOOTER_VARIANTS_PREFIX, service)
        return parsed_variants

    async def get_all_service_footer_variants(self) -> dict[str, dict[str, ServiceFooterVariant]]:
        await self.get_known_services()
        return {service: await self.get_service_footer_variants(service) for service in self._known_services}

    async def get_all_persisted_service_footer_variants(self) -> dict[str, dict[str, ServiceFooterVariant]]:
        await self.get_known_services()
        return {service: await self.get_persisted_service_footer_variants(service) for service in self._known_services}

    async def get_service_footer_profile(self, service_name: str) -> ServiceFooterProfile | None:
        service = _clean(service_name)
        if not service:
            return None
        if service in self._service_profiles:
            return self._service_profiles[service]
        raw = await self._database.get_setting(f"{FOOTER_LAST_META_PREFIX}{service}")
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("invalid JSON in %s%s", FOOTER_LAST_META_PREFIX, service)
            return None
        profile = self._parse_profile(service, parsed)
        if profile is None:
            return None
        self._service_profiles[service] = profile
        return profile

    async def get_service_footer_profiles(self) -> dict[str, ServiceFooterProfile]:
        await self.get_known_services()
        profiles: dict[str, ServiceFooterProfile] = {}
        for service in self._known_services:
            profile = await self.get_service_footer_profile(service)
            if profile is not None:
                profiles[service] = profile
        return profiles

    def build_fallback_footer_profile(self, service_name: str) -> ServiceFooterProfile:
        service = _clean(service_name) or "unknown"
        return ServiceFooterProfile(
            service_name=service,
            contributors=[],
            used_local_processing=True,
            last_rendered_footer=None,
            updated_at=None,
            origins={"fallback"},
        )

    async def build_status_snapshot(
        self,
        *,
        inferred_profile_resolver: Callable[[str], Awaitable[ServiceFooterProfile | None]] | None = None,
    ) -> FooterStatusSnapshot:
        enabled = await self.is_enabled()
        global_phrase = await self.get_global_phrase()
        global_thumbnail = await self.get_global_thumbnail()
        service_phrases = await self.get_service_phrases()
        service_thumbnails = await self.get_service_thumbnails()
        known_services = await self.get_known_services()
        service_sources = await self.get_known_service_sources()
        all_persisted_variants = await self.get_all_persisted_service_footer_variants()
        profile_map = await self.get_service_footer_profiles()

        entries: list[FooterStatusServiceEntry] = []
        services = sorted(set(known_services), key=lambda name: (footer_service_category(name), name))
        for service_name in services:
            if not _is_persistable_service_name(service_name):
                continue
            persisted_variants_map = all_persisted_variants.get(service_name, {})
            persisted_variants = sorted(persisted_variants_map.values(), key=lambda item: item.variant_key)
            persisted_profile = profile_map.get(service_name)
            inferred_profile: ServiceFooterProfile | None = None
            rendered_footer: str | None = None

            if not persisted_variants:
                inferred_profile = None
                if persisted_profile is None and inferred_profile_resolver is not None:
                    inferred_profile = await inferred_profile_resolver(service_name)
                resolved_profile = persisted_profile or inferred_profile or self.build_fallback_footer_profile(service_name)
                rendered_footer, _ = await self.render_footer(
                    service_name=service_name,
                    contributors=resolved_profile.contributors,
                    used_local_processing=resolved_profile.used_local_processing,
                )

            if service_name in service_phrases:
                phrase = service_phrases[service_name]
                phrase_origin = "service"
            elif global_phrase:
                phrase = global_phrase
                phrase_origin = "global"
            else:
                phrase = None
                phrase_origin = "default"

            entries.append(
                FooterStatusServiceEntry(
                    service_name=service_name,
                    category=footer_service_category(service_name),
                    known_sources=service_sources.get(service_name, []),
                    phrase=phrase,
                    phrase_origin=phrase_origin,
                    persisted_variants=persisted_variants,
                    service_phrase_override=service_name in service_phrases,
                    service_thumbnail_override=service_name in service_thumbnails,
                    persisted_profile=persisted_profile,
                    inferred_profile=inferred_profile,
                    rendered_footer=rendered_footer,
                )
            )

        return FooterStatusSnapshot(
            enabled=enabled,
            global_phrase=global_phrase,
            global_thumbnail=global_thumbnail,
            services=entries,
        )

    async def _resolve_footer_phrase(self, service_name: str) -> str | None:
        global_phrase = await self.get_global_phrase()
        service_phrases = await self.get_service_phrases()
        return service_phrases.get(service_name) or global_phrase or None

    async def _resolve_footer_thumbnail(
        self,
        service_name: str,
        *,
        explicit_icon_url: str | None = None,
    ) -> str | None:
        if _clean(explicit_icon_url):
            return _clean(explicit_icon_url) or None
        service_thumbnails = await self.get_service_thumbnails()
        if service_thumbnails.get(service_name):
            return service_thumbnails[service_name]
        return await self.get_global_thumbnail()

    async def render_footer(
        self,
        *,
        service_name: str,
        contributors: Iterable[str],
        used_local_processing: bool,
        minimal: bool = False,
    ) -> tuple[str, str | None]:
        version = await self.get_version()
        phrase = _render_footer_phrase_template(
            await self._resolve_footer_phrase(service_name),
            service_name=service_name,
            version=version,
        )
        return render_footer_text(
            version=version,
            phrase=phrase,
            contributors=contributors,
        )

    async def apply(self, embed: discord.Embed, *, default_service_name: str = "unknown") -> discord.Embed:
        footer_text_before = getattr(embed.footer, "text", None)
        minimal_footer = pop_minimal_footer(embed)
        meta = pop_footer_meta(embed)
        if meta is None:
            meta = FooterMeta(service_name=_clean(default_service_name) or "unknown", contributors=[], used_local_processing=False)
        minimal_icon_url: str | None = None
        if minimal_footer is not None:
            _, minimal_icon_url = minimal_footer
        if meta.footer_icon_url is None and minimal_icon_url is not None:
            meta.footer_icon_url = minimal_icon_url
        persistable = _is_persistable_service_name(meta.service_name)
        if persistable:
            await self.register_known_service(meta.service_name, source="runtime")
        text, _ = await self.render_footer(
            service_name=meta.service_name,
            contributors=meta.contributors,
            used_local_processing=meta.used_local_processing,
            minimal=meta.minimal,
        )
        parsed_icon_url = await self._resolve_footer_thumbnail(
            meta.service_name,
            explicit_icon_url=meta.footer_icon_url,
        )
        if persistable:
            try:
                await self.record_service_footer_profile(
                    service_name=meta.service_name,
                    contributors=meta.contributors,
                    used_local_processing=meta.used_local_processing,
                    last_rendered_footer=text,
                    origin="runtime",
                )
            except Exception as exc:  # noqa: BLE001
                if is_database_contention(exc):
                    logger.warning("Footer profile persistence skipped due to temporary database contention service=%s", meta.service_name)
                else:
                    logger.warning("Footer profile persistence failed service=%s err=%s", meta.service_name, exc)
        embed.set_footer(text=text, icon_url=parsed_icon_url)
        logger.debug(
            "footer finalize: contributors_preserved=%s service=%s footer_text_before=%r footer_text_after=%r",
            all(contributor in text for contributor in meta.contributors),
            meta.service_name,
            footer_text_before,
            text,
        )
        return embed

    def _dedupe_contributors(self, contributors: Iterable[str]) -> list[str]:
        return _dedupe_footer_contributors(contributors)

    def _parse_profile(self, service_name: str, payload: object) -> ServiceFooterProfile | None:
        if not isinstance(payload, dict):
            return None
        contributors_raw = payload.get("contributors", [])
        contributors = self._dedupe_contributors(contributors_raw if isinstance(contributors_raw, list) else [])
        used_local_processing = bool(payload.get("used_local_processing", False))
        last_rendered_footer = _clean(str(payload.get("last_rendered_footer") or "")) or None
        updated_at = _clean(str(payload.get("updated_at") or "")) or None
        origins_raw = payload.get("origins", [])
        origins = {
            _clean(str(item))
            for item in origins_raw
            if _clean(str(item))
        } if isinstance(origins_raw, list) else set()
        return ServiceFooterProfile(
            service_name=service_name,
            contributors=contributors,
            used_local_processing=used_local_processing,
            last_rendered_footer=last_rendered_footer,
            updated_at=updated_at,
            origins=origins or {"runtime"},
        )

    def _profile_to_dict(self, profile: ServiceFooterProfile) -> dict[str, object]:
        return {
            "service_name": profile.service_name,
            "contributors": list(profile.contributors),
            "used_local_processing": profile.used_local_processing,
            "last_rendered_footer": profile.last_rendered_footer,
            "updated_at": profile.updated_at,
            "origins": sorted(profile.origins or []),
        }

    def _parse_variant(self, service_name: str, payload: object) -> ServiceFooterVariant | None:
        if not isinstance(payload, dict):
            return None
        contributors_raw = payload.get("contributors", [])
        contributors = self._dedupe_contributors(contributors_raw if isinstance(contributors_raw, list) else [])
        used_local_processing = bool(payload.get("used_local_processing", False))
        variant_key = _clean(str(payload.get("variant_key") or "")) or self._build_variant_key(
            service_name=service_name,
            contributors=contributors,
            used_local_processing=used_local_processing,
        )
        origins_raw = payload.get("origins", [])
        origins = {
            _clean(str(item))
            for item in origins_raw
            if _clean(str(item))
        } if isinstance(origins_raw, list) else set()
        return ServiceFooterVariant(
            service_name=service_name,
            variant_key=variant_key,
            contributors=contributors,
            used_local_processing=used_local_processing,
            last_rendered_footer=_clean(str(payload.get("last_rendered_footer") or "")) or None,
            updated_at=_clean(str(payload.get("updated_at") or "")) or None,
            origins=origins or {"runtime"},
        )

    def _variant_to_dict(self, variant: ServiceFooterVariant) -> dict[str, object]:
        return {
            "service_name": variant.service_name,
            "variant_key": variant.variant_key,
            "contributors": list(variant.contributors),
            "used_local_processing": variant.used_local_processing,
            "last_rendered_footer": variant.last_rendered_footer,
            "updated_at": variant.updated_at,
            "origins": sorted(variant.origins or []),
        }

    def _scan_services_from_codebase(self) -> set[str]:
        found: set[str] = set()
        for directory in _STARTUP_SERVICE_SCAN_DIRS:
            if not directory.exists():
                continue
            for path in directory.glob("*.py"):
                stem = path.stem
                service_name = _normalize_service_name_from_stem(stem)
                if not service_name:
                    continue
                try:
                    text = path.read_text(encoding="utf-8")
                except OSError:
                    continue
                if "attach_footer_meta(" not in text and "attach_footer_meta_to_all(" not in text:
                    continue
                if not _is_persistable_service_name(service_name):
                    continue
                found.add(service_name)
        return found

    async def _load_services_from_template_keys(self) -> set[str]:
        phrases = await self.get_service_phrases()
        thumbnails = await self.get_service_thumbnails()
        return set(phrases.keys()) | set(thumbnails.keys())

    async def _load_known_services_from_settings(self) -> tuple[list[str], dict[str, set[str]]]:
        raw = await self._database.get_setting(FOOTER_KNOWN_SERVICES_KEY)
        raw_sources = await self._database.get_setting(FOOTER_KNOWN_SERVICE_SOURCES_KEY)

        services: list[str] = []
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    services = sorted({s for item in parsed if _is_persistable_service_name(s := _clean(str(item)))})
            except json.JSONDecodeError:
                logger.warning("invalid JSON in %s", FOOTER_KNOWN_SERVICES_KEY)

        sources: dict[str, set[str]] = {}
        if raw_sources:
            try:
                parsed_sources = json.loads(raw_sources)
                if isinstance(parsed_sources, dict):
                    for service, origin_list in parsed_sources.items():
                        service_clean = _clean(str(service))
                        if not _is_persistable_service_name(service_clean):
                            continue
                        if isinstance(origin_list, list):
                            cleaned_origins = {_clean(str(origin)) for origin in origin_list if _clean(str(origin))}
                            if cleaned_origins:
                                sources[service_clean] = cleaned_origins
            except json.JSONDecodeError:
                logger.warning("invalid JSON in %s", FOOTER_KNOWN_SERVICE_SOURCES_KEY)

        for service in services:
            sources.setdefault(service, {"db"})
        return services, sources

    async def _persist_known_services(self) -> None:
        services = sorted(service for service in self._known_services if _is_persistable_service_name(service))
        sources = {service: sorted(self._known_service_sources.get(service, {"startup"})) for service in services}
        await self._database.set_setting(FOOTER_KNOWN_SERVICES_KEY, json.dumps(services, ensure_ascii=False))
        await self._database.set_setting(FOOTER_KNOWN_SERVICE_SOURCES_KEY, json.dumps(sources, ensure_ascii=False))

    async def _set_or_clear(self, key: str, value: str | None) -> None:
        cleaned = _clean(value)
        if not cleaned:
            delete_setting = getattr(self._database, "delete_setting", None)
            if callable(delete_setting):
                await delete_setting(key)
            else:
                await self._database.execute("DELETE FROM settings WHERE key = ?", (key,))
            return
        await self._database.set_setting(key, cleaned)
