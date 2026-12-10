import asyncio
from collections import deque
import html
from html.parser import HTMLParser
import json
import logging
import re
import time
from typing import Any, Awaitable, Callable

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
