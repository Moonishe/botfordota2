import asyncio
import html
from html.parser import HTMLParser
import json
import logging
import re
from typing import Any

import aiohttp

from bot.config import Settings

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
    "Ты профессиональный переводчик патчноутов Dota 2 на русский язык. "
    "Переводи точно, лаконично и естественно для русскоязычного комьюнити Dota 2. "
    "Сохраняй все числа, проценты, формулы и знаки без изменений. "
    "Термины: Armor -> Броня, Movement Speed -> Скорость передвижения, "
    "Cooldown -> Перезарядка, Mana Cost -> Расход маны, Cast Range -> Дальность применения, "
    "Attack Speed -> Скорость атаки, Base Attack Time -> Базовое время атаки, "
    "Health -> Здоровье, Mana -> Мана, Duration -> Длительность, Radius -> Радиус. "
    "Названия героев и предметов можно оставлять в привычном виде или с русским названием, "
    "если это уместно. "
    "Отвечай СТРОГО валидным JSON-массивом строк той же длины и в том же порядке, "
    "без markdown-обёрток и лишних комментариев."
)

SYSTEM_PROMPT_NEWS = (
    "Ты профессиональный переводчик официальных новостей и ивентов Dota 2 на русский язык. "
    "Переведи заголовок и текст обновления/ивента на живой, атмосферный русский язык в стиле официального сайта dota2.com. "
    "Удали или аккуратно преобразуй Steam BBCode теги ([b], [h1], [url=...], [list], [*] и т.д.) в чистый HTML "
    "(используй только теги <p>, <h3>, <ul>, <li>, <strong>, <em>, <a href=\"...\">). "
    "Верни СТРОГО валидный JSON-объект с ключами: "
    "\"title_ru\" (строка), \"subtitle_ru\" (короткий подзаголовок-анонс 1 предложение), "
    "\"summary_ru\" (краткая выжимка для Telegram 2-4 предложения), \"body_html_ru\" (переведённый HTML)."
)


class LLMTranslator:
    """Async translator supporting OpenAI-compatible and Anthropic Claude APIs."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def is_configured(self) -> bool:
        if self.settings.llm_provider == "anthropic":
            return bool(self.settings.anthropic_api_key)
        return bool(self.settings.openai_api_key)

    async def _call_llm(
        self,
        session: aiohttp.ClientSession,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 4096,
    ) -> str:
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                if self.settings.llm_provider == "anthropic":
                    return await self._call_anthropic(session, system_prompt, user_prompt, max_tokens)
                return await self._call_openai(session, system_prompt, user_prompt, max_tokens)
            except aiohttp.ClientResponseError as exc:
                last_exc = exc
                if exc.status not in (429, 500, 502, 503, 504) or attempt == 2:
                    raise
                retry_after = 0.0
                if exc.headers and "Retry-After" in exc.headers:
                    try:
                        retry_after = float(exc.headers["Retry-After"])
                    except ValueError:
                        retry_after = 0.0
                delay = max(retry_after, 2.0 * (2 ** attempt))
                logger.warning("LLM HTTP %s, retrying in %.1fs...", exc.status, delay)
                await asyncio.sleep(delay)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_exc = exc
                if attempt == 2:
                    raise
                delay = 2.0 * (2 ** attempt)
                logger.warning("LLM network error (%s), retrying in %.1fs...", exc, delay)
                await asyncio.sleep(delay)
        assert last_exc is not None
        raise last_exc

    async def _call_openai(
        self,
        session: aiohttp.ClientSession,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int,
    ) -> str:
        base = self.settings.openai_base_url.rstrip("/")
        url = f"{base}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.settings.openai_api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.settings.openai_model,
            "temperature": 0.2,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        async with session.post(
            url, headers=headers, json=payload, timeout=aiohttp.ClientTimeout(total=120)
        ) as resp:
            resp.raise_for_status()
            data = await resp.json()
            return data["choices"][0]["message"]["content"].strip()

    async def _call_anthropic(
        self,
        session: aiohttp.ClientSession,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int,
    ) -> str:
        base = self.settings.anthropic_base_url.rstrip("/")
        url = f"{base}/v1/messages"
        headers = {
            "x-api-key": self.settings.anthropic_api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.settings.anthropic_model,
            "max_tokens": max_tokens,
            "temperature": 0.2,
            "system": system_prompt,
            "messages": [
                {"role": "user", "content": user_prompt},
            ],
        }
        async with session.post(
            url, headers=headers, json=payload, timeout=aiohttp.ClientTimeout(total=120)
        ) as resp:
            resp.raise_for_status()
            data = await resp.json()
            blocks = data.get("content", [])
            return "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()

    @staticmethod
    def _extract_json(raw: str) -> Any:
        cleaned = raw.strip()
        # Strip markdown code fences if the model wrapped the JSON
        fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned)
        if fence_match:
            cleaned = fence_match.group(1).strip()
        return json.loads(cleaned)

    async def translate_strings_batch(
        self,
        session: aiohttp.ClientSession,
        texts: list[str],
        batch_size: int = 35,
    ) -> list[str]:
        """Translate a list of English patch-note strings to Russian in batches."""
        if not texts:
            return []
        if not self.is_configured:
            logger.warning("LLM API key is not configured; returning original English strings.")
            return texts

        translated: list[str] = []
        for i in range(0, len(texts), batch_size):
            chunk = texts[i : i + batch_size]
            prompt = (
                f"Переведи на русский язык следующие {len(chunk)} строк патчноута Dota 2. "
                f"Верни JSON-массив ровно из {len(chunk)} строк:\n"
                + json.dumps(chunk, ensure_ascii=False)
            )
            try:
                raw = await self._call_llm(session, SYSTEM_PROMPT_PATCH, prompt, max_tokens=4096)
                parsed = self._extract_json(raw)
                if isinstance(parsed, list) and len(parsed) == len(chunk):
                    translated.extend(str(x) for x in parsed)
                else:
                    logger.warning("LLM batch length mismatch (%s vs %s), keeping originals for chunk.", type(parsed), len(chunk))
                    translated.extend(chunk)
            except Exception as exc:
                logger.exception("LLM translation failed for chunk %d: %s", i, exc)
                translated.extend(chunk)
        return translated

    async def translate_patch_data(
        self,
        session: aiohttp.ClientSession,
        raw_patch: dict[str, Any],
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
        logger.info("Translating %d patch note strings via %s...", len(originals), self.settings.llm_provider)
        translated = await self.translate_strings_batch(session, originals)

        for (obj, key), ru_text in zip(refs, translated):
            obj[key] = ru_text

        return patch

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
            raw = await self._call_llm(session, SYSTEM_PROMPT_NEWS, prompt, max_tokens=4096)
            parsed = self._extract_json(raw)
            if isinstance(parsed, dict) and "body_html_ru" in parsed:
                return {
                    "title_ru": str(parsed.get("title_ru", title)),
                    "subtitle_ru": str(parsed.get("subtitle_ru", "")),
                    "summary_ru": str(parsed.get("summary_ru", "")),
                    "body_html_ru": sanitize_news_html(str(parsed.get("body_html_ru", ""))),
                }
        except Exception as exc:
            logger.exception("Failed translating news event: %s", exc)

        return {
            "title_ru": title,
            "subtitle_ru": "Официальное обновление Dota 2",
            "summary_ru": contents[:350],
            "body_html_ru": f"<p>{html.escape(contents)}</p>",
        }
