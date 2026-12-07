from pathlib import Path

from bot.services.dota_assets import AbilityMeta, DotaAssets, HeroMeta
from bot.services.html_renderer import HtmlRenderer


def test_render_patch_html(tmp_path: Path) -> None:
    assets = DotaAssets()
    assets.heroes[1] = HeroMeta(hero_id=1, slug="antimage", name_ru="Anti-Mage", primary_attr=1)
    assets.items[1] = AbilityMeta(ability_id=1, name_raw="item_blink", name_ru="Blink Dagger", is_item=True)

    renderer = HtmlRenderer(output_dir=tmp_path, assets=assets)
    patch_data = {
        "patch_number": "7.42a",
        "patch_name": "7.42a",
        "patch_timestamp": 1795507200,
        "general_notes": [{"title": "Экономика", "generic": [{"indent_level": 1, "note": "Золото изменено"}]}],
        "items": [{"ability_id": 1, "ability_notes": [{"indent_level": 1, "note": "Перезарядка 15 сек"}]}],
        "neutral_items": [],
        "heroes": [
            {
                "hero_id": 1,
                "hero_notes": [{"indent_level": 1, "note": "Базовая броня +1"}],
                "abilities": [],
            }
        ],
    }

    out = renderer.render_patch(patch_data)
    assert out.exists()
    content = out.read_text(encoding="utf-8")
    assert "ПАТЧ 7.42a" in content
    assert "Anti-Mage" in content
    assert "Blink Dagger" in content
    assert "Базовая броня +1" in content
    assert "antimage.png" in content


def test_render_news_html(tmp_path: Path) -> None:
    assets = DotaAssets()
    renderer = HtmlRenderer(output_dir=tmp_path, assets=assets)
    out = renderer.render_news(
        gid="689775303935921243",
        title_ru="Тёмный карнавал: Космический хаос",
        subtitle_ru="Новый кооперативный режим на четверых",
        body_html_ru='<p>Добро пожаловать в новый ивент!</p><script>alert(1)</script><a href="javascript:alert(2)">bad</a><a href="https://dota2.com">ok</a>',
        source_url="https://www.dota2.com/newsentry/689775303935921243",
        timestamp=1795507200,
    )
    assert out.exists()
    content = out.read_text(encoding="utf-8")
    assert "Тёмный карнавал: Космический хаос" in content
    assert "Добро пожаловать в новый ивент!" in content
    assert "<script>" not in content
    assert "alert(1)" not in content
    assert "javascript:" not in content
    assert 'href="https://dota2.com"' in content
