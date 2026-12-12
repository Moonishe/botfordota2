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


# ---------------------------------------------------------------------------
# LLM Editorial Brain
# ---------------------------------------------------------------------------

from datetime import datetime, timezone  # noqa: E402

from bot.services.llm_translator import (  # noqa: E402
    SYSTEM_PROMPT_EDITORIAL_BRAIN,
    EditorialDecision,
    build_editorial_fallback_ru,
)

_NOW = datetime(2026, 12, 12, 11, 0, tzinfo=timezone.utc)


def _ev(source: str, title: str, text: str, *, hint: bool = False, reason: str = "", files: int = 0) -> dict:
    return {
        "source": source,
        "title": title,
        "text": text,
        "url": "https://github.com/muk-as/DOTA2_CLIENT/commit/abc",
        "files_changed": files,
        "is_major_hint": hint,
        "hint_reason": reason,
    }


def _noise_events() -> list[dict]:
    return [
        _ev(
            "github:muk-as/DOTA2_CLIENT",
            "7021 | 3 files | https://t.me/DOTA_DM",
            "steam.inf: 7020 → 7021; dota.signatures (~2 изм.)\n"
            "[steam.inf] -ClientVersion=7020 | +ClientVersion=7021 | -PatchVersion=7.40.1 | +PatchVersion=7.40.2",
            files=3,
        ),
        _ev(
            "github:muk-as/DOTA2_WEB",
            "7021 | 14 files",
            'dota_russian.txt (~5 изм.); abilities_schinese.txt (~3 изм.)\n[dota_russian.txt] -"DOTA_X" "a" | +"DOTA_X" "b"',
            files=14,
        ),
        _ev(
            "github:muk-as/DOTA2_WEB",
            "570 - Dota 2 | 2 files",
            "app_570_history_2026.json (~2 изм.); libclient.rabin.txt (~10 изм.)\n"
            "[app_570_history_2026.json] -timeupdated: 1700 | +timeupdated: 1701",
            files=2,
        ),
    ]


def _bex_events() -> list[dict]:
    return [
        _ev(
            "github:muk-as/DOTA2_WEB",
            "7022 | 41 files | https://t.me/DOTA_DM",
            "bex.json (новый); bex_engorge.json (новый); steam.inf: 7021 → 7022\n"
            '[bex.json] +"name": "Bex" | +"primary_attr": "agility"',
            hint=True,
            reason="Новый герой: Bex; Новая способность: bex_engorge",
            files=41,
        ),
        _ev(
            "telegram:DataVPK",
            "Новый герой Bex в файлах игры",
            "🔥 В VPK найден новый герой Bex — ловкач ближнего боя.\nСпособности: Engorge, Tail Swipe. #datamine https://t.me/DataVPK/123",
        ),
    ]


def _llm_settings() -> Settings:
    return _client_settings(llm_provider_order="openai", openai_api_key="sk-test", openai_models="gpt-4o-mini")


def _mock_llm(translator: LLMTranslator, reply: str, captured: list[str] | None = None):
    async def fake(session, route, system_prompt, user_prompt, max_tokens):  # type: ignore[no-untyped-def]
        assert system_prompt == SYSTEM_PROMPT_EDITORIAL_BRAIN
        if captured is not None:
            captured.append(user_prompt)
        return reply

    return patch.object(translator, "_call_openai", new=AsyncMock(side_effect=fake)), patch.object(
        translator, "_call_anthropic", new=AsyncMock(side_effect=fake)
    )


# ----------------------------- deterministic fallback -----------------------------


def test_fallback_ignores_version_bumps_and_localization() -> None:
    d = build_editorial_fallback_ru(_noise_events(), now=_NOW)
    assert isinstance(d, EditorialDecision)
    assert d.action == "ignore"
    assert d.should_pin is False
    assert d.headline == "" and d.bullets == []
    assert d.route_used == "fallback"
    assert d.reason


def test_fallback_generic_size_hint_over_pure_noise_is_not_major() -> None:
    ev = _noise_events()[0]
    ev.update(is_major_hint=True, hint_reason="Крупное обновление (564 файлов)", files_changed=564)
    d = build_editorial_fallback_ru([ev], now=_NOW)
    assert d.action != "major_update"
    assert d.should_pin is False


def test_fallback_minor_digest_for_small_real_changes() -> None:
    events = [
        _ev(
            "github:muk-as/DOTA2_CLIENT",
            "7023 | 2 files",
            'abilities_tooltips.txt (~2 изм.)\n[abilities_tooltips.txt] -"Damage" "100" | +"Damage" "110"',
            files=2,
        ),
        _ev("telegram:DataVPKchanges", "Правка описания", "Исправлено описание Blink Dagger в тултипе."),
    ]
    d = build_editorial_fallback_ru(events, now=_NOW)
    assert d.action == "minor_digest"
    assert d.should_pin is False
    assert d.topic_key == "minor_fixes_dec12"
    assert d.headline == d.headline.upper() and d.headline
    assert 2 <= len(d.bullets) <= 6
    assert any("Blink Dagger" in b for b in d.bullets)
    assert not any("files" in b.lower() for b in d.bullets)


def test_fallback_major_only_with_hint_combines_github_and_datavpk() -> None:
    d = build_editorial_fallback_ru(_bex_events() + _noise_events(), now=_NOW)
    assert d.action == "major_update"
    assert d.should_pin is True
    assert d.topic_key == "hero_bex"
    assert "BEX" in d.headline and d.headline == d.headline.upper()
    assert 2 <= len(d.bullets) <= 6
    joined = "\n".join(d.bullets)
    assert "Bex" in joined
    assert "Engorge" in joined  # from DataVPK post
    assert "t.me" not in joined and "#datamine" not in joined and "🔥" not in joined
    assert "41 files" not in joined

    # Same DataVPK post without any is_major_hint -> never major in fallback
    d2 = build_editorial_fallback_ru([_bex_events()[1]], now=_NOW)
    assert d2.action == "minor_digest" and d2.should_pin is False


def test_fallback_dedups_against_recent_posts() -> None:
    recent = [{"topic_key": "hero_bex", "headline": "НОВЫЙ ГЕРОЙ BEX", "summary": "Bex найден в файлах"}]
    d = build_editorial_fallback_ru(_bex_events(), recent_posts=recent, now=_NOW)
    assert d.action == "ignore"
    assert d.should_pin is False
    assert d.topic_key == "hero_bex"


def test_fallback_empty_events_is_ignore() -> None:
    d = build_editorial_fallback_ru([], now=_NOW)
    assert d.action == "ignore" and d.bullets == [] and d.headline == ""


# ----------------------------- LLM path -----------------------------


@pytest.mark.asyncio
async def test_editorial_llm_major_update_combines_sources() -> None:
    translator = LLMTranslator(_llm_settings())
    reply = json.dumps(
        {
            "action": "major_update",
            "should_pin": True,
            "headline": "Новый герой Bex: первые детали",
            "bullets": [
                "• В файлах игры появился новый герой Bex — ловкач ближнего боя",
                "1. Способности: Engorge и Tail Swipe",
                "Способности: Engorge и Tail Swipe",
                "",
                "Подробности: https://t.me/DataVPK/123",
            ],
            "topic_key": "Hero Bex",
            "reason": "Новый герой — крупная новость",
        },
        ensure_ascii=False,
    )
    captured: list[str] = []
    p1, p2 = _mock_llm(translator, f"```json\n{reply}\n```", captured)
    recent = [{"topic_key": "patch_7_40b", "headline": "ПАТЧ 7.40B", "summary": "Баланс-патч"}]
    with p1, p2:
        d = await translator.evaluate_and_compose_updates_ru(None, _bex_events(), recent)  # type: ignore[arg-type]

    assert d.action == "major_update"
    assert d.should_pin is True
    assert d.headline == "НОВЫЙ ГЕРОЙ BEX: ПЕРВЫЕ ДЕТАЛИ"
    assert d.bullets == [
        "В файлах игры появился новый герой Bex — ловкач ближнего боя",
        "Способности: Engorge и Tail Swipe",
        "Подробности",
    ]
    assert d.topic_key == "hero_bex"
    assert d.route_used == translator.last_used_route and d.route_used
    prompt = captured[0]
    assert "github:muk-as/DOTA2_WEB" in prompt and "telegram:DataVPK" in prompt
    assert "patch_7_40b" in prompt
    assert "Новый герой: Bex" in prompt


@pytest.mark.asyncio
async def test_editorial_llm_ignore_duplicate_from_recent_posts() -> None:
    translator = LLMTranslator(_llm_settings())
    reply = json.dumps(
        {
            "action": "ignore",
            "should_pin": True,
            "headline": "НОВЫЙ ГЕРОЙ BEX",
            "bullets": ["повтор"],
            "topic_key": "hero_bex",
            "reason": "Уже опубликовано 5 минут назад из DOTA2_WEB",
        },
        ensure_ascii=False,
    )
    captured: list[str] = []
    p1, p2 = _mock_llm(translator, reply, captured)
    recent = [{"topic_key": "hero_bex", "headline": "НОВЫЙ ГЕРОЙ BEX", "summary": "Bex найден в файлах"}]
    with p1, p2:
        d = await translator.evaluate_and_compose_updates_ru(None, [_bex_events()[1]], recent)  # type: ignore[arg-type]
    assert d.action == "ignore"
    assert d.should_pin is False
    assert d.headline == "" and d.bullets == []
    assert d.topic_key == "hero_bex"
    assert "Уже опубликовано" in d.reason
    assert "[hero_bex] НОВЫЙ ГЕРОЙ BEX" in captured[0]


@pytest.mark.asyncio
async def test_editorial_llm_minor_digest_never_pins_and_repin_guard() -> None:
    translator = LLMTranslator(_llm_settings())
    reply = json.dumps(
        {
            "action": "minor_digest",
            "should_pin": True,
            "headline": "мелкие правки",
            "bullets": ["Исправлен тултип Blink Dagger", "Мелкие правки строк"],
            "topic_key": "",
            "reason": "мелочь",
        },
        ensure_ascii=False,
    )
    p1, p2 = _mock_llm(translator, reply)
    with p1, p2:
        d = await translator.evaluate_and_compose_updates_ru(None, [_bex_events()[1]])  # type: ignore[arg-type]
    assert d.action == "minor_digest" and d.should_pin is False
    assert d.topic_key.startswith("minor_fixes_")
    assert d.headline == "МЕЛКИЕ ПРАВКИ"

    # Major continuation of an already-published topic: publish, but do not re-pin
    translator2 = LLMTranslator(_llm_settings())
    reply2 = json.dumps(
        {
            "action": "major_update",
            "should_pin": "true",
            "headline": "BEX: НОВЫЕ ПОДРОБНОСТИ",
            "bullets": ["Раскрыт ультимейт Bex", "Найдены модели"],
            "topic_key": "hero_bex",
            "reason": "новые детали",
        },
        ensure_ascii=False,
    )
    p1, p2 = _mock_llm(translator2, reply2)
    recent = [{"topic_key": "hero_bex", "headline": "НОВЫЙ ГЕРОЙ BEX", "summary": "..."}]
    with p1, p2:
        d2 = await translator2.evaluate_and_compose_updates_ru(None, _bex_events(), recent)  # type: ignore[arg-type]
    assert d2.action == "major_update" and d2.should_pin is False


@pytest.mark.asyncio
async def test_editorial_llm_cannot_promote_pure_noise_to_major() -> None:
    translator = LLMTranslator(_llm_settings())
    reply = json.dumps(
        {
            "action": "major_update",
            "should_pin": True,
            "headline": "ОБНОВЛЕНИЕ КЛИЕНТА 7021",
            "bullets": ["Клиент обновлён до 7021", "Обновлены переводы"],
            "topic_key": "client_7021",
            "reason": "много файлов",
        },
        ensure_ascii=False,
    )
    p1, p2 = _mock_llm(translator, reply)
    with p1, p2:
        d = await translator.evaluate_and_compose_updates_ru(None, _noise_events())  # type: ignore[arg-type]
    assert d.action == "minor_digest"
    assert d.should_pin is False
    assert d.headline == "СВОДКА МЕЛКИХ ИЗМЕНЕНИЙ DOTA 2"


@pytest.mark.asyncio
async def test_editorial_falls_back_when_llm_fails_or_unconfigured() -> None:
    translator = LLMTranslator(_llm_settings())
    p1, p2 = _mock_llm(translator, '{"action": "publish_now", "bullets": []}')
    with p1, p2:
        d = await translator.evaluate_and_compose_updates_ru(None, _bex_events())  # type: ignore[arg-type]
    assert d.route_used == "fallback"
    assert d.action == "major_update" and d.should_pin is True and d.topic_key == "hero_bex"

    translator2 = LLMTranslator(_llm_settings())
    p1, p2 = _mock_llm(translator2, "not json at all")
    with p1, p2:
        d2 = await translator2.evaluate_and_compose_updates_ru(None, _noise_events())  # type: ignore[arg-type]
    assert d2.route_used == "fallback" and d2.action == "ignore"

    translator3 = LLMTranslator(_client_settings(llm_provider_order="openai"))
    with patch.object(type(translator3), "is_configured", new=property(lambda self: False)):
        d3 = await translator3.evaluate_and_compose_updates_ru(None, _bex_events())  # type: ignore[arg-type]
    assert d3.route_used == "fallback" and d3.action == "major_update"

    assert (await translator3.evaluate_and_compose_updates_ru(None, [])).action == "ignore"  # type: ignore[arg-type]


def test_detect_major_topic_patch_before_hero_and_requires_new_hero_evidence() -> None:
    from bot.services.llm_translator import _detect_major_topic

    # Patch 7.40b mentioning npc_dota_hero_pudge must detect PATCH, never "НОВЫЙ ГЕРОЙ PUDGE"
    patch_ev = _ev(
        "github:muk-as/DOTA2_CLIENT",
        "Patch 7.40b balance changes",
        "[npc_heroes.txt] npc_dota_hero_pudge armor +1",
        hint=True,
        reason="Затронут игровой файл (npc_heroes)",
    )
    topic, headline = _detect_major_topic([patch_ev])
    assert topic == "patch_7_40b"
    assert headline == "DOTA 2: ПАТЧ 7.40B"

    # Arbitrary npc_dota_hero_axe mention without new-hero hint_reason or status=added must NOT say "НОВЫЙ ГЕРОЙ"
    balance_ev = _ev(
        "github:muk-as/DOTA2_CLIENT",
        "7040 | 1 file",
        "[npc_heroes.txt] +npc_dota_hero_axe | +AttackDamageMin 30",
        hint=True,
        reason="Затронут игровой файл (npc_heroes)",
    )
    topic2, headline2 = _detect_major_topic([balance_ev])
    assert not topic2.startswith("hero_")
    assert "НОВЫЙ ГЕРОЙ" not in headline2
    assert headline2 == "КРУПНОЕ ОБНОВЛЕНИЕ DOTA 2"

    # Explicit status="added" evidence DOES detect new hero
    added_hero_ev = {
        **_ev(
            "github:muk-as/DOTA2_CLIENT",
            "7041 | 1 file",
            "[npc_heroes.txt] +npc_dota_hero_bex",
            hint=True,
            reason="Затронут игровой файл (npc_heroes)",
        ),
        "status": "added",
    }
    topic3, headline3 = _detect_major_topic([added_hero_ev])
    assert topic3 == "hero_bex"
    assert headline3 == "DOTA 2: НОВЫЙ ГЕРОЙ BEX"


def test_editorial_prompt_prioritizes_major_hint_events_over_25_minor_commits() -> None:
    major_ev = _ev(
        "telegram:datavpk",
        "НОВЫЙ АКТ 3 В ФАЙЛАХ ИГРЫ",
        "Найдены файлы нового акта и карты ивента!",
        hint=True,
        reason="Крупный пост @DataVPK (новый акт)",
    )
    minor_events = [
        _ev("github:muk-as/DOTA2_WEB", f"minor commit #{i}", f"Small tooltip change #{i}", files=1)
        for i in range(30)
    ]
    prompt = LLMTranslator._build_editorial_prompt([major_ev, *minor_events], recent_posts=[], now=_NOW)
    assert "НОВЫЙ АКТ 3 В ФАЙЛАХ ИГРЫ" in prompt
    assert "СОБЫТИЯ (25):" in prompt
    # Oldest minor commits (0..5) are dropped while major_ev is kept first
    assert "minor commit #0" not in prompt
    assert "minor commit #29" in prompt


def test_fallback_ignores_bare_folder_prefix_buildid_ticks_but_keeps_real_hero_files() -> None:
    steam_api_tick = _ev(
        "github:muk-as/DOTA2_WEB",
        "steam_api | 2 files",
        '570 - Dota 2.json: 6301 → 6302\n[570 - Dota 2.json] -"buildid": "6301" | +"buildid": "6302"',
        files=2,
    )
    d = build_editorial_fallback_ru([steam_api_tick], now=_NOW)
    assert d.action == "ignore"
    assert d.should_pin is False

    # Bare folder prefix in title must NOT mark real filenames under dota2_heroes/ as noise
    real_hero_edit = {
        **_ev(
            "github:muk-as/DOTA2_WEB",
            "dota2_heroes | 1 file",
            "bex.json (~4 изм.)\n[bex.json] +\"base_damage\": 55",
            files=1,
        ),
        "file_names": ["dota2_heroes/global/bex.json"],
    }
    d2 = build_editorial_fallback_ru([real_hero_edit], now=_NOW)
    assert d2.action == "minor_digest"
