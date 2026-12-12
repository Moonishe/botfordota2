import asyncio
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import html
from html.parser import HTMLParser
import json
import logging
import re
import time
from typing import Any, Awaitable, Callable, Literal

import aiohttp

from bot.config import LLMRoute, Settings

logger = logging.getLogger(__name__)

ALLOWED_HTML_TAGS = {"p", "h3", "ul", "li", "strong", "em", "a", "br"}


class _SafeHTMLSanitizer(HTMLParser):
    """Allowlist HTML sanitizer for LLM-generated news body."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l in {"script", "style", "iframe", "object", "embed"}:
            self._skip_depth += 1
            return
        if self._skip_depth or tag_l not in ALLOWED_HTML_TAGS:
            return
        if tag_l == "a":
            href = ""
            for k, v in attrs:
                if k.lower() == "href" and v and v.strip().lower().startswith(("http://", "https://")):
                    href = html.escape(v.strip(), quote=True)
                    break
            if href:
                self.parts.append(f'<a href="{href}" target="_blank" rel="noopener noreferrer">')
            else:
                self.parts.append("<a>")
        else:
            self.parts.append(f"<{tag_l}>")

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in {"script", "style", "iframe", "object", "embed"}:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth or tag_l not in ALLOWED_HTML_TAGS or tag_l == "br":
            return
        self.parts.append(f"</{tag_l}>")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(html.escape(data))

    def handle_entityref(self, name: str) -> None:
        if not self._skip_depth:
            self.parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if not self._skip_depth:
            self.parts.append(f"&#{name};")


def sanitize_news_html(raw_html: str) -> str:
    sanitizer = _SafeHTMLSanitizer()
    sanitizer.feed(raw_html)
    sanitizer.close()
    return "".join(sanitizer.parts)

SYSTEM_PROMPT_PATCH = (
    "Ты профессиональный переводчик патчноутов Dota 2 для русскоязычного комьюнити (уровня Liquipedia / Cybersport.ru). "
    "Правила перевода:\n"
    "1. НЕ переводи на русский названия предметов (оставляй Blink Dagger, Black King Bar, Aghanim's Scepter, "
    "Aghanim's Shard, Force Staff, Glimmer Cape, Manta Style, Refresher Orb, Satanic, Daedalus, Radiance, "
    "Eul's Scepter, Scythe of Vyse, Hand of Midas, Lotus Orb, Linken's Sphere и т.д. строго на английском).\n"
    "2. НЕ переводи на русский имена героев (Anti-Mage, Shadow Fiend, Queen of Pain, Crystal Maiden и т.д.) "
    "и названия способностей, если они являются именами собственными — пиши как принято в СНГ-комьюнити.\n"
    "3. Используй естественные термины и англицизмы Dota 2 без дословного машинного перевода: "
    "Armor -> броня, Movement Speed -> скорость передвижения, Cooldown -> перезарядка, "
    "Mana Cost -> расход маны (манакост), Cast Range -> дальность применения, "
    "Attack Speed -> скорость атаки, Base Attack Time -> базовое время атаки (BAT), "
    "Lifesteal -> вампиризм (лайфстил), Spell Amplification -> усиление заклинаний, "
    "Creep -> крип, Neutral Creep -> нейтральный крип, Facet -> аспект, Innate -> врождённая способность.\n"
    "4. Сохраняй все числа, проценты, секунды, формулы (например 10/20/30/40) и знаки без изменений.\n"
    "5. Отвечай СТРОГО валидным JSON-массивом строк той же длины и в том же порядке, "
    "без markdown-обёрток и лишних комментариев."
)

SYSTEM_PROMPT_NEWS = (
    "Ты профессиональный переводчик официальных новостей и ивентов Dota 2 для русскоязычного комьюнити. "
    "Переведи заголовок и текст обновления/ивента на живой, атмосферный русский язык в стиле официального сайта dota2.com. "
    "НЕ переводи дословно названия предметов, героев и устоявшиеся игровые термины/англицизмы Dota 2 (оставляй их в привычном для игроков виде). "
    "Удали или аккуратно преобразуй Steam BBCode теги ([b], [h1], [url=...], [list], [*] и т.д.) в чистый HTML "
    "(используй только теги <p>, <h3>, <ul>, <li>, <strong>, <em>, <a href=\"...\">). "
    "Верни СТРОГО валидный JSON-объект с ключами: "
    "\"title_ru\" (строка), \"subtitle_ru\" (короткий подзаголовок-анонс 1 предложение), "
    "\"summary_ru\" (краткая выжимка для Telegram 2-4 предложения), \"body_html_ru\" (переведённый HTML)."
)


SYSTEM_PROMPT_CLIENT_UPDATES = (
    "Ты аналитик датамайнинга Dota 2 для Telegram-канала. На вход — пачка git-коммитов из репозиториев, "
    "отслеживающих клиент/веб Dota 2 (заголовок коммита, причина важности, сводка диффа, имена файлов).\n"
    "Объясни ГЛАВНУЮ СУТЬ обновления: что реально произошло (новый герой, способность, предмет, акт/ивент, "
    "новость, обновление билда клиента и какие области затронуты).\n"
    "Правила:\n"
    "1. От 2 до 5 коротких пунктов на русском, каждый до 160 символов. Без воды, без повторов, без ссылок, "
    "без хэштегов, без эмодзи, без HTML/markdown.\n"
    "2. Названия героев, способностей, предметов и ивентов оставляй на английском (Bex, bex_engorge, Blink Dagger).\n"
    "3. Не выдумывай то, чего нет во входных данных. Если суть неясна — честно опиши, какие области файлов затронуты.\n"
    "4. Верни СТРОГО валидный JSON-объект: {\"bullets\": [\"пункт 1\", \"пункт 2\", ...]}"
)

_CLIENT_AREA_MARKERS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("act", "event", "battlepass", "battle_pass", "season", "crownfall", "compendium"), "акты/ивенты"),
    (("hero",), "герои"),
    (("abilit", "spell"), "способности"),
    (("item",), "предметы"),
    (("cosmetic", "econ", "wearable"), "косметика"),
    (("map", "terrain"), "карта"),
    (("localization", "resource/", "_english", "strings"), "локализация/тексты"),
    (("panorama", "/ui", "layout", "styles"), "интерфейс"),
)


def _clean_bullet(text: str) -> str:
    return re.sub(r"^[\s•\-\*\u2022\d\.\)]+", "", str(text)).strip()


def build_client_updates_fallback_ru(changes: list[Any]) -> str:
    """Deterministic Russian 2-5 bullet summary of RepoChange items (used when LLM is unavailable)."""
    bullets: list[str] = []
    all_files: list[str] = []
    for ch in changes:
        all_files.extend(str(f).lower() for f in (getattr(ch, "file_names", None) or []))

    # New hero / ability detection from file stems such as bex.json + bex_engorge.json
    stems: list[str] = []
    for fn in all_files:
        base = fn.rsplit("/", 1)[-1]
        if base.endswith(".json") or base.endswith(".txt") or base.endswith(".vdata"):
            stem = base.rsplit(".", 1)[0]
            if re.fullmatch(r"[a-z][a-z0-9_]*", stem) and "_history_" not in stem:
                stems.append(stem)
    hero_like = [s for s in dict.fromkeys(stems) if "_" not in s and any(o.startswith(s + "_") for o in stems)]
    for hero in hero_like[:2]:
        abilities = [s for s in dict.fromkeys(stems) if s.startswith(hero + "_")][:3]
        bullets.append(
            f"Добавлены файлы героя {hero.capitalize()}"
            + (f" и способностей: {', '.join(abilities)}" if abilities else "")
        )

    for ch in changes:
        if len(bullets) >= 5:
            break
        repo = str(getattr(ch, "repo", "") or "")
        msg = str(getattr(ch, "message", "") or "").strip().splitlines()[0] if getattr(ch, "message", "") else ""
        files_count = int(getattr(ch, "files_changed", 0) or len(getattr(ch, "file_names", None) or []))
        reason = str(getattr(ch, "major_reason", "") or "")
        build = re.match(r"^\s*(\d{3,6})\b", msg)
        msg_l = msg.lower()
        names_l = [str(f).lower() for f in (getattr(ch, "file_names", None) or [])]
        if "dota2_news" in msg_l or any("dota2_news" in f for f in names_l) or "новост" in reason.lower():
            bullets.append("Опубликована новая официальная новость/анонс Dota 2")
        elif build:
            where = "клиент" if "client" in repo.lower() else "веб-данные"
            bullets.append(
                f"Обновлён {where} Dota 2 до билда {build.group(1)}"
                + (f": изменено файлов — {files_count}" if files_count else "")
            )
        elif reason:
            bullets.append(reason.rstrip("."))
        diff = str(getattr(ch, "diff_summary", "") or "")
        if diff and len(bullets) < 5 and "→" in diff:
            bullets.append(f"Изменения: {diff[:150]}")

    areas: list[str] = []
    for markers, label in _CLIENT_AREA_MARKERS:
        if any(any(m in fn for m in markers) for fn in all_files):
            areas.append(label)
    if areas and len(bullets) < 5:
        bullets.append("Затронуты файлы: " + ", ".join(areas[:5]))

    deduped = list(dict.fromkeys(b for b in bullets if b))[:5]
    if not deduped:
        deduped = [f"Обновление файлов Dota 2 ({len(changes)} коммит(ов)) без явных игровых изменений"]
    return "\n".join(f"• {b}" for b in deduped)


# ---------------------------------------------------------------------------
# LLM Editorial Brain
# ---------------------------------------------------------------------------

EditorialAction = Literal["ignore", "minor_digest", "major_update"]
EDITORIAL_ACTIONS: tuple[str, ...] = ("ignore", "minor_digest", "major_update")


@dataclass
class EditorialDecision:
    """What the bot should do with a batch of fresh events (GitHub commits + DataVPK posts)."""

    action: EditorialAction
    should_pin: bool
    headline: str  # Russian CAPS title, "" when action == "ignore"
    bullets: list[str] = field(default_factory=list)  # 2-6 Russian bullets, [] when action == "ignore"
    topic_key: str = ""  # short ascii slug, e.g. "hero_bex", "act_2_cosmic_chaos", "minor_fixes_dec12"
    reason: str = ""  # why the brain chose this action
    route_used: str = ""  # "provider/model" of the LLM route, or "fallback"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


SYSTEM_PROMPT_EDITORIAL_BRAIN = (
    "Ты — строгий шеф-редактор топового русскоязычного Telegram-канала про Dota 2. "
    "Твоя репутация держится на том, что канал НЕ спамит: подписчики получают уведомление и закреп "
    "только тогда, когда произошло что-то действительно важное для игроков.\n\n"
    "НА ВХОД ты получаешь:\n"
    "• пачку свежих событий из разных источников: git-коммиты датамайн-репозиториев "
    "(github:muk-as/DOTA2_CLIENT — файлы клиента, github:muk-as/DOTA2_WEB — веб-данные/новости dota2.com) "
    "и посты датамайн-каналов (telegram:DataVPK, telegram:DataVPKchanges — разбор VPK, утечки, изменения файлов);\n"
    "• список недавно опубликованных постов канала (topic_key, заголовок, выжимка).\n"
    "Поле is_major_hint — это лишь грубая эвристика монитора (часто срабатывает просто на большое число файлов). "
    "Не доверяй ей вслепую: решай по СОДЕРЖАНИЮ.\n\n"
    "СНАЧАЛА ПОДУМАЙ: что реально изменилось для игрока? Есть ли тут геймплей, контент, ивент — или это техника? "
    "Не публиковалось ли это уже? Затем выбери РОВНО ОДНО действие:\n\n"
    "1) \"ignore\" — не публиковать вообще. Сюда идёт:\n"
    "   - рутинный bump номера билда/версии (ClientVersion, PatchVersion, steam.inf, buildid, timeupdated) без игрового контента;\n"
    "   - правки локализации/переводов (_russian, _schinese, tokens, resource/localization) без нового контента;\n"
    "   - дампы бинарников и символов, сигнатуры, манифесты, депоты, staging/телеметрия, CI и прочий технический шум;\n"
    "   - всё, что уже есть в списке недавних постов (тот же герой/ивент/патч/утечка) и не несёт НОВОЙ информации, "
    "даже если пришло из другого источника (например, DOTA2_WEB и DataVPK сообщили одно и то же с разницей в 5 минут).\n\n"
    "2) \"minor_digest\" — тихо положить в периодический дайджест, без отдельного уведомления и без закрепа:\n"
    "   - мелкие реальные фиксы, правки тултипов/описаний/строк, мелкая косметика;\n"
    "   - небольшие датамайн-находки и намёки, которые пока не тянут на громкую новость.\n\n"
    "3) \"major_update\" — ТОЛЬКО по-настоящему крупная новость для игроков:\n"
    "   - новый герой; новая способность или реворк героя/способности; новый предмет;\n"
    "   - новый Акт/Ивент/Battle Pass/Compendium/Arcana/Persona;\n"
    "   - настоящий геймплейный/балансный патч (изменения цифр героев, предметов, карты);\n"
    "   - крупная VPK-утечка от DataVPK / DataVPKchanges;\n"
    "   - официальная новость/анонс на dota2.com с реальным содержанием.\n"
    "   Если сомневаешься между minor_digest и major_update — выбирай minor_digest.\n\n"
    "ЗАКРЕП (should_pin): true ТОЛЬКО для действительно крупных вех — новый герой, новый Акт/Ивент, "
    "геймплейный патч, огромная утечка. Для обычного обновления клиента, мелочей, ignore и minor_digest — всегда false. "
    "Если тема уже публиковалась (тот же topic_key в недавних постах), а сейчас пришли лишь подробности — should_pin=false.\n\n"
    "КАК ПИСАТЬ:\n"
    "• Объедини ВСЕ связанные события из GitHub, DataVPK и DataVPKchanges в ОДНУ цельную историю. "
    "Одинаковые факты из разных источников — один пункт, без повторов.\n"
    "• headline — броский заголовок на русском ЗАГЛАВНЫМИ БУКВАМИ, до 90 символов, без эмодзи "
    "(например: \"НОВЫЙ ГЕРОЙ BEX: ПЕРВЫЕ ДЕТАЛИ ИЗ ФАЙЛОВ ИГРЫ\"). Для ignore — пустая строка.\n"
    "• bullets — от 2 до 6 коротких ёмких пунктов на русском (каждый до 200 символов): что именно изменилось "
    "для игроков и что это значит. Для ignore — пустой массив.\n"
    "• Названия героев, способностей, предметов, ивентов и косметики оставляй НА АНГЛИЙСКОМ "
    "(Bex, Engorge, Blink Dagger, Aghanim's Shard, Crownfall).\n"
    "• ЗАПРЕЩЕНО: сырые сообщения коммитов, фразы вроде \"изменено 3 файла\" / \"564 files\", хэши, пути к файлам, "
    "ссылки, хэштеги, эмодзи, HTML и markdown внутри строк. Пиши смысл, а не техническую телеметрию.\n"
    "• НЕ выдумывай ничего, чего нет во входных данных. Если данные — только намёк, так и скажи (\"в файлах найдены упоминания...\").\n\n"
    "topic_key — короткий латинский slug в нижнем регистре через подчёркивание, описывающий тему: "
    "\"hero_bex\", \"act_2_cosmic_chaos\", \"patch_7_40b\", \"arcana_pudge\", \"minor_fixes_dec12\". "
    "Если это продолжение темы из недавних постов — используй ТОТ ЖЕ topic_key.\n"
    "reason — 1 короткое предложение на русском: почему выбрано именно это действие.\n\n"
    "Ответ — СТРОГО валидный JSON-объект без markdown-обёрток и комментариев:\n"
    "{\"action\": \"ignore\" | \"minor_digest\" | \"major_update\", \"should_pin\": true | false, "
    "\"headline\": \"...\", \"bullets\": [\"...\", \"...\"], \"topic_key\": \"...\", \"reason\": \"...\"}"
)

_MONTH_ABBR = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")

_LOCALIZATION_LANGS = (
    "english", "russian", "schinese", "tchinese", "japanese", "koreana", "korean", "thai", "spanish",
    "latam", "brazilian", "portuguese", "german", "french", "italian", "polish", "czech", "danish",
    "dutch", "finnish", "greek", "hungarian", "norwegian", "romanian", "swedish", "turkish",
    "ukrainian", "bulgarian", "vietnamese", "indonesian", "arabic",
)

# A text segment matching any of these is pure technical noise (no player-facing content).
_NOISE_SEGMENT_RE = re.compile(
    r"(?:"
    r"\b(?:client|server|patch|product|source|app)?version(?:date|time)?\b"
    r"|\bbuild\s*id\b|\bbuildid\b|\bsourcerevision\b|\btimeupdated\b|\bchangenumber\b"
    r"|steam\.inf|\bmanifest\b|\bdepots?\b|\bappid\b"
    r"|\blocali[sz]ation\b|\blocali[sz]e\b|\btranslations?\b|\btokens?\b|локализац|перевод"
    r"|_(?:" + "|".join(_LOCALIZATION_LANGS) + r")\.(?:txt|json)\b"
    r"|\.(?:pdb|so|dll|dylib|exe|sym|signatures?|bin|dmp|map\.bin|rabin\.txt|radata\.txt)\b|_history_|\bsymbols?\b|\bsignatures?\b"
    r"|\b(?:570\s*-\s*dota\s*2|373310\s*-\s*dota\s*2\s*server)\b"
    r"|\btelemetry\b|\bstaging\b|\bsentry\b|\bcrash\s*report"
    r"|^(?:steam_api|dota2_heroes|dota2_news|dota2_web|dota2_abilities|steam_app_info)/?$"
    r"|\b\d+\s*files?\b|\bfiles?\s*changed\b|файл\w*\s*[:—-]?\s*\d+|\d+\s*файл"
    r")",
    re.IGNORECASE,
)
_URL_TAG_RE = re.compile(r"https?://\S+|\bt\.me/\S+|(?<!\w)#\w+", re.IGNORECASE)
_NUMERIC_ONLY_RE = re.compile(r"^[\d\s.,:;#№()+\-→>=]*$")
_VERSION_ARROW_RE = re.compile(r"^[\w./\- ]*:?\s*[\dv][\w.]*\s*(?:→|->)\s*[\dv][\w.]*$", re.IGNORECASE)
_GENERIC_MAJOR_REASON_RE = re.compile(r"(крупное обновление\s*\(\d+|обновление билда|\bbuild\b)", re.IGNORECASE)


def _event_str(event: dict[str, Any], key: str) -> str:
    value = event.get(key)
    return str(value).strip() if value is not None else ""


def _event_segments(event: dict[str, Any]) -> list[str]:
    raw = "\n".join(
        [_event_str(event, "title"), _event_str(event, "text")]
        + [str(f) for f in (event.get("file_names") or [])]
    )
    segments: list[str] = []
    for line in raw.splitlines():
        tag = re.match(r"^\s*\[([^\]]*)\]\s*", line)
        if tag:
            if _is_noise_segment(tag.group(1).strip()):
                continue  # whole snippet line belongs to a noise file (steam.inf, *_russian.txt, ...)
            line = line[tag.end():]
        for part in re.split(r";\s+|\s+\|\s+", line):
            seg = _URL_TAG_RE.sub("", part)  # links/hashtags are neither content nor noise
            seg = re.sub(r"\(\s*(?:\+|~)?\s*(?:ещё\s*)?\d+[^)]*\)", "", seg)  # drop "(+12 строк)" / "(~3 изм.)"
            seg = seg.strip().lstrip("+-•* ").strip()
            if seg:
                segments.append(seg)
    return segments


def _is_noise_segment(seg: str) -> bool:
    if len(seg) < 3 or _NUMERIC_ONLY_RE.match(seg) or _VERSION_ARROW_RE.match(seg):
        return True
    return bool(_NOISE_SEGMENT_RE.search(seg))


def _is_noise_only_event(event: dict[str, Any]) -> bool:
    """True if every piece of the event (title, text, files) is routine version/localization/binary noise."""
    return all(_is_noise_segment(s) for s in _event_segments(event))


def _is_strong_major_event(event: dict[str, Any]) -> bool:
    """is_major_hint is honoured unless the hint is a generic size/build reason over pure-noise content."""
    if not bool(event.get("is_major_hint")):
        return False
    if _is_noise_only_event(event) and (
        not _event_str(event, "hint_reason") or _GENERIC_MAJOR_REASON_RE.search(_event_str(event, "hint_reason"))
    ):
        return False
    return True


def _source_label(source: str) -> str:
    tail = source.split(":", 1)[-1]
    return tail.rsplit("/", 1)[-1] or source


def _slugify(value: str, max_len: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    return slug[:max_len].strip("_")


def _date_suffix(now: datetime | None) -> str:
    dt = now or datetime.now(timezone.utc)
    return f"{_MONTH_ABBR[dt.month - 1]}{dt.day}"


def _clean_editorial_line(text: str, max_len: int = 200) -> str:
    line = re.sub(r"https?://\S+|\bt\.me/\S+", "", str(text))
    line = re.sub(r"(?<!\w)#\w+", "", line)
    line = re.sub(r"\s*\|\s*\d+\s*files?\b", "", line, flags=re.IGNORECASE)
    line = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]", "", line)
    line = re.sub(r"\*\*|__|``|`", "", line)
    line = re.sub(r"\s+", " ", line)
    line = re.sub(r"^\s*(?:[•\-\*\u2022–—]+\s*|\d{1,2}[\.\)]\s+)+", "", line).strip(" |-—:")
    if len(line) > max_len:
        line = line[: max_len - 1].rstrip() + "…"
    return line


def _has_new_hero_evidence(event: dict[str, Any]) -> bool:
    """Return True only when an event carries explicit new-hero evidence (hint_reason or added status)."""
    hint_reason = _event_str(event, "hint_reason")
    if re.search(r"(?:нов\w*\s+геро\w*|new\s+hero)", hint_reason, re.IGNORECASE):
        return True
    if str(event.get("status", "")).strip().lower() == "added":
        return True
    files = event.get("files")
    if isinstance(files, list):
        for f in files:
            if isinstance(f, dict) and str(f.get("status", "")).strip().lower() == "added":
                fn = str(f.get("filename", "")).lower()
                if "hero" in fn:
                    return True
    return False


def _detect_major_topic(events: list[dict[str, Any]]) -> tuple[str, str]:
    """Return (topic_key, headline) for a deterministic major update."""
    blob = "\n".join(
        " ".join([_event_str(e, "hint_reason"), _event_str(e, "title"), _event_str(e, "text")]
                 + [str(f) for f in (e.get("file_names") or [])])
        for e in events
    )
    patch = re.search(r"\b(?:patch|патч)\s*(7\.\d{2}[a-z]?)\b", blob, re.IGNORECASE)
    if patch:
        return f"patch_{_slugify(patch.group(1))}", f"DOTA 2: ПАТЧ {patch.group(1)}".upper()

    new_hero_events = [e for e in events if _has_new_hero_evidence(e)]
    if new_hero_events:
        hero_blob = "\n".join(
            " ".join([_event_str(e, "hint_reason"), _event_str(e, "title"), _event_str(e, "text")]
                     + [str(f) for f in (e.get("file_names") or [])])
            for e in new_hero_events
        )
        hero = re.search(r"Нов\w*\s+геро\w*\s*:\s*([A-Za-z][A-Za-z0-9_' -]{1,30})", hero_blob)
        if not hero:
            hero = re.search(r"(?:new\s+hero|новый\s+герой)\s+([A-Z][A-Za-z0-9_'-]{1,30})", hero_blob, re.IGNORECASE)
        if not hero:
            hero = re.search(r"npc_dota_hero_([a-z0-9_]+)", hero_blob, re.IGNORECASE)
        if hero:
            name = hero.group(1).split(",")[0].strip()
            return f"hero_{_slugify(name)}", f"DOTA 2: НОВЫЙ ГЕРОЙ {name.replace('_', ' ')}".upper()

    act = re.search(r"\bact[\s_]?(\d+|[ivx]+)\b", blob, re.IGNORECASE)
    if act:
        return f"act_{act.group(1).lower()}", f"DOTA 2: НОВЫЙ АКТ {act.group(1)}".upper()
    ability = re.search(r"Нов\w*\s+способност\w*\s*:\s*([A-Za-z][A-Za-z0-9_]{1,40})", blob)
    if ability:
        return f"ability_{_slugify(ability.group(1))}", f"DOTA 2: НОВАЯ СПОСОБНОСТЬ {ability.group(1)}".upper()
    if re.search(r"Новая новость|dota2_news|newsentry", blob, re.IGNORECASE):
        return "", "DOTA 2: НОВАЯ ОФИЦИАЛЬНАЯ НОВОСТЬ"
    return "", "КРУПНОЕ ОБНОВЛЕНИЕ DOTA 2"


def _fallback_bullets(events: list[dict[str, Any]]) -> list[str]:
    bullets: list[str] = []
    for ev in events:
        reason = _event_str(ev, "hint_reason")
        if reason and not _GENERIC_MAJOR_REASON_RE.search(reason):
            bullets.append(_clean_editorial_line(reason.rstrip(".")))
        title = _event_str(ev, "title")
        if title and not all(_is_noise_segment(s) for s in re.split(r"\s+\|\s+", title)):
            bullets.append(_clean_editorial_line(title))
        source = _event_str(ev, "source").lower()
        text_lines = [ln for ln in re.split(r"\n|;\s+", _event_str(ev, "text")) if ln.strip()]
        content_lines = [ln for ln in text_lines if not _is_noise_only_event({"text": ln})]
        if content_lines:
            if source.startswith("github:"):
                bullets.append(_clean_editorial_line(f"Изменены данные: {_clean_editorial_line(content_lines[0])}"))
            else:  # datamine Telegram posts: their first lines are already human-written news
                bullets.extend(_clean_editorial_line(ln) for ln in content_lines[:2])
    deduped = [b for b in dict.fromkeys(bullets) if b and len(b) >= 3]
    return deduped[:6]


def build_editorial_fallback_ru(
    events: list[dict[str, Any]],
    recent_posts: list[dict[str, str]] | None = None,
    now: datetime | None = None,
) -> EditorialDecision:
    """Strict deterministic editorial decision used when the LLM is unconfigured or every route fails.

    - pure noise (version bumps, localization, binary/symbol dumps, telemetry) -> "ignore";
    - "major_update" + should_pin=True ONLY when some event carries is_major_hint=True with real content;
    - everything else -> "minor_digest" with should_pin=False.
    """
    suffix = _date_suffix(now)
    if not events:
        return EditorialDecision("ignore", False, "", [], f"noise_{suffix}", "Нет событий для оценки.", "fallback")

    content_events = [e for e in events if not _is_noise_only_event(e) or _is_strong_major_event(e)]
    if not content_events:
        return EditorialDecision(
            action="ignore",
            should_pin=False,
            headline="",
            bullets=[],
            topic_key=f"noise_{suffix}",
            reason="Только технический шум (bump билда/версии, локализация, бинарники) — без игрового контента.",
            route_used="fallback",
        )

    majors = [e for e in content_events if _is_strong_major_event(e)]
    sources = list(dict.fromkeys(_source_label(_event_str(e, "source")) for e in content_events if e.get("source")))

    if majors:
        topic_key, headline = _detect_major_topic(majors)
        topic_key = topic_key or f"major_update_{suffix}"
        recent_keys = {str(p.get("topic_key", "")).strip().lower() for p in (recent_posts or []) if isinstance(p, dict)}
        if topic_key.lower() in recent_keys and not topic_key.startswith("major_update_"):
            return EditorialDecision(
                action="ignore",
                should_pin=False,
                headline="",
                bullets=[],
                topic_key=topic_key,
                reason=f"Тема {topic_key} уже опубликована недавно — дубликат из другого источника.",
                route_used="fallback",
            )
        ordered = majors + [e for e in content_events if e not in majors]
        bullets = _fallback_bullets(ordered)
        if len(bullets) < 2 and sources:
            bullets.append("Источники: " + ", ".join(sources[:4]))
        return EditorialDecision(
            action="major_update",
            should_pin=True,
            headline=headline,
            bullets=bullets[:6] or ["Крупное обновление файлов Dota 2"],
            topic_key=topic_key,
            reason="LLM недоступна; монитор пометил событие как крупное: "
            + "; ".join(dict.fromkeys(_event_str(e, "hint_reason") for e in majors if _event_str(e, "hint_reason")))[:200],
            route_used="fallback",
        )

    bullets = _fallback_bullets(content_events)
    if len(bullets) < 2 and sources:
        bullets.append("Источники: " + ", ".join(sources[:4]))
    return EditorialDecision(
        action="minor_digest",
        should_pin=False,
        headline="МЕЛКИЕ ОБНОВЛЕНИЯ DOTA 2",
        bullets=bullets[:6] or ["Небольшие изменения файлов Dota 2"],
        topic_key=f"minor_fixes_{suffix}",
        reason="LLM недоступна; нет признаков крупного обновления — в тихий дайджест.",
        route_used="fallback",
    )


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "да"}
    if isinstance(value, (int, float)):
        return bool(value)
    return False


def _valid_editorial_payload(p: Any) -> bool:
    if not isinstance(p, dict):
        return False
    action = str(p.get("action", "")).strip().lower()
    if action not in EDITORIAL_ACTIONS:
        return False
    if action == "ignore":
        return True
    bullets = p.get("bullets")
    headline = p.get("headline")
    return (
        isinstance(headline, str)
        and bool(headline.strip())
        and isinstance(bullets, list)
        and any(isinstance(b, str) and _clean_editorial_line(b) for b in bullets)
    )


class LLMTranslator:
    """Async translator with descending multi-provider & multi-model rerouting."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._route_cooldowns: dict[str, float] = {}
        self.last_used_route: str = ""
        self._recent_context: deque[tuple[str, str]] = deque(maxlen=8)

    @property
    def is_configured(self) -> bool:
        return len(self.settings.llm_routes) > 0

    def _route_key(self, route: LLMRoute) -> str:
        return f"{route.provider}/{route.model}"

    def _is_on_cooldown(self, route: LLMRoute) -> bool:
        until = self._route_cooldowns.get(self._route_key(route), 0.0)
        return time.monotonic() < until

    def _set_cooldown(self, route: LLMRoute, seconds: float) -> None:
        self._route_cooldowns[self._route_key(route)] = time.monotonic() + seconds

    async def _call_llm_validated(
        self,
        session: aiohttp.ClientSession,
        system_prompt: str,
        user_prompt: str,
        validator: Any,
        max_tokens: int = 4096,
    ) -> tuple[Any, str]:
        """Call LLM routes in order, rerouting on HTTP/network errors OR invalid/malformed model output."""
        routes = self.settings.llm_routes
        if not routes:
            raise RuntimeError("No LLM routes configured")

        non_cooldown = [r for r in routes if not self._is_on_cooldown(r)]
        active_routes = non_cooldown if non_cooldown else routes[:2]
        last_exc: Exception | None = None

        for route in active_routes:
            key = self._route_key(route)
            try:
                if route.kind == "anthropic":
                    res = await self._call_anthropic(session, route, system_prompt, user_prompt, max_tokens)
                else:
                    res = await self._call_openai(session, route, system_prompt, user_prompt, max_tokens)
                parsed = self._extract_json(res)
                if not validator(parsed):
                    raise ValueError(f"LLM output failed validation from {key}")
                self.last_used_route = key
                return parsed, key
            except aiohttp.ClientResponseError as exc:
                last_exc = exc
                cooldown = 600.0 if exc.status in (401, 404) else 90.0
                if exc.headers and "Retry-After" in exc.headers:
                    try:
                        cooldown = max(cooldown, float(exc.headers["Retry-After"]))
                    except ValueError:
                        pass
                self._set_cooldown(route, cooldown)
                logger.warning("LLM route %s failed (HTTP %s: %s), rerouting to next model...", key, exc.status, exc.message)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
                last_exc = exc
                self._set_cooldown(route, 60.0)
                logger.warning("LLM route %s error (%s), rerouting to next model...", key, exc)

        assert last_exc is not None
        raise last_exc

    async def _call_openai(
        self,
        session: aiohttp.ClientSession,
        route: LLMRoute,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int,
    ) -> str:
        base = route.base_url.rstrip("/")
        url = f"{base}/chat/completions"
        headers = {
            "Authorization": f"Bearer {route.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": route.model,
            "temperature": 0.2,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        timeout_sec = 55 if route.provider == "niceai" else 35
        proxy = self.settings.llm_proxy_url or None
        async with session.post(
            url, headers=headers, json=payload, proxy=proxy, timeout=aiohttp.ClientTimeout(total=timeout_sec, connect=10)
        ) as resp:
            resp.raise_for_status()
            data = await resp.json()
            choices = data.get("choices") if isinstance(data, dict) else None
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                raise ValueError(f"Malformed OpenAI choices from {route.provider}/{route.model}")
            msg = choices[0].get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if not isinstance(content, str) or not content.strip():
                raise ValueError(f"Empty or null content from {route.provider}/{route.model}")
            return content.strip()

    async def _call_anthropic(
        self,
        session: aiohttp.ClientSession,
        route: LLMRoute,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int,
    ) -> str:
        base = route.base_url.rstrip("/")
        url = f"{base}/v1/messages"
        headers = {
            "x-api-key": route.api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        payload = {
            "model": route.model,
            "max_tokens": max_tokens,
            "temperature": 0.2,
            "system": system_prompt,
            "messages": [
                {"role": "user", "content": user_prompt},
            ],
        }
        timeout_sec = 55 if route.provider == "niceai" else 35
        proxy = self.settings.llm_proxy_url or None
        async with session.post(
            url, headers=headers, json=payload, proxy=proxy, timeout=aiohttp.ClientTimeout(total=timeout_sec, connect=10)
        ) as resp:
            resp.raise_for_status()
            data = await resp.json()
            blocks = data.get("content") if isinstance(data, dict) else None
            if not isinstance(blocks, list):
                raise ValueError(f"Malformed Anthropic content from {route.provider}/{route.model}")
            text = "".join(
                b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"
            ).strip()
            if not text:
                raise ValueError(f"Empty Anthropic content from {route.provider}/{route.model}")
            return text

    @staticmethod
    def _extract_json(raw: str) -> Any:
        cleaned = raw.strip()
        fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned)
        if fence_match:
            cleaned = fence_match.group(1).strip()
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            # Fallback: extract outermost JSON array or object if model added prose around it
            for open_ch, close_ch in (("[", "]"), ("{", "}")):
                start = cleaned.find(open_ch)
                end = cleaned.rfind(close_ch)
                if start != -1 and end > start:
                    try:
                        return json.loads(cleaned[start : end + 1])
                    except json.JSONDecodeError:
                        pass
            raise

    @staticmethod
    def _build_chunks(texts: list[str], max_items: int = 25, max_chars: int = 2400) -> list[list[str]]:
        chunks: list[list[str]] = []
        cur: list[str] = []
        cur_chars = 0
        for t in texts:
            t_len = len(t)
            if cur and (len(cur) >= max_items or cur_chars + t_len > max_chars):
                chunks.append(cur)
                cur = []
                cur_chars = 0
            cur.append(t)
            cur_chars += t_len
        if cur:
            chunks.append(cur)
        return chunks

    async def _translate_chunk_resilient(
        self,
        session: aiohttp.ClientSession,
        chunk: list[str],
        context_hint: str,
        recent_context: deque[tuple[str, str]],
    ) -> tuple[list[str], str]:
        """Translate a chunk; if it fails and len(chunk) > 4, split in half and retry."""
        context_block = ""
        if context_hint:
            context_block += f"Контекст: {context_hint}\n"
        if recent_context:
            examples = "\n".join(
                f"- {en[:120]} => {ru[:120]}" for en, ru in list(recent_context)[-6:]
            )
            context_block += (
                "Недавние переведённые строки (придерживайся этого же стиля и терминов):\n"
                f"{examples}\n\n"
            )

        prompt = (
            f"{context_block}"
            f"Переведи на русский язык следующие {len(chunk)} строк патчноута Dota 2. "
            f"Верни JSON-массив ровно из {len(chunk)} непустых строк:\n"
            + json.dumps(chunk, ensure_ascii=False)
        )
        try:
            parsed, used_route = await self._call_llm_validated(
                session,
                SYSTEM_PROMPT_PATCH,
                prompt,
                validator=lambda p, n=len(chunk): (
                    isinstance(p, list)
                    and len(p) == n
                    and all(isinstance(x, str) and x.strip() for x in p)
                ),
                max_tokens=8192,
            )
            ru_chunk = [str(x) for x in parsed]
            for en_s, ru_s in zip(chunk[-6:], ru_chunk[-6:]):
                recent_context.append((en_s, ru_s))
            return ru_chunk, used_route
        except Exception as exc:
            if len(chunk) > 1 and isinstance(exc, (ValueError, json.JSONDecodeError, asyncio.TimeoutError)):
                mid = len(chunk) // 2
                logger.warning("Chunk of %d failed (%s); splitting into %d + %d...", len(chunk), exc, mid, len(chunk) - mid)
                left_ru, route_l = await self._translate_chunk_resilient(session, chunk[:mid], context_hint, recent_context)
                right_ru, route_r = await self._translate_chunk_resilient(session, chunk[mid:], context_hint, recent_context)
                return left_ru + right_ru, (route_r if route_r != "fallback" else route_l)
            logger.exception("LLM translation failed for single item: %s", exc)
            return chunk, "fallback"

    async def translate_strings_batch(
        self,
        session: aiohttp.ClientSession,
        texts: list[str],
        batch_size: int = 25,
        context_hint: str = "",
        progress_cb: Callable[[int, int, str], Awaitable[None]] | None = None,
    ) -> list[str]:
        """Translate a list of English patch-note strings to Russian in char-budgeted batches with split-on-error."""
        if not texts:
            return []
        if not self.is_configured:
            logger.warning("LLM API key is not configured; returning original English strings.")
            return texts

        recent_context: deque[tuple[str, str]] = deque(maxlen=8)
        translated: list[str] = []
        total = len(texts)
        done = 0
        chunks = self._build_chunks(texts, max_items=batch_size, max_chars=2400)
        for chunk in chunks:
            ru_chunk, used_route = await self._translate_chunk_resilient(
                session, chunk, context_hint, recent_context
            )
            translated.extend(ru_chunk)
            done += len(chunk)
            if progress_cb:
                await progress_cb(done, total, used_route)
        return translated

    async def translate_patch_data(
        self,
        session: aiohttp.ClientSession,
        raw_patch: dict[str, Any],
        progress_cb: Callable[[int, int, str], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Collect all note strings from Dota 2 patch JSON, translate them, and return a copy with Russian notes."""
        patch = json.loads(json.dumps(raw_patch))  # deep copy
        refs: list[tuple[dict[str, Any], str]] = []

        for g in patch.get("general_notes", []):
            if g.get("title"):
                refs.append((g, "title"))
            for note in g.get("generic", []):
                if note.get("note"):
                    refs.append((note, "note"))

        for group_key in ("items", "neutral_items"):
            for item in patch.get(group_key, []):
                for note in item.get("ability_notes", []):
                    if note.get("note"):
                        refs.append((note, "note"))

        for hero in patch.get("heroes", []):
            for note in hero.get("hero_notes", []):
                if note.get("note"):
                    refs.append((note, "note"))
            for note in hero.get("talent_notes", []):
                if note.get("note"):
                    refs.append((note, "note"))
            for ab in hero.get("abilities", []):
                for note in ab.get("ability_notes", []):
                    if note.get("note"):
                        refs.append((note, "note"))

        for creep in patch.get("neutral_creeps", []):
            for note in creep.get("creep_notes", []):
                if note.get("note"):
                    refs.append((note, "note"))

        originals = [obj[key] for obj, key in refs]
        patch_name = str(patch.get("patch_name") or patch.get("patch_number") or "")
        logger.info("Translating %d patch note strings via %d configured LLM routes...", len(originals), len(self.settings.llm_routes))
        translated = await self.translate_strings_batch(
            session,
            originals,
            context_hint=f"Патч Dota 2 {patch_name}".strip(),
            progress_cb=progress_cb,
        )

        for (obj, key), ru_text in zip(refs, translated):
            obj[key] = ru_text

        return patch

    async def generate_patch_article_ru(
        self,
        session: aiohttp.ClientSession,
        raw_patch: dict[str, Any],
        assets: Any,
    ) -> dict[str, Any]:
        """Generate a rich, structured Russian Telegram article summarizing the patch in 1 fast LLM call."""
        patch_name = str(raw_patch.get("patch_name") or raw_patch.get("patch_number") or "")
        compact_lines: list[str] = []

        for g in raw_patch.get("general_notes", []):
            title = g.get("title", "General")
            notes = [n.get("note", "") for n in g.get("generic", [])[:8] if n.get("note")]
            if notes:
                compact_lines.append(f"[GENERAL: {title}] " + " | ".join(notes))

        for it in raw_patch.get("items", [])[:15]:
            name = assets.get_item(int(it.get("ability_id", 0))).name_ru
            notes = [n.get("note", "") for n in it.get("ability_notes", [])[:4] if n.get("note")]
            if notes:
                compact_lines.append(f"[ITEM: {name}] " + " | ".join(notes))

        for h in raw_patch.get("heroes", [])[:30]:
            h_name = assets.get_hero(int(h.get("hero_id", 0))).name_ru
            h_notes = [n.get("note", "") for n in h.get("hero_notes", [])[:3] if n.get("note")]
            for ab in h.get("abilities", [])[:3]:
                ab_name = assets.get_ability(int(ab.get("ability_id", 0))).name_ru
                ab_notes = [n.get("note", "") for n in ab.get("ability_notes", [])[:2] if n.get("note")]
                if ab_notes:
                    h_notes.append(f"{ab_name}: " + "; ".join(ab_notes))
            if h_notes:
                compact_lines.append(f"[HERO: {h_name}] " + " | ".join(h_notes))

        digest_input = "\n".join(compact_lines)[:10000]
        fallback_sections = [{"title": "📌 ОСНОВНЫЕ ИЗМЕНЕНИЯ (ОРИГИНАЛ)", "items": compact_lines[:15]}]
        if not self.is_configured:
            return {
                "headline": f"ПАТЧ {patch_name.upper()} — СВОДКА (ОРИГИНАЛ, LLM НЕ НАСТРОЕНА)",
                "tldr": "Краткий список изменений патча.",
                "sections": fallback_sections,
            }

        system_article = (
            "Ты редактор топового Telegram-канала по Dota 2. Составь стильную, чёткую выжимку патча на русском языке.\n"
            "Правила:\n"
            "1. НЕ переводи названия предметов (Blink Dagger, BKB, Aghanim's Scepter и т.д.), героев (Anti-Mage, Lone Druid) и устоявшиеся англицизмы.\n"
            "2. Никаких HTML-тегов и markdown-звёздочек внутри строк.\n"
            "3. В каждом пункте начинай с названия сущности через двоеточие, например: "
            "\"Spirit Bear (Lone Druid): теперь выкладывает Divine Rapier и Gem of True Sight перед тем, как спрятаться\".\n"
            "4. Верни СТРОГО валидный JSON-объект с ключами:\n"
            "- \"headline\": броский заголовок КАПСОМ (до 80 символов)\n"
            "- \"tldr\": 1-2 коротких предложения о главной сути патча\n"
            "- \"sections\": массив из 1-3 объектов {\"title\": \"📌 ОБЩЕЕ\" / \"🛡 ПРЕДМЕТЫ\" / \"⚔️ ГЕРОИ\", \"items\": [\"пункт 1\", ...]}"
        )
        prompt = f"Патч {patch_name}\n\nДанные патча:\n{digest_input}"
        try:
            parsed, _ = await self._call_llm_validated(
                session,
                system_article,
                prompt,
                validator=lambda p: (
                    isinstance(p, dict)
                    and isinstance(p.get("sections"), list)
                    and any(isinstance(s, dict) and isinstance(s.get("items"), list) and s["items"] for s in p["sections"])
                ),
                max_tokens=2500,
            )
            return {
                "headline": str(parsed.get("headline", f"ПАТЧ {patch_name.upper()} — ОБЗОР")),
                "tldr": str(parsed.get("tldr", "")),
                "sections": parsed["sections"],
            }
        except Exception as exc:
            logger.warning("Failed generating patch Telegram article: %s", exc)
            return {
                "headline": f"ПАТЧ {patch_name.upper()} — СВОДКА (ОРИГИНАЛ, LLM НЕДОСТУПНА)",
                "tldr": "Не удалось перевести автоматически — ниже оригинальные пункты.",
                "sections": fallback_sections,
            }

    async def translate_news_event(
        self,
        session: aiohttp.ClientSession,
        title: str,
        contents: str,
    ) -> dict[str, str]:
        """Translate a Steam News / Dota 2 event announcement to Russian."""
        if not self.is_configured:
            return {
                "title_ru": title,
                "subtitle_ru": "Официальное обновление Dota 2",
                "summary_ru": contents[:350],
                "body_html_ru": f"<p>{html.escape(contents)}</p>",
            }

        prompt = (
            f"Заголовок: {title}\n\n"
            f"Текст новости:\n{contents[:12000]}"
        )
        try:
            parsed, _ = await self._call_llm_validated(
                session,
                SYSTEM_PROMPT_NEWS,
                prompt,
                validator=lambda p: isinstance(p, dict) and "body_html_ru" in p,
                max_tokens=4096,
            )
            return {
                "title_ru": str(parsed.get("title_ru", title)),
                "subtitle_ru": str(parsed.get("subtitle_ru", "")),
                "summary_ru": str(parsed.get("summary_ru", "")),
                "body_html_ru": sanitize_news_html(str(parsed.get("body_html_ru", ""))),
            }
        except Exception as exc:
            logger.exception("Failed translating news event across all routes: %s", exc)

        return {
            "title_ru": title,
            "subtitle_ru": "Официальное обновление Dota 2",
            "summary_ru": contents[:350],
            "body_html_ru": f"<p>{html.escape(contents)}</p>",
        }

    async def summarize_client_updates_ru(
        self,
        session: aiohttp.ClientSession,
        changes: list[Any],
    ) -> str:
        """Explain the MAIN POINT of a batch of RepoChange items as 2-5 plain-text Russian bullets ("• ...").

        Output is plain text (not HTML) — callers must html.escape() it before sending with parse_mode=HTML.
        Falls back to a deterministic summary when the LLM is not configured or every route fails.
        """
        if not changes:
            return ""
        fallback = build_client_updates_fallback_ru(changes)
        if not self.is_configured:
            return fallback

        blocks: list[str] = []
        for i, ch in enumerate(changes[-12:], 1):
            files = [str(f) for f in (getattr(ch, "file_names", None) or [])][:15]
            diff_snippet = str(getattr(ch, "diff_snippet", "") or "")[:350]
            blocks.append(
                f"[{i}] repo: {getattr(ch, 'repo', '')}\n"
                f"commit: {str(getattr(ch, 'message', '') or '').strip()[:300]}\n"
                f"files_changed: {getattr(ch, 'files_changed', len(files))}\n"
                f"major_reason: {getattr(ch, 'major_reason', '') or '-'}\n"
                f"diff_summary: {str(getattr(ch, 'diff_summary', '') or '-')[:400]}\n"
                f"files: {', '.join(files) or '-'}"
                + (f"\npatch_snippet: {diff_snippet}" if diff_snippet else "")
            )
        prompt = "Коммиты:\n\n" + "\n\n".join(blocks)[:8000]

        def _valid(p: Any) -> bool:
            return (
                isinstance(p, dict)
                and isinstance(p.get("bullets"), list)
                and 1 <= len([b for b in p["bullets"] if isinstance(b, str) and _clean_bullet(b)]) <= 8
            )

        try:
            parsed, _ = await self._call_llm_validated(
                session, SYSTEM_PROMPT_CLIENT_UPDATES, prompt, validator=_valid, max_tokens=800
            )
            bullets = [_clean_bullet(b)[:200] for b in parsed["bullets"] if isinstance(b, str) and _clean_bullet(b)]
            bullets = list(dict.fromkeys(bullets))[:5]
            if bullets:
                return "\n".join(f"• {b}" for b in bullets)
        except Exception as exc:
            logger.warning("Failed summarizing client updates via LLM, using fallback: %s", exc)
        return fallback

    @staticmethod
    def _build_editorial_prompt(
        events: list[dict[str, Any]],
        recent_posts: list[dict[str, str]] | None,
        now: datetime | None = None,
    ) -> str:
        dt = now or datetime.now(timezone.utc)
        parts: list[str] = [f"Сегодня: {dt.strftime('%Y-%m-%d')} (суффикс даты для slug: {_date_suffix(dt)})"]

        recent_lines: list[str] = []
        for p in (recent_posts or [])[-15:]:
            if not isinstance(p, dict):
                continue
            recent_lines.append(
                f"- [{str(p.get('topic_key', '') or '-')[:60]}] {str(p.get('headline', '') or '')[:120]}"
                f" — {re.sub(r'\s+', ' ', str(p.get('summary', '') or ''))[:300]}"
            )
        parts.append(
            "НЕДАВНО ОПУБЛИКОВАНО В КАНАЛЕ (не повторяй; продолжение темы — тот же topic_key):\n"
            + ("\n".join(recent_lines) if recent_lines else "- (пусто)")
        )

        major_events = [ev for ev in events if bool(ev.get("is_major_hint"))]
        other_events = [ev for ev in events if not bool(ev.get("is_major_hint"))]
        selected_events = major_events[-25:]
        remaining_slots = 25 - len(selected_events)
        if remaining_slots > 0:
            selected_events = selected_events + other_events[-remaining_slots:]

        blocks: list[str] = []
        budget = 14000
        for i, ev in enumerate(selected_events, 1):
            hint = bool(ev.get("is_major_hint"))
            hint_reason = _event_str(ev, "hint_reason")
            block = (
                f"[{i}] source: {_event_str(ev, 'source') or '-'}\n"
                f"title: {_event_str(ev, 'title')[:300] or '-'}\n"
                f"url: {_event_str(ev, 'url') or '-'}\n"
                f"files_changed: {ev.get('files_changed', 0) or 0}\n"
                f"is_major_hint: {'true' if hint else 'false'}"
                + (f" (эвристика монитора: {hint_reason[:200]})" if hint_reason else "")
                + f"\ntext:\n{_event_str(ev, 'text')[:1500] or '-'}"
            )
            if budget - len(block) < 0 and blocks:
                break
            budget -= len(block)
            blocks.append(block)
        parts.append(f"СОБЫТИЯ ({len(blocks)}):\n\n" + "\n\n".join(blocks))
        parts.append("Подумай как шеф-редактор и верни JSON-решение.")
        return "\n\n".join(parts)

    @staticmethod
    def _decision_from_llm(
        parsed: dict[str, Any],
        route: str,
        events: list[dict[str, Any]],
        recent_posts: list[dict[str, str]] | None,
        now: datetime | None = None,
    ) -> EditorialDecision:
        action = str(parsed.get("action", "")).strip().lower()
        reason = re.sub(r"\s+", " ", str(parsed.get("reason", "") or "")).strip()[:300]
        topic_key = _slugify(str(parsed.get("topic_key", "") or ""), max_len=64)
        suffix = _date_suffix(now)

        if action == "ignore":
            return EditorialDecision(
                action="ignore",
                should_pin=False,
                headline="",
                bullets=[],
                topic_key=topic_key or f"noise_{suffix}",
                reason=reason or "Редактор решил не публиковать.",
                route_used=route,
            )

        bullets: list[str] = []
        for b in parsed.get("bullets") or []:
            if isinstance(b, str):
                cleaned = _clean_editorial_line(b, max_len=300)
                if cleaned:
                    bullets.append(cleaned)
        bullets = list(dict.fromkeys(bullets))[:6]
        headline = _clean_editorial_line(str(parsed.get("headline", "")), max_len=120).upper()
        if not headline:
            headline = "КРУПНОЕ ОБНОВЛЕНИЕ DOTA 2" if action == "major_update" else "МЕЛКИЕ ОБНОВЛЕНИЯ DOTA 2"
        should_pin = action == "major_update" and _as_bool(parsed.get("should_pin"))

        # Guard: the LLM must not promote pure technical noise (version bumps, localization) to a major alert.
        if action == "major_update" and all(_is_noise_only_event(e) and not _is_strong_major_event(e) for e in events):
            action = "minor_digest"
            should_pin = False
            headline = "СВОДКА МЕЛКИХ ИЗМЕНЕНИЙ DOTA 2"
            reason = (reason + " " if reason else "") + "[понижено: во входных данных только технический шум]"

        # Guard: a topic that was already published (and pinned) must not be re-pinned.
        recent_keys = {str(p.get("topic_key", "")).strip().lower() for p in (recent_posts or []) if isinstance(p, dict)}
        if should_pin and topic_key and topic_key in recent_keys:
            should_pin = False
            reason = (reason + " " if reason else "") + "[без закрепа: тема уже публиковалась]"

        if not topic_key:
            topic_key = f"minor_fixes_{suffix}" if action == "minor_digest" else f"major_update_{suffix}"

        return EditorialDecision(
            action=action,  # type: ignore[arg-type]
            should_pin=should_pin,
            headline=headline,
            bullets=bullets,
            topic_key=topic_key,
            reason=reason,
            route_used=route,
        )

    async def evaluate_and_compose_updates_ru(
        self,
        session: aiohttp.ClientSession,
        events: list[dict[str, Any]],
        recent_posts: list[dict[str, str]] | None = None,
    ) -> EditorialDecision:
        """LLM Editorial Brain: decide ignore / minor_digest / major_update for a batch of unified events
        (GitHub commits + DataVPK / DataVPKchanges posts), dedupe against recent_posts, and compose ONE
        coherent Russian headline + 2-6 bullets.

        Output strings are plain text (not HTML) — callers must html.escape() them for parse_mode=HTML.
        Falls back to build_editorial_fallback_ru() when the LLM is unconfigured or every route fails.
        """
        events = [e for e in (events or []) if isinstance(e, dict)]
        if not events:
            return build_editorial_fallback_ru([], recent_posts)
        if not self.is_configured:
            return build_editorial_fallback_ru(events, recent_posts)

        prompt = self._build_editorial_prompt(events, recent_posts)
        try:
            parsed, route = await self._call_llm_validated(
                session,
                SYSTEM_PROMPT_EDITORIAL_BRAIN,
                prompt,
                validator=_valid_editorial_payload,
                max_tokens=1200,
            )
            return self._decision_from_llm(parsed, route, events, recent_posts)
        except Exception as exc:
            logger.warning("LLM Editorial Brain failed on all routes, using deterministic fallback: %s", exc)
        return build_editorial_fallback_ru(events, recent_posts)
