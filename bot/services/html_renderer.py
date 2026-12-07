from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any

from jinja2 import Environment, BaseLoader

from bot.services.dota_assets import DotaAssets
from bot.services.llm_translator import sanitize_news_html


def classify_patch_kind(patch_number: str, heroes_count: int = 0) -> tuple[str, str, str]:
    """Return (file_tag, badge_en, badge_ru) for lettered vs global patches."""
    ver = patch_number.strip().lower()
    if re.fullmatch(r"\d+\.\d+[a-z]+", ver):
        return "minor_change", "MINOR CHANGE", "Minor Change · Балансный патч"
    return "global_patch", "GLOBAL PATCH", "Global Patch · Глобальное обновление"


def slugify_filename(text: str, fallback: str = "update", max_len: int = 48) -> str:
    """Build a clean ASCII filename slug from an English or mixed title."""
    translit_map = {
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
        "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
        "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
        "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
        "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    }
    lowered = text.lower().strip()
    ascii_chars = "".join(translit_map.get(ch, ch) for ch in lowered)
    slug = re.sub(r"[^a-z0-9]+", "_", ascii_chars).strip("_")
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip("_")
    if slug:
        return slug
    safe_fb = re.sub(r"[^a-zA-Z0-9_-]+", "_", fallback).strip("_")
    return safe_fb[:max_len] or "update"

PATCH_TEMPLATE = """<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Dota 2 — Патч {{ patch_name }} (RU)</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Cinzel:wght@600;800&family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
  <style>
    :root {
      --bg: #0b0e14;
      --bg-card: #131822;
      --bg-card-hover: #181f2c;
      --border: #252d3d;
      --crimson: #e63926;
      --crimson-glow: rgba(230, 57, 38, 0.28);
      --gold: #d4b068;
      --text: #e3e7ef;
      --muted: #939eb3;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      background: radial-gradient(circle at top center, #1b1116 0%, var(--bg) 520px);
      color: var(--text);
      font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
      line-height: 1.6;
      min-height: 100vh;
    }
    .hero-banner {
      border-bottom: 1px solid var(--border);
      background: linear-gradient(180deg, rgba(230,57,38,0.14) 0%, rgba(11,14,20,0.92) 100%);
      padding: 56px 20px 40px;
      text-align: center;
    }
    .badge {
      display: inline-block;
      padding: 4px 12px;
      font-size: 12px;
      font-weight: 700;
      letter-spacing: 0.14em;
      text-transform: uppercase;
      color: var(--gold);
      border: 1px solid rgba(212, 176, 104, 0.4);
      background: rgba(212, 176, 104, 0.08);
      border-radius: 3px;
      margin-bottom: 14px;
    }
    h1 {
      font-family: 'Cinzel', Georgia, serif;
      font-size: clamp(2rem, 5vw, 3.4rem);
      font-weight: 800;
      letter-spacing: 0.06em;
      color: #fff;
      text-shadow: 0 4px 24px var(--crimson-glow);
    }
    .meta {
      margin-top: 10px;
      color: var(--muted);
      font-size: 0.95rem;
    }
    .nav-bar {
      position: sticky;
      top: 0;
      z-index: 50;
      background: rgba(11, 14, 20, 0.92);
      backdrop-filter: blur(10px);
      border-bottom: 1px solid var(--border);
      padding: 12px 20px;
    }
    .nav-inner {
      max-width: 1120px;
      margin: 0 auto;
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      align-items: center;
      justify-content: space-between;
    }
    .nav-links { display: flex; flex-wrap: wrap; gap: 8px; }
    .nav-links a {
      color: var(--text);
      text-decoration: none;
      font-size: 0.88rem;
      font-weight: 600;
      padding: 6px 14px;
      border-radius: 4px;
      background: var(--bg-card);
      border: 1px solid var(--border);
      transition: all .15s ease;
    }
    .nav-links a:hover { border-color: var(--crimson); color: #fff; }
    .search-box {
      background: var(--bg-card);
      border: 1px solid var(--border);
      color: var(--text);
      padding: 7px 12px;
      border-radius: 4px;
      font-size: 0.9rem;
      min-width: 220px;
    }
    .search-box:focus { outline: none; border-color: var(--gold); }
    .container {
      max-width: 1120px;
      margin: 0 auto;
      padding: 36px 20px 80px;
    }
    .section-title {
      font-family: 'Cinzel', Georgia, serif;
      font-size: 1.65rem;
      font-weight: 700;
      color: var(--gold);
      border-bottom: 2px solid var(--crimson);
      padding-bottom: 8px;
      margin: 42px 0 22px;
      letter-spacing: 0.04em;
    }
    .section-title:first-child { margin-top: 0; }
    .card {
      background: var(--bg-card);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 20px 24px;
      margin-bottom: 16px;
    }
    .card-header {
      display: flex;
      align-items: center;
      gap: 16px;
      margin-bottom: 14px;
      padding-bottom: 12px;
      border-bottom: 1px solid rgba(255,255,255,0.06);
    }
    .hero-img {
      width: 84px;
      height: 47px;
      object-fit: cover;
      border-radius: 4px;
      border: 1px solid var(--border);
      background: #090b10;
    }
    .item-img {
      width: 52px;
      height: 38px;
      object-fit: cover;
      border-radius: 4px;
      border: 1px solid var(--border);
      background: #090b10;
    }
    .card-name {
      font-size: 1.2rem;
      font-weight: 700;
      color: #fff;
    }
    .sub-block { margin-top: 14px; }
    .sub-title {
      font-size: 0.95rem;
      font-weight: 700;
      color: var(--gold);
      margin-bottom: 6px;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .ab-img {
      width: 26px;
      height: 26px;
      border-radius: 3px;
      border: 1px solid var(--border);
    }
    ul.notes { list-style: none; padding-left: 0; }
    ul.notes li {
      position: relative;
      padding-left: 16px;
      margin-bottom: 6px;
      color: var(--text);
      font-size: 0.95rem;
    }
    ul.notes li::before {
      content: "•";
      position: absolute;
      left: 0;
      color: var(--crimson);
      font-weight: 700;
    }
    ul.notes li.indent-2 { margin-left: 20px; color: var(--muted); }
    ul.notes li.indent-3 { margin-left: 38px; color: var(--muted); }
    footer {
      text-align: center;
      color: var(--muted);
      font-size: 0.85rem;
      padding: 28px 20px;
      border-top: 1px solid var(--border);
    }
    footer a { color: var(--gold); text-decoration: none; }
  </style>
</head>
<body>
  <header class="hero-banner">
    <div class="badge">{{ patch_badge }}</div>
    <h1>ПАТЧ {{ patch_name }}</h1>
    <div class="meta">Дата выхода: {{ patch_date }} · Перевод на русский язык</div>
  </header>

  <nav class="nav-bar">
    <div class="nav-inner">
      <div class="nav-links">
        {% if general_notes %}<a href="#general">Общее</a>{% endif %}
        {% if items %}<a href="#items">Предметы ({{ items|length }})</a>{% endif %}
        {% if neutral_items %}<a href="#neutrals">Нейтральные ({{ neutral_items|length }})</a>{% endif %}
        {% if heroes %}<a href="#heroes">Герои ({{ heroes|length }})</a>{% endif %}
      </div>
      <input id="filterInput" class="search-box" type="search" placeholder="Поиск героя или предмета..." />
    </div>
  </nav>

  <main class="container">
    {% if general_notes %}
    <h2 id="general" class="section-title">Общие изменения</h2>
    {% for g in general_notes %}
    <div class="card filterable" data-name="{{ g.title|lower }}">
      {% if g.title %}<div class="card-name" style="margin-bottom:10px;">{{ g.title }}</div>{% endif %}
      <ul class="notes">
        {% for n in g.notes %}
        <li class="indent-{{ n.indent }}">{{ n.text }}</li>
        {% endfor %}
      </ul>
    </div>
    {% endfor %}
    {% endif %}

    {% if items %}
    <h2 id="items" class="section-title">Предметы</h2>
    {% for item in items %}
    <div class="card filterable" data-name="{{ item.name|lower }}">
      <div class="card-header">
        <img class="item-img" src="{{ item.image_url }}" alt="" onerror="this.style.display='none'">
        <div class="card-name">{{ item.name }}</div>
      </div>
      <ul class="notes">
        {% for n in item.notes %}
        <li class="indent-{{ n.indent }}">{{ n.text }}</li>
        {% endfor %}
      </ul>
    </div>
    {% endfor %}
    {% endif %}

    {% if neutral_items %}
    <h2 id="neutrals" class="section-title">Нейтральные предметы</h2>
    {% for item in neutral_items %}
    <div class="card filterable" data-name="{{ item.name|lower }}">
      <div class="card-header">
        <img class="item-img" src="{{ item.image_url }}" alt="" onerror="this.style.display='none'">
        <div class="card-name">{{ item.name }}</div>
      </div>
      <ul class="notes">
        {% for n in item.notes %}
        <li class="indent-{{ n.indent }}">{{ n.text }}</li>
        {% endfor %}
      </ul>
    </div>
    {% endfor %}
    {% endif %}

    {% if heroes %}
    <h2 id="heroes" class="section-title">Герои</h2>
    {% for hero in heroes %}
    <div class="card filterable" data-name="{{ hero.name|lower }}">
      <div class="card-header">
        <img class="hero-img" src="{{ hero.image_url }}" alt="" onerror="this.style.display='none'">
        <div class="card-name">{{ hero.name }}</div>
      </div>
      {% if hero.hero_notes %}
      <ul class="notes">
        {% for n in hero.hero_notes %}
        <li class="indent-{{ n.indent }}">{{ n.text }}</li>
        {% endfor %}
      </ul>
      {% endif %}
      {% for ab in hero.abilities %}
      <div class="sub-block">
        <div class="sub-title">
          <img class="ab-img" src="{{ ab.image_url }}" alt="" onerror="this.style.display='none'">
          <span>{{ ab.name }}</span>
        </div>
        <ul class="notes">
          {% for n in ab.notes %}
          <li class="indent-{{ n.indent }}">{{ n.text }}</li>
          {% endfor %}
        </ul>
      </div>
      {% endfor %}
      {% if hero.talent_notes %}
      <div class="sub-block">
        <div class="sub-title">Таланты</div>
        <ul class="notes">
          {% for n in hero.talent_notes %}
          <li class="indent-{{ n.indent }}">{{ n.text }}</li>
          {% endfor %}
        </ul>
      </div>
      {% endif %}
    </div>
    {% endfor %}
    {% endif %}
  </main>

  <footer>
    Сгенерировано автоматически · Оригинал: <a href="https://www.dota2.com/patches/{{ patch_number }}" target="_blank">dota2.com/patches/{{ patch_number }}</a>
  </footer>

  <script>
    const input = document.getElementById('filterInput');
    if (input) {
      input.addEventListener('input', () => {
        const q = input.value.trim().toLowerCase();
        document.querySelectorAll('.filterable').forEach(el => {
          const name = el.getAttribute('data-name') || '';
          el.style.display = (!q || name.includes(q)) ? '' : 'none';
        });
      });
    }
  </script>
</body>
</html>
"""

NEWS_TEMPLATE = """<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{{ title_ru }} — Dota 2</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Cinzel:wght@600;800&family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
  <style>
    :root {
      --bg: #0b0e14;
      --bg-card: #131822;
      --border: #252d3d;
      --crimson: #e63926;
      --gold: #d4b068;
      --text: #e3e7ef;
      --muted: #939eb3;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      background: radial-gradient(circle at top center, #201218 0%, var(--bg) 560px);
      color: var(--text);
      font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
      line-height: 1.75;
    }
    .hero {
      padding: 64px 20px 44px;
      text-align: center;
      border-bottom: 1px solid var(--border);
      background: linear-gradient(180deg, rgba(230,57,38,0.16) 0%, rgba(11,14,20,0.95) 100%);
    }
    .badge {
      display: inline-block;
      padding: 4px 12px;
      font-size: 12px;
      font-weight: 700;
      letter-spacing: 0.14em;
      text-transform: uppercase;
      color: var(--gold);
      border: 1px solid rgba(212,176,104,0.45);
      border-radius: 3px;
      margin-bottom: 16px;
    }
    h1 {
      font-family: 'Cinzel', Georgia, serif;
      font-size: clamp(1.9rem, 4.5vw, 3.1rem);
      font-weight: 800;
      color: #fff;
      max-width: 900px;
      margin: 0 auto;
    }
    .subtitle {
      margin: 14px auto 0;
      max-width: 720px;
      color: var(--muted);
      font-size: 1.05rem;
    }
    .article {
      max-width: 860px;
      margin: 40px auto 80px;
      padding: 32px 36px;
      background: var(--bg-card);
      border: 1px solid var(--border);
      border-radius: 8px;
    }
    .article h3 {
      font-family: 'Cinzel', Georgia, serif;
      color: var(--gold);
      margin: 26px 0 10px;
      font-size: 1.35rem;
    }
    .article p { margin-bottom: 14px; }
    .article ul { margin: 12px 0 18px 22px; }
    .article li { margin-bottom: 6px; }
    .article a { color: var(--gold); }
    footer {
      text-align: center;
      color: var(--muted);
      font-size: 0.85rem;
      padding: 28px 20px;
      border-top: 1px solid var(--border);
    }
    footer a { color: var(--gold); text-decoration: none; }
  </style>
</head>
<body>
  <header class="hero">
    <div class="badge">Событие / Новость Dota 2</div>
    <h1>{{ title_ru }}</h1>
    {% if subtitle_ru %}<p class="subtitle">{{ subtitle_ru }}</p>{% endif %}
    <p class="subtitle" style="font-size:0.88rem; margin-top:8px;">{{ date_str }}</p>
  </header>
  <article class="article">
    {{ body_html_ru | safe }}
  </article>
  <footer>
    Источник: <a href="{{ source_url }}" target="_blank">{{ source_url }}</a>
  </footer>
</body>
</html>
"""


class HtmlRenderer:
    """Renders Dota 2 patches and news events into standalone Russian HTML files."""

    def __init__(self, output_dir: Path, assets: DotaAssets) -> None:
        self.output_dir = output_dir
        self.env = Environment(loader=BaseLoader(), autoescape=True)
        self.assets = assets

    @staticmethod
    def _format_notes(notes_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "indent": min(max(int(n.get("indent_level", 1)), 1), 3),
                "text": str(n.get("note", "")),
            }
            for n in notes_list
            if n.get("note")
        ]

    def render_patch(self, patch_data: dict[str, Any]) -> Path:
        patch_number = str(patch_data.get("patch_number", "unknown"))
        patch_name = str(patch_data.get("patch_name", patch_number))
        ts = int(patch_data.get("patch_timestamp", 0))
        patch_date = (
            datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%d.%m.%Y")
            if ts
            else datetime.now().strftime("%d.%m.%Y")
        )

        general_notes = [
            {
                "title": str(g.get("title", "")),
                "notes": self._format_notes(g.get("generic", [])),
            }
            for g in patch_data.get("general_notes", [])
        ]

        items = []
        for it in patch_data.get("items", []):
            meta = self.assets.get_item(int(it.get("ability_id", 0)))
            items.append(
                {
                    "name": meta.name_ru,
                    "image_url": meta.image_url,
                    "notes": self._format_notes(it.get("ability_notes", [])),
                }
            )

        neutral_items = []
        for it in patch_data.get("neutral_items", []):
            meta = self.assets.get_item(int(it.get("ability_id", 0)))
            neutral_items.append(
                {
                    "name": meta.name_ru,
                    "image_url": meta.image_url,
                    "notes": self._format_notes(it.get("ability_notes", [])),
                }
            )

        heroes = []
        for h in patch_data.get("heroes", []):
            hero_meta = self.assets.get_hero(int(h.get("hero_id", 0)))
            abilities = []
            for ab in h.get("abilities", []):
                ab_meta = self.assets.get_ability(int(ab.get("ability_id", 0)))
                abilities.append(
                    {
                        "name": ab_meta.name_ru,
                        "image_url": ab_meta.image_url,
                        "notes": self._format_notes(ab.get("ability_notes", [])),
                    }
                )
            raw_hero_notes = self._format_notes(h.get("hero_notes", []))
            hero_name_norm = hero_meta.name_ru.strip().lower()
            if raw_hero_notes and raw_hero_notes[0]["text"].strip().lower() == hero_name_norm:
                raw_hero_notes = raw_hero_notes[1:]
            heroes.append(
                {
                    "name": hero_meta.name_ru,
                    "image_url": hero_meta.image_url,
                    "hero_notes": raw_hero_notes,
                    "talent_notes": self._format_notes(h.get("talent_notes", [])),
                    "abilities": abilities,
                }
            )

        file_tag, _, badge_ru = classify_patch_kind(patch_number, len(heroes))
        template = self.env.from_string(PATCH_TEMPLATE)
        html = template.render(
            patch_number=patch_number,
            patch_name=patch_name,
            patch_date=patch_date,
            patch_badge=badge_ru,
            general_notes=general_notes,
            items=items,
            neutral_items=neutral_items,
            heroes=heroes,
        )

        target_dir = self.output_dir / "patches"
        target_dir.mkdir(parents=True, exist_ok=True)
        safe_ver = re.sub(r"[^a-zA-Z0-9._-]+", "_", patch_number).strip("_")[:24] or "patch"
        out_path = target_dir / f"patch_{safe_ver}_{file_tag}_ru.html"
        out_path.write_text(html, encoding="utf-8")
        return out_path

    def render_news(
        self,
        gid: str,
        title_ru: str,
        subtitle_ru: str,
        body_html_ru: str,
        source_url: str,
        timestamp: int = 0,
        slug_hint: str = "",
    ) -> Path:
        date_str = (
            datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%d.%m.%Y")
            if timestamp
            else datetime.now().strftime("%d.%m.%Y")
        )
        safe_url = source_url if source_url.strip().lower().startswith(("http://", "https://")) else "https://www.dota2.com/news"
        template = self.env.from_string(NEWS_TEMPLATE)
        html = template.render(
            title_ru=title_ru,
            subtitle_ru=subtitle_ru,
            body_html_ru=sanitize_news_html(body_html_ru),
            source_url=safe_url,
            date_str=date_str,
        )
        target_dir = self.output_dir / "news"
        target_dir.mkdir(parents=True, exist_ok=True)
        safe_gid = re.sub(r"[^a-zA-Z0-9_-]+", "", str(gid))[-6:] or "0"
        slug = slugify_filename(slug_hint or title_ru, fallback=f"news_{safe_gid}", max_len=42)
        out_path = target_dir / f"{slug}_{safe_gid}_ru.html"
        out_path.write_text(html, encoding="utf-8")
        return out_path
