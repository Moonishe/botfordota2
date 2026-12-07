import json
from unittest.mock import AsyncMock, patch

import pytest

from bot.config import Settings
from bot.services.llm_translator import LLMTranslator


@pytest.mark.asyncio
async def test_translate_patch_data_openai() -> None:
    settings = Settings(
        telegram_bot_token="123:test",
        telegram_chat_id="-1001",
        llm_provider="openai",
        openai_api_key="sk-test",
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
            {"ability_id": 1, "ability_notes": [{"indent_level": 1, "note": "Cooldown increased from 15 to 17"}]}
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
            "Перезарядка увеличена с 15 до 17",
            "Базовая броня уменьшена на 1",
        ],
        ensure_ascii=False,
    )

    with patch.object(translator, "_call_openai", new=AsyncMock(return_value=f"```json\n{fake_response}\n```")):
        result = await translator.translate_patch_data(session=None, raw_patch=sample_patch)  # type: ignore[arg-type]

    assert result["general_notes"][0]["title"] == "Экономика"
    assert result["general_notes"][0]["generic"][0]["note"] == "Золото уменьшено на 10%"
    assert result["items"][0]["ability_notes"][0]["note"] == "Перезарядка увеличена с 15 до 17"
    assert result["heroes"][0]["hero_notes"][0]["note"] == "Базовая броня уменьшена на 1"
    # Ensure original dict was not mutated
    assert sample_patch["heroes"][0]["hero_notes"][0]["note"] == "Base Armor reduced by 1"
