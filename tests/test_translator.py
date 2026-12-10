import json
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest

from bot.config import LLMRoute, Settings
from bot.services.llm_translator import LLMTranslator


@pytest.mark.asyncio
async def test_translate_patch_data_with_reroute() -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        telegram_bot_token="123:test",
        telegram_chat_id="-1001",
        llm_provider_order="gemini,openai",
        gemini_api_key="gem-test",
        gemini_models="gemini-4-hydrogen,gemini-3.8-flash",
        niceai_api_key="niceai-test",
        openai_api_key="sk-test",
        openai_models="gpt-4o-mini",
    )
    translator = LLMTranslator(settings)

    sample_patch = {
        "patch_number": "7.42a",
        "patch_name": "7.42a",
        "patch_timestamp": 1795507200,
        "general_notes": [
            {"title": "Economy", "generic": [{"indent_level": 1, "note": "Gold reduced by 10%"}]}
        ],
        "items": [
            {"ability_id": 1, "ability_notes": [{"indent_level": 1, "note": "Blink Dagger cooldown increased from 15 to 17"}]}
        ],
        "neutral_items": [],
        "heroes": [
            {
                "hero_id": 1,
                "hero_notes": [{"indent_level": 1, "note": "Base Armor reduced by 1"}],
                "abilities": [],
            }
        ],
    }

    fake_response = json.dumps(
        [
            "Экономика",
            "Золото уменьшено на 10%",
            "Перезарядка Blink Dagger увеличена с 15 до 17",
            "Базовая броня уменьшена на 1",
        ],
        ensure_ascii=False,
    )

    calls: list[str] = []

    async def fake_call_openai(session, route: LLMRoute, system_prompt: str, user_prompt: str, max_tokens: int) -> str:
        calls.append(f"{route.provider}/{route.model}")
        if route.model == "gemini-4-hydrogen":
            raise aiohttp.ClientResponseError(
                request_info=None,  # type: ignore[arg-type]
                history=(),
                status=429,
                message="Rate limit",
            )
        return f"```json\n{fake_response}\n```"

    with patch.object(translator, "_call_openai", new=AsyncMock(side_effect=fake_call_openai)):
        result = await translator.translate_patch_data(session=None, raw_patch=sample_patch)  # type: ignore[arg-type]

    route_names = [f"{r.provider}/{r.model}" for r in settings.llm_routes]
    assert route_names[:3] == [
        "gemini/gemini-4-hydrogen",
        "niceai/glm-5-3-flash",
        "gemini/gemini-3.8-flash",
    ]
    assert calls == ["gemini/gemini-4-hydrogen", "niceai/glm-5-3-flash"]
    assert translator.last_used_route == "niceai/glm-5-3-flash"
    assert result["general_notes"][0]["title"] == "Экономика"
    assert result["items"][0]["ability_notes"][0]["note"] == "Перезарядка Blink Dagger увеличена с 15 до 17"
    assert sample_patch["heroes"][0]["hero_notes"][0]["note"] == "Base Armor reduced by 1"


def _client_settings(**kw: str) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        telegram_bot_token="123:test",
        telegram_chat_id="-1001",
        **kw,
    )


def _changes() -> list:
    from bot.monitors.github_monitor import RepoChange

    return [
        RepoChange(
            repo="muk-as/DOTA2_CLIENT",
            sha="a" * 40,
            short_sha="aaaaaaa",
            message="7020 | 564 files | https://t.me/DOTA_DM",
            html_url="https://github.com/x",
            committed_at="",
            files_changed=564,
            file_names=["game/dota/scripts/heroes/bex.json", "game/dota/scripts/abilities/bex_engorge.json"],
            diff_summary="steam.inf: 7019 → 7020",
            is_major=True,
            major_reason="Крупное обновление (564 файлов)",
        )
    ]


@pytest.mark.asyncio
async def test_summarize_client_updates_fallback_without_llm() -> None:
    settings = _client_settings(llm_provider_order="openai")
    translator = LLMTranslator(settings)
    with patch.object(type(translator), "is_configured", new=property(lambda self: False)):
        text = await translator.summarize_client_updates_ru(None, _changes())  # type: ignore[arg-type]
    lines = text.splitlines()
    assert 2 <= len(lines) <= 5
    assert all(ln.startswith("• ") for ln in lines)
    assert "Bex" in text and "bex_engorge" in text
    assert "7020" in text
    assert "t.me" not in text


@pytest.mark.asyncio
async def test_summarize_client_updates_llm_and_failure_fallback() -> None:
    settings = _client_settings(llm_provider_order="openai", openai_api_key="sk-test", openai_models="gpt-4o-mini")
    translator = LLMTranslator(settings)
    reply = json.dumps(
        {"bullets": ["• Добавлен новый герой Bex и способность bex_engorge", "Клиент обновлён до билда 7020", ""]},
        ensure_ascii=False,
    )
    with patch.object(translator, "_call_openai", new=AsyncMock(return_value=reply)), patch.object(
        translator, "_call_anthropic", new=AsyncMock(return_value=reply)
    ):
        text = await translator.summarize_client_updates_ru(None, _changes())  # type: ignore[arg-type]
    assert text == "• Добавлен новый герой Bex и способность bex_engorge\n• Клиент обновлён до билда 7020"

    translator2 = LLMTranslator(settings)
    with patch.object(translator2, "_call_openai", new=AsyncMock(return_value="not json")), patch.object(
        translator2, "_call_anthropic", new=AsyncMock(return_value="not json")
    ):
        text2 = await translator2.summarize_client_updates_ru(None, _changes())  # type: ignore[arg-type]
    assert "Bex" in text2 and text2.startswith("• ")
    assert await translator2.summarize_client_updates_ru(None, []) == ""  # type: ignore[arg-type]
