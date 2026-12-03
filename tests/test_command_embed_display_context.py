from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from app.services.footer import FooterService, attach_footer_meta, get_footer_meta
from app.services.description_template_service import DescriptionTemplateService
from app.shared.discord import command_embeds as command_embeds_module
from app.shared.discord.command_embeds import (
    build_command_embed,
    normalize_display_command_context,
    send_legacy_standard_response,
    send_standard_response,
)
from app.shared.discord.footer_pipeline import finalize_embed


def test_normalize_display_context_triggers_phrases_template_global_show() -> None:
    context = normalize_display_command_context(
        top_level="admin",
        subcommand_path="triggers phrases template_global_show",
        visual_top_level="triggers",
    )

    assert context.service_title == "TRIGGERS"
    assert context.visual_title == "PHRASES TEMPLATE_GLOBAL_SHOW"
    assert context.visual_subtitle == "PHRASES TEMPLATE_GLOBAL_SHOW"


def test_normalize_display_context_qna_limits_with_parameter() -> None:
    context = normalize_display_command_context(
        top_level="admin",
        subcommand_path="qna limits_show",
        visual_top_level="qna",
        subtitle_args=["parameter:base"],
    )

    assert context.service_title == "QNA"
    assert context.visual_title == "LIMITS_SHOW BASE"
    assert "QNA" not in context.visual_title


def test_normalize_display_context_campaigns_prompt_status() -> None:
    context = normalize_display_command_context(
        top_level="admin",
        subcommand_path="campaigns prompt status",
        visual_top_level="campaigns",
    )

    assert context.service_title == "CAMPAIGNS"
    assert context.visual_title == "PROMPT STATUS"


def test_normalize_display_context_admin_command_keeps_admin_title() -> None:
    context = normalize_display_command_context(
        top_level="admin",
        subcommand_path="retention on",
    )

    assert context.service_title == "ADMIN"
    assert context.visual_title == "RETENTION ON"


def test_build_command_embed_uses_users_visual_top_level() -> None:
    async def _get_version() -> None:
        return None

    embed = asyncio.run(
        build_command_embed(
            top_level="admin",
            subcommand_path="users tempban_list",
            visual_top_level="users",
            footer_service=SimpleNamespace(get_version=_get_version),
        )
    )

    assert embed.title == "🛠️ __**TEMPBAN_LIST**__"
    assert embed.description == "*Command execution summary.*\n\n"
    assert get_footer_meta(embed) is not None
    assert get_footer_meta(embed).service_name == "users"


def test_build_command_embed_finalize_keeps_only_brand_without_configured_phrase() -> None:
    class _FooterService:
        async def get_version(self) -> str | None:
            return "dev7.1"

        async def is_enabled(self) -> bool:
            return True

        async def apply(self, embed: discord.Embed, *, default_service_name: str = "unknown") -> discord.Embed:
            embed.set_footer(text="Barcellometro dev7.1")
            return embed

    async def _run() -> discord.Embed:
        footer_service = _FooterService()
        embed = await build_command_embed(
            top_level="riassunto",
            subcommand_path="riassunto oggi",
            footer_service=footer_service,
        )
        await finalize_embed(embed, footer_service, default_service_name="riassunto")
        return embed

    embed = asyncio.run(_run())

    assert embed.footer.text == "Barcellometro dev7.1"


def test_build_command_embed_omits_top_level_duplication_for_parameterized_command() -> None:
    embed = asyncio.run(
        build_command_embed(
            top_level="admin",
            subcommand_path="qna limits_show",
            visual_top_level="qna",
            subtitle_args=["base"],
            lines=[("tier", "base")],
            footer_service=None,
        )
    )

    assert embed.title == "❓ __**LIMITS_SHOW BASE**__"
    assert embed.description == "*Command execution summary.*\n\n"
    assert "QNA LIMITS_SHOW BASE" not in (embed.title or "")


def test_build_command_embed_uses_readable_user_name_in_subtitle() -> None:
    embed = asyncio.run(
        build_command_embed(
            top_level="admin",
            subcommand_path="qna bonus_show",
            visual_top_level="qna",
            subtitle_args=[SimpleNamespace(display_name="Mario Rossi", global_name=None, name="mario")],
            lines=[("user", "<@123>")],
            footer_service=None,
        )
    )

    assert embed.title == "❓ __**BONUS_SHOW MARIO ROSSI**__"
    assert embed.description == "*Command execution summary.*\n\n"
    assert "<@123>" not in (embed.description or "")


def test_build_command_embed_uses_description_template_service() -> None:
    class _DbStub:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}

        async def get_setting(self, key: str):
            return self.values.get(key)

        async def set_setting(self, key: str, value: str) -> None:
            self.values[key] = value

        async def delete_setting(self, key: str) -> None:
            self.values.pop(key, None)

    async def _run() -> discord.Embed:
        template_service = DescriptionTemplateService(_DbStub())
        await template_service.set_template("qna", "Template per **{user_name}**")
        return await build_command_embed(
            top_level="admin",
            subcommand_path="qna limits_show",
            visual_top_level="qna",
            footer_service=None,
            interaction=SimpleNamespace(user=SimpleNamespace(display_name="Mario", name="mario")),
            description_template_service=template_service,
        )

    embed = asyncio.run(_run())
    assert embed.description == "*Template per **Mario***\n\n"


def test_build_command_embed_admin_standard_footer_omits_invented_phrase() -> None:
    class _FooterService:
        async def get_version(self) -> str | None:
            return "dev7.1"

        async def is_enabled(self) -> bool:
            return True

        async def apply(self, embed: discord.Embed, *, default_service_name: str = "unknown") -> discord.Embed:
            embed.set_footer(text="Barcellometro dev7.1")
            return embed

    async def _run() -> discord.Embed:
        footer_service = _FooterService()
        embed = await build_command_embed(
            top_level="admin",
            subcommand_path="footer template_global_show",
            footer_service=footer_service,
            footer_service_name="status",
            lines=[("Phrase", "In via di sviluppo.")],
        )
        await finalize_embed(embed, footer_service, default_service_name="status")
        return embed

    embed = asyncio.run(_run())

    assert embed.footer.text == "Barcellometro dev7.1"


def test_build_command_embed_formats_period_subtitle_for_riassunto_ultimi() -> None:
    embed = asyncio.run(
        build_command_embed(
            top_level="riassunto",
            subcommand_path="riassunto ultimi",
            subtitle_args=[1, "ore"],
            footer_service=None,
        )
    )

    assert embed.title == "🗒️ __**ULTIMA ORA**__"


def test_build_command_embed_formats_period_subtitle_for_attivita_ultimi() -> None:
    embed = asyncio.run(
        build_command_embed(
            top_level="admin",
            visual_top_level="attivita",
            subcommand_path="attivita ultimi",
            subtitle_args=[1, "minuti"],
            footer_service=None,
        )
    )

    assert embed.title == "📈 __**ULTIMO MINUTO**__"


def test_build_command_embed_formats_range_subtitle_centrally() -> None:
    embed = asyncio.run(
        build_command_embed(
            top_level="riassunto",
            subcommand_path="riassunto range",
            subtitle_args=["20/03/2026 10:15", "21/03/2026 11:45"],
            footer_service=None,
        )
    )

    assert embed.title == "🗒️ __**DAL 20/03 10:15 AL 21/03 11:45**__"


def test_build_command_embed_uses_real_top_level_for_resocontocanale() -> None:
    embed = asyncio.run(
        build_command_embed(
            top_level="resocontocanale",
            subcommand_path="resocontocanale status",
            footer_service=None,
        )
    )

    assert embed.title == "📓 __**STATUS**__"
    assert "RESOCONTO STATUS" not in (embed.description or "")


def test_build_command_embed_strips_ugly_prefixes_from_narrative_bullets() -> None:
    embed = asyncio.run(
        build_command_embed(
            top_level="riassunto",
            subcommand_path="riassunto oggi",
            lines=[
                ("dettaglio", "Ti ho inviato il riassunto in DM."),
                ("warning", "Phrase entry #1 not found."),
                ("result", "updated"),
                ("error", "Qualcosa è andato storto."),
            ],
            kind="warning",
            footer_service=None,
        )
    )

    description = embed.description or ""
    body = embed.fields[0].value
    assert "Dettaglio:" not in body
    assert "Warning:" not in body
    assert "Result:" not in body
    assert "Error:" not in body
    assert "• Ti ho inviato il riassunto in DM." in body
    assert "• Phrase entry #1 not found." in body
    assert "• Updated." in body
    assert "• Qualcosa è andato storto." in body
    assert description.startswith("*Command execution summary.*")


def test_build_command_embed_deduplicates_identity_lines_already_in_subtitle() -> None:
    embed = asyncio.run(
        build_command_embed(
            top_level="admin",
            visual_top_level="qna",
            subcommand_path="qna bonus_show",
            subtitle_args=[SimpleNamespace(display_name="Mario", global_name=None, name="mario")],
            lines=[("user", "<@123>"), ("bonus", 3), ("expires_at", "2026-03-21 10:00 UTC")],
            footer_service=None,
        )
    )

    info_field = embed.fields[0]
    assert info_field.name == "ℹ️ __**INFO**__"
    assert "• User:" not in info_field.value
    assert "<@123>" not in info_field.value
    assert "• Bonus: **3**" in info_field.value


def test_build_command_embed_deduplicates_tier_line_already_in_subtitle() -> None:
    embed = asyncio.run(
        build_command_embed(
            top_level="admin",
            visual_top_level="qna",
            subcommand_path="qna limits_show",
            subtitle_args=["base"],
            lines=[("tier", "base"), ("limit", 5)],
            footer_service=None,
        )
    )

    info_field = embed.fields[0]
    assert "Tier: **base**" not in info_field.value
    assert "• Limit: **5**" in info_field.value


def test_build_command_embed_skips_long_unreadable_subtitle_input() -> None:
    embed = asyncio.run(
        build_command_embed(
            top_level="admin",
            visual_top_level="triggers",
            subcommand_path="triggers phrases template_user_set",
            subtitle_args=["x" * 120],
            lines=[("user", "Mario"), ("text", "x" * 120)],
            footer_service=None,
        )
    )

    assert embed.title == "⚡ __**PHRASES TEMPLATE_USER_SET**__"
    assert "X" * 120 not in (embed.title or "")


def test_build_command_embed_never_reuses_subtitle_icon_for_info_sections() -> None:
    embed = asyncio.run(
        build_command_embed(
            top_level="admin",
            visual_top_level="qna",
            subcommand_path="qna limits_show",
            sections=[{"title": "Limits", "lines": [("max", 5)], "emoji": "ℹ️"}],
            footer_service=None,
        )
    )

    section_field = embed.fields[1]
    assert section_field.name != "ℹ️ __**LIMITS**__"
    assert section_field.name == "📊 __**LIMITS**__"


def test_build_command_embed_never_reuses_subtitle_icon_for_standard_kinds() -> None:
    scenarios = {
        "success": ("📋 __**RESULT**__", "✅"),
        "warning": ("📋 __**WARNINGS**__", "⚠️"),
        "error": ("🧩 __**ERRORS**__", "❌"),
    }

    for kind, (expected_section_header, subtitle_emoji) in scenarios.items():
        embed = asyncio.run(
            build_command_embed(
                top_level="admin",
                visual_top_level="qna",
                subcommand_path="qna status",
                kind=kind,
                sections=[{"title": expected_section_header.split("__**", 1)[1].rstrip("*_"), "lines": ["done"], "emoji": subtitle_emoji}],
                footer_service=None,
            )
        )

        assert len(embed.fields) == 2
        assert embed.fields[1].name == expected_section_header


def test_build_command_embed_uses_official_kind_mapping_for_all_standard_types() -> None:
    scenarios = {
        "success": ("✅ __**OK**__", 0x57F287),
        "warning": ("⚠️ __**WARNING**__", 0xFEE75C),
        "error": ("❌ __**ERROR**__", 0xED4245),
        "info": ("ℹ️ __**INFO**__", 0x3498DB),
    }

    for kind, (expected_field, color) in scenarios.items():
        embed = asyncio.run(
            build_command_embed(
                top_level="admin",
                visual_top_level="qna",
                subcommand_path="qna status",
                kind=kind,
                footer_service=None,
            )
        )

        assert len(embed.fields) == 1
        assert embed.fields[0].name == expected_field
        assert embed.fields[0].value == "—"
        assert embed.colour.value == color


def test_build_command_embed_keeps_blank_line_between_subtitle_and_body() -> None:
    embed = asyncio.run(
        build_command_embed(
            top_level="admin",
            visual_top_level="qna",
            subcommand_path="qna status",
            lines=[("detail", "Prima riga."), ("detail", "Seconda riga.")],
            compact_lines=True,
            footer_service=None,
        )
    )

    assert embed.description == "*Command execution summary.*\n\n"
    assert embed.fields[0].value == "• Prima riga.\n• Seconda riga."


def test_build_command_embed_strips_duplicate_kind_emoji_from_body_lines() -> None:
    embed = asyncio.run(
        build_command_embed(
            top_level="admin",
            visual_top_level="qna",
            subcommand_path="qna set",
            kind="success",
            lines=[("detail", "✅ Operazione completata."), ("status", "✅ enabled")],
            footer_service=None,
        )
    )

    info_field = embed.fields[0]
    assert "• ✅ Operazione completata." not in info_field.value
    assert "• Operazione completata." in info_field.value
    assert "• Status: **enabled**" in info_field.value


class _FooterDb:
    def __init__(self) -> None:
        self.settings: dict[str, str] = {}

    async def get_setting(self, key: str) -> str | None:
        return self.settings.get(key)

    async def set_setting(self, key: str, value: str) -> None:
        self.settings[key] = value

    async def fetchall(self, _query: str, _params: tuple[str, ...]):
        return []

    async def list_settings_by_prefix(self, prefix: str):
        return await self.fetchall("SELECT key, value FROM settings WHERE key LIKE %s ORDER BY key", (prefix + "%",))


def _build_footer_service() -> FooterService:
    return FooterService(_FooterDb())


def test_build_command_embed_admin_embed_includes_global_phrase() -> None:
    async def _run() -> discord.Embed:
        footer_service = _build_footer_service()
        await footer_service.set_version('dev7.1')
        await footer_service.set_global_phrase('In via di sviluppo')
        embed = await build_command_embed(
            top_level='admin',
            subcommand_path='footer template_global_show',
            footer_service=footer_service,
            footer_service_name='status',
            lines=[('Phrase', 'In via di sviluppo')],
        )
        await finalize_embed(embed, footer_service, default_service_name='status')
        return embed

    embed = asyncio.run(_run())

    assert embed.footer is not None
    assert embed.footer.text == 'Barcellometro dev7.1 · In via di sviluppo'


def test_build_command_embed_default_footer_mode_uses_centralized_meta_pipeline() -> None:
    async def _run() -> discord.Embed:
        footer_service = _build_footer_service()
        await footer_service.set_version('dev7.1')
        await footer_service.set_global_phrase('Sempre acceso')
        embed = await build_command_embed(
            top_level='admin',
            subcommand_path='status',
            footer_service=footer_service,
            footer_service_name='status',
        )
        await finalize_embed(embed, footer_service, default_service_name='status')
        return embed

    embed = asyncio.run(_run())

    assert embed.footer is not None
    assert embed.footer.text == 'Barcellometro dev7.1 · Sempre acceso'


def test_build_command_embed_config_embed_includes_global_phrase() -> None:
    async def _run() -> discord.Embed:
        footer_service = _build_footer_service()
        await footer_service.set_version('dev7.1')
        await footer_service.set_global_phrase('Footer globale')
        embed = await build_command_embed(
            top_level='admin',
            subcommand_path='audio clips limits_show',
            footer_service=footer_service,
            footer_service_name='audio_notes',
            lines=[('Queue Max', 50)],
        )
        await finalize_embed(embed, footer_service, default_service_name='audio_notes')
        return embed

    embed = asyncio.run(_run())

    assert embed.footer is not None
    assert embed.footer.text == 'Barcellometro dev7.1 · Footer globale'


def test_finalize_embed_without_footer_service_sets_brand_version_footer() -> None:
    async def _run() -> discord.Embed:
        embed = await build_command_embed(
            top_level="riassunto",
            subcommand_path="riassunto oggi",
            footer_service=None,
        )
        await finalize_embed(embed, None, default_service_name="riassunto")
        return embed

    embed = asyncio.run(_run())

    assert embed.footer is not None
    assert embed.footer.text is not None
    assert embed.footer.text == "Barcellometro"
    assert "Dati elaborati con" not in embed.footer.text



def test_finalize_embed_without_footer_service_keeps_contributor_segment() -> None:
    async def _run() -> discord.Embed:
        embed = discord.Embed(title="Status")
        attach_footer_meta(
            embed,
            service_name="status",
            contributors=["llama3.2"],
            used_local_processing=False,
        )
        await finalize_embed(embed, None, default_service_name="status")
        return embed

    embed = asyncio.run(_run())

    assert embed.footer is not None
    assert embed.footer.text is not None
    assert embed.footer.text == "Barcellometro · Dati elaborati con llama3.2"


def test_build_command_embed_uses_embed_namespace_title_for_footer_show() -> None:
    embed = asyncio.run(
        build_command_embed(
            top_level="embed",
            subcommand_path="footer template_global_show",
            sections=[],
            footer_service=None,
        )
    )

    assert embed.title == "📦 __**FOOTER TEMPLATE_GLOBAL_SHOW**__"


def test_build_command_embed_uses_service_name_in_embed_footer_subtitle_without_body_duplication() -> None:
    embed = asyncio.run(
        build_command_embed(
            top_level="embed",
            subcommand_path="footer template_service_show",
            subtitle_args=["riassunto"],
            lines=[("phrase", "Servizio"), ("thumbnail", "https://example.com/service.png")],
            footer_service=None,
        )
    )

    assert embed.title == "📦 __**FOOTER TEMPLATE_SERVICE_SHOW RIASSUNTO**__"
    assert "• Service:" not in embed.fields[0].value


def test_send_standard_response_uses_interaction_command_description_in_english(monkeypatch) -> None:
    async def _run() -> None:
        interaction = SimpleNamespace(
            command=SimpleNamespace(description="Show configured AI fallback models."),
            response=SimpleNamespace(is_done=lambda: False),
            followup=SimpleNamespace(),
        )
        captured: dict[str, object] = {}

        async def _capture_send(*_args, **kwargs) -> None:
            captured["embeds"] = kwargs["embeds"]

        monkeypatch.setattr(command_embeds_module, "send_command_embeds", _capture_send)
        monkeypatch.setattr(command_embeds_module, "finalize_embeds_rendering", AsyncMock())
        await send_standard_response(
            interaction,
            top_level="ai",
            subcommand_path="fallback_show",
            lines=[("Task", "campaign_editorial")],
            relevant_parameters=["campaign_editorial"],
        )
        embed = captured["embeds"][0]
        assert embed.description == "*Show configured AI fallback models.*\n\n"
        assert embed.title == "🧠 __**FALLBACK_SHOW CAMPAIGN_EDITORIAL**__"

    asyncio.run(_run())


def test_send_standard_response_uses_interaction_command_description_in_italian(monkeypatch) -> None:
    async def _run() -> None:
        interaction = SimpleNamespace(
            command=SimpleNamespace(description="Mostra lo stato audio."),
            response=SimpleNamespace(is_done=lambda: False),
            followup=SimpleNamespace(),
        )
        captured: dict[str, object] = {}

        async def _capture_send(*_args, **kwargs) -> None:
            captured["embeds"] = kwargs["embeds"]

        monkeypatch.setattr(command_embeds_module, "send_command_embeds", _capture_send)
        monkeypatch.setattr(command_embeds_module, "finalize_embeds_rendering", AsyncMock())
        await send_standard_response(
            interaction,
            top_level="audio",
            subcommand_path="audio status",
            lines=[("Enabled", True)],
        )
        embed = captured["embeds"][0]
        assert embed.description == "*Mostra lo stato audio.*\n\n"
        assert embed.title == "🎙️ __**STATUS**__"

    asyncio.run(_run())


def test_send_legacy_standard_response_forwards_description_and_parameters(monkeypatch) -> None:
    async def _run() -> None:
        interaction = SimpleNamespace()
        mocked_send_standard = AsyncMock()
        monkeypatch.setattr(command_embeds_module, "send_standard_response", mocked_send_standard)
        await send_legacy_standard_response(
            interaction,
            top_level="ai",
            path_parts=["fallback_show"],
            entries=[("Task", "campaign_editorial"), ("Model", "openai:gpt-4o-mini")],
            command_description="Show configured AI fallback models.",
            relevant_parameters=["campaign_editorial"],
        )

        kwargs = mocked_send_standard.await_args.kwargs
        assert kwargs["command_description"] == "Show configured AI fallback models."
        assert kwargs["relevant_parameters"] == ["campaign_editorial"]
        assert kwargs["subcommand_path"] == "FALLBACK_SHOW"

    asyncio.run(_run())
