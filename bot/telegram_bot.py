import asyncio
import html
import logging
import os
from pathlib import Path
import re
import time
from typing import Any

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message
import aiohttp
from aiohttp import web

from bot.config import Settings
from bot.monitors.dota_monitor import DotaMonitor, DotaNewsItem, DotaPatch
from bot.monitors.github_monitor import GitHubMonitor, RepoChange
from bot.monitors.telegram_channel_monitor import ChannelPost, TelegramChannelMonitor
from bot.services.dota_assets import CDN_BASE, DotaAssets
from bot.services.html_renderer import HtmlRenderer, classify_patch_kind
from bot.services.llm_translator import EditorialDecision, LLMTranslator, _slugify, build_editorial_fallback_ru
from bot.services.telegraph_publisher import TelegraphPublisher
from bot.state import StateStore

logger = logging.getLogger(__name__)


def _format_bullet(raw_item: str) -> str:
    """Format 'Entity: description' as '• <b>Entity</b>: description' with safe escaping."""
    text = str(raw_item).strip()
    if not text.startswith("[") and ":" in text and text.index(":") <= 45:
        head, rest = text.split(":", 1)
        return f"• <b>{html.escape(head.strip())}</b>: {html.escape(rest.strip())}"
    return f"• {html.escape(text)}"


def format_patch_article_html(
    article: dict,
    route_name: str = "",
    max_len: int = 4096,
) -> str:
    """Render structured patch article into clean, stylish Telegram HTML guaranteed <= max_len."""
    art_head = html.escape(str(article.get("headline", "ОБЗОР ПАТЧА"))[:140].upper())
    tldr = html.escape(str(article.get("tldr", ""))[:350].strip())
    route_line = f"\n🤖 <code>{html.escape(route_name[:80])}</code>" if route_name else ""

    parts: list[str] = [f"🔥 <b>{art_head}</b>", "━━━━━━━━━━━━━━━━━━━━"]
    if tldr:
        parts.append(f"<blockquote>{tldr}</blockquote>")

    header_str = "\n".join(parts)
    footer = f"\n⏳ <i>Полная HTML-версия патча уже готовится...</i>{route_line}"

    sections_html: list[str] = []
    cur_len = len(header_str) + 1 + len(footer)
    for sec in article.get("sections", []):
        if not isinstance(sec, dict) or not isinstance(sec.get("items"), list):
            continue
        sec_title = html.escape(str(sec.get("title", ""))[:60].upper())
        raw_items = [str(x) for x in sec["items"] if x]
        if not raw_items:
            continue

        is_expandable = len(raw_items) > 5 or "ГЕРО" in sec_title
        wrapper_overhead = len(sec_title) + (55 if is_expandable else 15)
        if cur_len + wrapper_overhead >= max_len:
            break

        sec_lines: list[str] = []
        sec_len = wrapper_overhead
        for item in raw_items:
            b = _format_bullet(item[:240])
            if cur_len + sec_len + len(b) + 2 > max_len:
                break
            sec_lines.append(b)
            sec_len += len(b) + 1

        if not sec_lines:
            continue

        if is_expandable:
            block = f"\n<blockquote expandable><b>{sec_title}</b>\n" + "\n".join(sec_lines) + "</blockquote>"
        else:
            block = f"\n<b>{sec_title}</b>\n" + "\n".join(sec_lines)

        if cur_len + len(block) + 1 <= max_len:
            sections_html.append(block)
            cur_len += len(block) + 1

    return header_str + "\n" + "\n".join(sections_html) + footer


def _first_line(text: str, fallback: str = "Обновление") -> str:
    lines = text.splitlines()
    return lines[0] if lines else fallback


EDITORIAL_ACTIONS = ("ignore", "minor_digest", "major_update")
_TG_LIMIT = 4096
_EVENT_TEXT_LIMIT = 3500
_ACTIVE_EVENTS_LIMIT = 40


def _is_http_url(url: str) -> bool:
    return str(url or "").strip().lower().startswith(("http://", "https://"))


def repo_change_to_event(change: RepoChange, now: float | None = None) -> dict[str, Any]:
    """Convert a GitHub RepoChange into a unified editorial event dict."""
    ts = float(now if now is not None else time.time())
    to_dict = getattr(change, "to_event_dict", None)
    if callable(to_dict):
        ev = dict(to_dict())
        ev["text"] = str(ev.get("text", ""))[:_EVENT_TEXT_LIMIT]
    else:
        parts = [p for p in (change.message, change.diff_summary, change.diff_snippet) if p]
        ev = {
            "source": f"github:{change.repo}",
            "id": str(change.sha),
            "title": _first_line(change.message, fallback=change.short_sha)[:120],
            "text": "\n".join(parts)[:_EVENT_TEXT_LIMIT],
            "url": change.html_url,
            "files_changed": int(change.files_changed or 0),
            "is_major_hint": bool(change.is_major),
            "hint_reason": str(change.major_reason or ""),
            "published_at": str(change.committed_at or ""),
        }
    ev["ts"] = ts
    ev["file_names"] = [str(f) for f in (change.file_names or [])[:15]]
    ev["label"] = f"{change.repo.rsplit('/', 1)[-1]} {change.short_sha}"
    return ev


def channel_post_to_event(post: ChannelPost, now: float | None = None) -> dict[str, Any]:
    """Convert a scraped t.me/DataVPK(changes) ChannelPost into a unified editorial event dict."""
    ts = float(now if now is not None else time.time())
    channel = str(getattr(post, "channel", "") or "telegram")
    post_id = str(getattr(post, "post_id", "") or "")
    to_dict = getattr(post, "to_event_dict", None)
    if callable(to_dict):
        ev = dict(to_dict())
        ev["text"] = str(ev.get("text", ""))[:_EVENT_TEXT_LIMIT]
    else:
        text = str(getattr(post, "text", "") or "").strip()
        url = str(getattr(post, "url", "") or "") or f"https://t.me/{channel}/{post_id}"
        ev = {
            "source": f"telegram:{channel.strip().lstrip('@').strip('/').lower()}",
            "id": post_id,
            "title": _first_line(text, fallback=f"@{channel}/{post_id}")[:120],
            "text": text[:_EVENT_TEXT_LIMIT],
            "url": url,
            "files_changed": 0,
            "is_major_hint": bool(getattr(post, "is_major_hint", False)),
            "hint_reason": str(getattr(post, "hint_reason", "") or ""),
            "published_at": str(getattr(post, "published_at", "") or ""),
            "image_url": str(getattr(post, "image_url", "") or ""),
        }
    ev["ts"] = ts
    ev["label"] = f"{channel} #{post_id}"
    return ev


def _event_key(event: dict[str, Any]) -> tuple[str, str]:
    return str(event.get("source", "")), str(event.get("id", ""))


def _compact_event(event: dict[str, Any]) -> dict[str, Any]:
    """Shrink an event for persistence inside an active live-editable post."""
    keep = (
        "source",
        "id",
        "title",
        "url",
        "files_changed",
        "is_major_hint",
        "hint_reason",
        "ts",
        "published_at",
        "label",
        "image_url",
    )
    compact = {k: event.get(k) for k in keep if k in event}
    compact["text"] = str(event.get("text", ""))[:1200]
    if event.get("file_names"):
        compact["file_names"] = [str(f)[:160] for f in list(event["file_names"])[:15]]
    return compact


def _event_label(event: dict[str, Any]) -> str:
    label = str(event.get("label") or "").strip()
    if label:
        return label
    source = str(event.get("source", ""))
    ev_id = str(event.get("id", ""))
    if source.startswith("github:"):
        return f"{source.split('/')[-1]} {ev_id[:7]}"
    if source.startswith("telegram:"):
        return f"{source.split(':', 1)[1]} #{ev_id}"
    return source or ev_id or "источник"


def _is_generic_topic(topic: str) -> bool:
    t = str(topic or "").strip().lower()
    if not t:
        return True
    if t in {"major_update", "dota2_update", "dota_update", "update"}:
        return True
    return t.startswith(("major_update_", "dota2_update_"))


def _topics_compatible(active_topic: str, new_topic: str) -> bool:
    a = str(active_topic or "").strip().lower()
    b = str(new_topic or "").strip().lower()
    if _is_generic_topic(a) or _is_generic_topic(b):
        return True
    return a == b


def _clean_bullet(raw: Any) -> str:
    text = " ".join(str(raw or "").split())
    return text.lstrip("•-*–— ").strip()


def _merge_bullets(old: list[str], new: list[str], limit: int = 8) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for b in [*new, *old]:
        cb = _clean_bullet(b)
        if cb and cb.lower() not in seen:
            seen.add(cb.lower())
            merged.append(cb)
    return merged[:limit]


def _fallback_bullets(events: list[dict[str, Any]], limit: int = 6) -> list[str]:
    bullets: list[str] = []
    for ev in events:
        b = _clean_bullet(ev.get("hint_reason") or ev.get("title") or "")
        if b and b not in bullets:
            bullets.append(b)
        if len(bullets) >= limit:
            break
    return bullets or ["Обновление Dota 2"]


def _source_counts_line(events: list[dict[str, Any]]) -> str:
    counts: dict[str, int] = {}
    for ev in events:
        source = str(ev.get("source", ""))
        name = "GitHub" if source.startswith("github:") else source.split(":", 1)[-1] or "?"
        counts[name] = counts.get(name, 0) + 1
    return " · ".join(f"{html.escape(k)} ×{v}" for k, v in counts.items())


def format_editorial_post_html(
    headline: str,
    bullets: list[str],
    events: list[dict[str, Any]],
    kind: str = "major",
    max_len: int = _TG_LIMIT,
) -> str:
    """Render ONE editorial post (major update or calm minor digest) as Telegram HTML guaranteed <= max_len."""
    is_major = kind == "major"
    default_head = "КРУПНОЕ ОБНОВЛЕНИЕ DOTA 2" if is_major else "МЕЛКИЕ ОБНОВЛЕНИЯ DOTA 2"
    emoji = "🚨" if is_major else "📦"
    head_text = html.escape((_clean_bullet(headline) or default_head)[:140].upper())
    header = f"{emoji} <b>{head_text}</b>\n━━━━━━━━━━━━━━━━━━━━"

    links: list[str] = []
    seen_urls: set[str] = set()
    for ev in reversed(events):
        url = str(ev.get("url", "")).strip()
        if not _is_http_url(url) or url in seen_urls:
            continue
        seen_urls.add(url)
        links.append(f'<a href="{html.escape(url, quote=True)}">{html.escape(_event_label(ev)[:60])}</a>')
        if len(links) >= 10:
            break
    links.reverse()
    counts = _source_counts_line(events)

    def _sources_block(link_items: list[str]) -> str:
        lines: list[str] = []
        if link_items:
            lines.append("🔗 <b>Источники:</b> " + " · ".join(link_items))
        if counts:
            lines.append(f"🧩 <i>{counts}</i>")
        return ("\n\n" + "\n".join(lines)) if lines else ""

    sources = _sources_block(links)
    while links and len(header) + len(sources) > max_len // 2:
        links.pop(0)
        sources = _sources_block(links)

    wrap_open, wrap_close = ("\n", "") if is_major else ("\n<blockquote expandable>", "</blockquote>")
    budget = max_len - len(header) - len(sources) - len(wrap_open) - len(wrap_close) - 1
    bullet_lines: list[str] = []
    used = 0
    for raw in bullets or _fallback_bullets(events):
        cb = _clean_bullet(raw)
        if not cb:
            continue
        line = _format_bullet(cb[:400])
        if used + len(line) + 1 > budget:
            break
        bullet_lines.append(line)
        used += len(line) + 1
    if not bullet_lines:
        # Pathological case: guarantee something readable that still fits
        bullet_lines = [html.escape(_clean_bullet((bullets or ["Обновление"])[0])[: max(20, budget // 2)])]

    body = wrap_open + "\n".join(bullet_lines) + wrap_close
    text = header + body + sources
    if len(text) > max_len:
        text = header + body
    if len(text) > max_len:
        text = header
    return text


class DotaBotApp:
    """Coordinates monitors, LLM translation, HTML rendering, and Telegram delivery."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.state = StateStore(settings.state_file)
        self.github_monitor = GitHubMonitor(
            repos=settings.repo_list,
            state=self.state,
            github_token=settings.github_token,
            major_files_threshold=settings.major_change_files_threshold,
        )
        self.channel_monitor = TelegramChannelMonitor(channels=settings.channel_list, state=self.state)
        self.dota_monitor = DotaMonitor(state=self.state)
        self.assets = DotaAssets()
        self.translator = LLMTranslator(settings)
        self.renderer = HtmlRenderer(output_dir=settings.output_dir, assets=self.assets)
        self.telegraph = TelegraphPublisher(state=self.state)

        self.bot = Bot(
            token=settings.telegram_bot_token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        self.dp = Dispatcher()
        self.router = Router()
        self._register_handlers()
        self.dp.include_router(self.router)
        self._http_session: aiohttp.ClientSession | None = None
        self._poll_lock = asyncio.Lock()
        self._file_lock = asyncio.Lock()
        self._translate_sem = asyncio.Semaphore(2)
        self._cooldowns: dict[tuple[int, str], float] = {}

    def _is_admin(self, message: Message) -> bool:
        return bool(message.from_user and message.from_user.id in self.settings.admin_ids)

    def _is_authorized(self, message: Message) -> bool:
        admin_ids = self.settings.admin_ids
        if admin_ids:
            return bool(message.from_user and message.from_user.id in admin_ids)
        return str(message.chat.id) == str(self.settings.telegram_chat_id)

    def _check_cooldown(self, message: Message, command_name: str) -> int:
        """Returns remaining cooldown seconds (0 if allowed). Admins bypass cooldown."""
        if self._is_admin(message):
            return 0
        cd = self.settings.command_cooldown_seconds
        if cd <= 0:
            return 0
        actor_id = message.from_user.id if message.from_user else message.chat.id
        key = (actor_id, command_name)
        now = time.monotonic()
        if len(self._cooldowns) > 500:
            self._cooldowns = {k: v for k, v in self._cooldowns.items() if v > now}
        until = self._cooldowns.get(key, 0.0)
        if now < until:
            return max(1, int(until - now))
        self._cooldowns[key] = now + cd
        return 0

    def _register_handlers(self) -> None:
        self.router.message.register(self.cmd_start, Command("start", "help"))
        self.router.message.register(self.cmd_status, Command("status"))
        self.router.message.register(self.cmd_check_now, Command("check_now"))
        self.router.message.register(self.cmd_brain_flush, Command("brain_flush"))
        self.router.message.register(self.cmd_patch, Command("patch", "latest_patch"))
        self.router.message.register(self.cmd_patches, Command("patches", "patchlinks"))
        self.router.message.register(self.cmd_news, Command("news", "latest_news"))
        self.router.callback_query.register(self.on_feedback, F.data.startswith("fb:"))

    def build_feedback_keyboard(
        self,
        msg_key: str,
        url_buttons: list[tuple[str, str]] | None = None,
    ) -> InlineKeyboardMarkup:
        likes, dislikes = self.state.get_feedback_counts(msg_key)
        rows: list[list[InlineKeyboardButton]] = []
        if url_buttons:
            valid_urls = [(lbl, u) for lbl, u in url_buttons if u.strip().lower().startswith(("http://", "https://"))]
            # Put up to 2 URL buttons per row
            for idx in range(0, len(valid_urls), 2):
                chunk = valid_urls[idx : idx + 2]
                rows.append([InlineKeyboardButton(text=lbl[:48], url=u) for lbl, u in chunk])
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"👍 Перевод норм ({likes})",
                    callback_data=f"fb:like:{msg_key}",
                ),
                InlineKeyboardButton(
                    text=f"👎 Перевод кривой ({dislikes})",
                    callback_data=f"fb:dislike:{msg_key}",
                ),
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def on_feedback(self, callback: CallbackQuery) -> None:
        if not callback.data or not callback.from_user:
            return
        parts = callback.data.split(":", 2)
        if len(parts) != 3:
            return
        _, vote, msg_key = parts
        if vote not in ("like", "dislike"):
            return

        _, _, status_text = self.state.toggle_feedback(msg_key, callback.from_user.id, vote)
        try:
            await callback.answer(status_text)
        except Exception:
            pass
        if callback.message:
            preserved_urls: list[tuple[str, str]] = []
            existing_markup = getattr(callback.message, "reply_markup", None)
            if existing_markup and getattr(existing_markup, "inline_keyboard", None):
                for row in existing_markup.inline_keyboard:
                    for btn in row:
                        if getattr(btn, "url", None):
                            preserved_urls.append((str(btn.text), str(btn.url)))
            try:
                await callback.message.edit_reply_markup(
                    reply_markup=self.build_feedback_keyboard(msg_key, url_buttons=preserved_urls or None)
                )
            except Exception:
                pass

    async def _pin_safe(self, chat_id: str | int, message_id: int) -> bool:
        if not self.settings.auto_pin_enabled:
            return False
        try:
            await self.bot.pin_chat_message(
                chat_id=chat_id,
                message_id=message_id,
                disable_notification=False,
            )
            return True
        except Exception as exc:
            logger.warning("Could not pin message %s in %s: %s", message_id, chat_id, exc)
            return False

    async def _send_group_message_safe(
        self,
        text: str,
        disable_notification: bool = False,
    ) -> Message:
        """Send an HTML message to the target group, retrying once on Telegram flood control."""
        try:
            return await self.bot.send_message(
                chat_id=self.settings.telegram_chat_id,
                text=text,
                disable_web_page_preview=True,
                disable_notification=disable_notification,
            )
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 1)
            return await self.bot.send_message(
                chat_id=self.settings.telegram_chat_id,
                text=text,
                disable_web_page_preview=True,
                disable_notification=disable_notification,
            )

    async def _send_photo_safe(
        self,
        chat_id: str | int,
        photo_url: str,
        caption: str,
        reply_markup: InlineKeyboardMarkup | None = None,
        disable_notification: bool = False,
    ) -> Message | None:
        """Send a photo card if Telegram accepts the image URL; return None on error so callers fall back."""
        if not photo_url or not photo_url.strip().lower().startswith(("http://", "https://")):
            return None
        if len(caption) > 1024:
            return None
        for attempt in range(2):
            try:
                return await self.bot.send_photo(
                    chat_id=chat_id,
                    photo=photo_url.strip(),
                    caption=caption,
                    reply_markup=reply_markup,
                    disable_notification=disable_notification,
                )
            except TelegramRetryAfter as exc:
                if attempt == 0:
                    await asyncio.sleep(exc.retry_after + 1)
                    continue
                logger.warning("Rate limited sending photo %s: %s", photo_url, exc)
                return None
            except Exception as exc:
                logger.warning("Could not send photo card (%s): %s", photo_url, exc)
                return None
        return None

    async def _edit_group_caption_safe(self, message_id: int, caption: str) -> bool:
        """Edit a photo post caption in the target group."""
        if len(caption) > 1024:
            return False
        for attempt in range(2):
            try:
                await self.bot.edit_message_caption(
                    chat_id=self.settings.telegram_chat_id,
                    message_id=message_id,
                    caption=caption,
                )
                return True
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return True
                logger.warning("Could not edit caption %s: %s", message_id, exc)
                return False
            except TelegramRetryAfter as exc:
                if attempt == 0:
                    await asyncio.sleep(exc.retry_after + 1)
                    continue
                logger.warning("Rate limited editing caption %s: %s", message_id, exc)
                return False
            except Exception as exc:
                logger.warning("Could not edit caption %s: %s", message_id, exc)
                return False
        return False

    async def _verify_image_url(self, session: aiohttp.ClientSession, url: str) -> bool:
        """Quick HEAD check so broken CDN URLs (e.g. unreleased datamined hero) don't fail send_photo."""
        try:
            async with session.head(
                url,
                headers={"User-Agent": "botfordota2/1.0"},
                timeout=aiohttp.ClientTimeout(total=4),
                allow_redirects=True,
            ) as resp:
                ctype = resp.headers.get("Content-Type", "").lower()
                return resp.status == 200 and (ctype.startswith("image/") or not ctype)
        except Exception:
            return False

    async def _resolve_major_event_image(
        self,
        session: aiohttp.ClientSession,
        topic_key: str,
        events: list[dict[str, Any]],
    ) -> str:
        """Resolve an official hero portrait or DataVPK event image for a major card."""
        hero_slug = ""
        t_low = str(topic_key or "").strip().lower()
        if t_low.startswith("hero_") and len(t_low) > 5:
            hero_slug = re.sub(r"[^a-z0-9_]+", "", t_low.removeprefix("hero_"))

        if not hero_slug:
            for ev in events:
                hint = str(ev.get("hint_reason", "") or "").lower()
                if "новый герой" in hint or "new hero" in hint:
                    for fn in ev.get("file_names") or []:
                        fn_l = str(fn).lower().replace("\\", "/")
                        m = re.search(r"dota2_heroes/(?:global/)?([a-z0-9_]+)\.json$", fn_l)
                        if m:
                            hero_slug = m.group(1)
                            break
                if hero_slug:
                    break

        if hero_slug:
            portrait_url = f"{CDN_BASE}/heroes/{hero_slug}.png"
            if await self._verify_image_url(session, portrait_url):
                return portrait_url

        for ev in events:
            img = str(ev.get("image_url", "") or "").strip()
            if img.lower().startswith(("http://", "https://")):
                return img

        return ""

    async def _edit_group_message_safe(self, message_id: int, text: str) -> bool:
        """Edit a group message handling 'message is not modified' and RetryAfter."""
        for attempt in range(2):
            try:
                await self.bot.edit_message_text(
                    chat_id=self.settings.telegram_chat_id,
                    message_id=message_id,
                    text=text,
                    disable_web_page_preview=True,
                )
                return True
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return True
                logger.warning("Could not edit message %s: %s", message_id, exc)
                return False
            except TelegramRetryAfter as exc:
                if attempt == 0:
                    await asyncio.sleep(exc.retry_after + 1)
                    continue
                logger.warning("Rate limited editing message %s: %s", message_id, exc)
                return False
            except Exception as exc:
                logger.warning("Could not edit message %s: %s", message_id, exc)
                return False
        return False

    # --- Unified event pipeline: sources -> quiet-window coalescer -> LLM editorial brain -> posting ---

    async def _ack_channel_post(self, channel: str, post_id: int) -> None:
        ack = getattr(self.channel_monitor, "ack_channel_post", None)
        if callable(ack):
            res = ack(channel, post_id)
            if asyncio.iscoroutine(res):
                await res
        else:
            self.state.set_last_channel_post(channel, post_id)

    async def _ingest_sources(self, session: aiohttp.ClientSession) -> dict[str, int]:
        """Poll GitHub + Telegram datamine channels, persist unified events, THEN advance cursors."""
        changes: list[RepoChange] = []
        posts: list[ChannelPost] = []
        try:
            changes = await self.github_monitor.poll(session)
        except Exception as exc:
            logger.warning("GitHub poll failed: %s", exc)
        try:
            posts = await self.channel_monitor.poll(session)
        except Exception as exc:
            logger.warning("Telegram channel poll failed: %s", exc)

        now = time.time()
        events = [repo_change_to_event(c, now) for c in changes]
        events.extend(channel_post_to_event(p, now) for p in posts)
        queued = self.state.add_pending_events(events) if events else 0  # persisted to state.json first

        # Cursors advance only after the events are safely persisted in the pending queue
        newest_sha_by_repo: dict[str, str] = {}
        for ch in changes:  # oldest -> newest
            newest_sha_by_repo[ch.repo] = ch.sha
        for repo, sha in newest_sha_by_repo.items():
            self.state.set_last_commit(repo, sha)
        newest_post_by_channel: dict[str, int] = {}
        for p in posts:
            ch_name = str(p.channel).strip().lstrip("@").strip("/").lower()
            pid = int(p.post_id)
            if pid > newest_post_by_channel.get(ch_name, -1):
                newest_post_by_channel[ch_name] = pid
        for ch_name, pid in newest_post_by_channel.items():
            await self._ack_channel_post(ch_name, pid)

        if queued:
            logger.info("Queued %d new events (%d commits, %d channel posts)", queued, len(changes), len(posts))
        return {"commits": len(changes), "channel_posts": len(posts), "queued": queued}

    def _recent_posts_for_brain(self, exclude_topic: str = "") -> list[dict[str, str]]:
        return [
            {
                "topic_key": str(p.get("topic_key", "")),
                "headline": str(p.get("headline", "")),
                "summary": str(p.get("summary", "")),
            }
            for p in self.state.get_recent_editorial_posts()
            if not (exclude_topic and p.get("topic_key") == exclude_topic)
        ]

    async def _ask_brain(
        self,
        session: aiohttp.ClientSession,
        events: list[dict[str, Any]],
        recent_posts: list[dict[str, str]],
    ) -> EditorialDecision | None:
        """Ask the LLM editorial brain; fall back to the strict deterministic editor; None = retry later."""
        decision: Any = None
        try:
            decision = await self.translator.evaluate_and_compose_updates_ru(session, events, recent_posts)
        except Exception as exc:
            logger.warning("Editorial brain failed, using deterministic fallback: %s", exc)
            try:
                decision = build_editorial_fallback_ru(events, recent_posts)
            except Exception as fb_exc:
                logger.error("Editorial fallback failed too, keeping events queued: %s", fb_exc)
                return None
        if decision is None:
            return None
        if getattr(decision, "action", None) not in EDITORIAL_ACTIONS:
            logger.warning("Unknown editorial action %r; treating as minor_digest", getattr(decision, "action", None))
            return EditorialDecision(
                action="minor_digest",
                should_pin=False,
                headline=str(getattr(decision, "headline", "") or ""),
                bullets=list(getattr(decision, "bullets", None) or []),
                topic_key=str(getattr(decision, "topic_key", "") or ""),
                reason=str(getattr(decision, "reason", "") or ""),
                route_used=str(getattr(decision, "route_used", "") or ""),
            )
        return decision

    def _coalesce_ready(self, pending: list[dict[str, Any]], now: float) -> bool:
        stamps = [float(e.get("ts") or 0.0) for e in pending]
        if not stamps:
            return False
        quiet_for = now - max(stamps)
        waiting_for = now - min(stamps)
        return (
            quiet_for >= self.settings.event_coalesce_quiet_seconds
            or waiting_for >= self.settings.event_coalesce_max_wait_seconds
        )

    def _minor_flush_due(self, minors: list[dict[str, Any]], now: float) -> bool:
        since = self.state.get_pending_minor_since() or now
        return (
            len(minors) >= self.settings.minor_digest_max_commits
            or (now - since) >= self.settings.minor_digest_interval_seconds
        )

    def _record_editorial_post(self, topic_key: str, headline: str, bullets: list[str], now: float) -> None:
        summary = "; ".join(_clean_bullet(b) for b in bullets if _clean_bullet(b))
        self.state.add_recent_editorial_post(topic_key or headline[:60], headline, summary, now)

    async def _publish_major(
        self,
        session: aiohttp.ClientSession,
        decision: EditorialDecision,
        events: list[dict[str, Any]],
    ) -> int:
        """Send ONE rich post (or live-edit the active one within the major window). Pins ONLY if should_pin."""
        now = time.time()
        chat_id = self.settings.telegram_chat_id
        headline = decision.headline or ""
        bullets = [b for b in (decision.bullets or []) if _clean_bullet(b)]
        topic_key = decision.topic_key or ""
        should_pin = bool(decision.should_pin)

        active = self.state.get_active_post("major")
        active_topic = str(active.get("topic_key", "")) if active else ""
        if (
            active
            and (now - float(active.get("started_at", 0.0))) < self.settings.major_merge_window_seconds
            and _topics_compatible(active_topic, topic_key)
        ):
            known = {_event_key(e) for e in active.get("events", [])}
            new_events = [e for e in events if _event_key(e) not in known]
            if not new_events:
                return 0
            merged_events = [*active.get("events", []), *new_events]
            merged = await self._ask_brain(session, merged_events, self._recent_posts_for_brain(exclude_topic=active_topic))
            if merged is not None and merged.action == "major_update" and merged.bullets:
                m_headline = merged.headline or headline or str(active.get("headline", ""))
                m_bullets = [b for b in merged.bullets if _clean_bullet(b)]
                should_pin = should_pin or bool(merged.should_pin)
            else:
                m_headline = headline or str(active.get("headline", ""))
                m_bullets = _merge_bullets(list(active.get("bullets", [])), bullets)
            full_text = format_editorial_post_html(m_headline, m_bullets, merged_events, kind="major")
            if active.get("is_photo"):
                # Only edit photo caption if full content fits without losing bullets; else start fresh text post
                edit_ok = len(full_text) <= 1024 and await self._edit_group_caption_safe(int(active["message_id"]), full_text)
            else:
                edit_ok = await self._edit_group_message_safe(int(active["message_id"]), full_text)
            if edit_ok:
                pinned = bool(active.get("pinned"))
                if should_pin and not pinned:
                    pinned = await self._pin_safe(chat_id, int(active["message_id"]))
                saved_topic = (
                    topic_key
                    if _is_generic_topic(active_topic) and not _is_generic_topic(topic_key)
                    else (active_topic or topic_key)
                )
                self.state.set_active_post(
                    "major",
                    {
                        **active,
                        "topic_key": saved_topic,
                        "headline": m_headline,
                        "bullets": m_bullets,
                        "events": [_compact_event(e) for e in merged_events[-_ACTIVE_EVENTS_LIMIT:]],
                        "pinned": pinned,
                        "updated_at": now,
                    },
                )
                self._record_editorial_post(saved_topic, m_headline, m_bullets, now)
                return 1
            logger.info("Live-edit of major post %s failed; sending a new post", active.get("message_id"))

        text = format_editorial_post_html(headline, bullets, events, kind="major")
        image_url = await self._resolve_major_event_image(session, topic_key, events)
        msg: Message | None = None
        sent_as_photo = False
        if image_url and len(text) <= 1024:
            msg = await self._send_photo_safe(chat_id, image_url, text)
            if msg is not None:
                sent_as_photo = True
        if msg is None:
            msg = await self._send_group_message_safe(text)
        pinned = await self._pin_safe(chat_id, msg.message_id) if should_pin else False
        self.state.set_active_post(
            "major",
            {
                "message_id": msg.message_id,
                "started_at": now,
                "updated_at": now,
                "topic_key": topic_key,
                "headline": headline,
                "bullets": bullets,
                "events": [_compact_event(e) for e in events[-_ACTIVE_EVENTS_LIMIT:]],
                "pinned": pinned,
                "is_photo": sent_as_photo,
            },
        )
        self._record_editorial_post(topic_key, headline, bullets or _fallback_bullets(events), now)
        return 1

    async def _flush_minor_digest(self, session: aiohttp.ClientSession, minors: list[dict[str, Any]]) -> int:
        """Synthesize ONE calm, never-pinned digest from buffered minor events (or live-edit the active one)."""
        now = time.time()
        active = self.state.get_active_post("minor")
        within = bool(
            active and (now - float(active.get("started_at", 0.0))) < self.settings.minor_digest_interval_seconds
        )
        events_for_brain = minors
        active_topic = ""
        if within and active:
            known = {_event_key(e) for e in active.get("events", [])}
            new_events = [e for e in minors if _event_key(e) not in known]
            if not new_events:
                self.state.clear_pending_minor_events(minors)
                return 0
            events_for_brain = [*active.get("events", []), *new_events]
            active_topic = str(active.get("topic_key", ""))

        decision = await self._ask_brain(session, events_for_brain, self._recent_posts_for_brain(exclude_topic=active_topic))
        if decision is None:
            return 0
        if decision.action == "ignore":
            logger.info("Editorial brain dropped %d minor events quietly: %s", len(minors), decision.reason)
            self.state.clear_pending_minor_events(minors)
            return 0

        headline = decision.headline or "МЕЛКИЕ ОБНОВЛЕНИЯ DOTA 2"
        bullets = [b for b in (decision.bullets or []) if _clean_bullet(b)] or _fallback_bullets(events_for_brain)
        topic_key = active_topic or decision.topic_key or ""
        text = format_editorial_post_html(headline, bullets, events_for_brain, kind="minor")

        if within and active and await self._edit_group_message_safe(int(active["message_id"]), text):
            self.state.set_active_post(
                "minor",
                {
                    **active,
                    "headline": headline,
                    "bullets": bullets,
                    "events": [_compact_event(e) for e in events_for_brain[-_ACTIVE_EVENTS_LIMIT:]],
                    "updated_at": now,
                },
            )
        else:
            msg = await self._send_group_message_safe(
                text,
                disable_notification=True,
            )  # minor digests are NEVER pinned and always silent
            self.state.set_active_post(
                "minor",
                {
                    "message_id": msg.message_id,
                    "started_at": now,
                    "updated_at": now,
                    "topic_key": topic_key,
                    "headline": headline,
                    "bullets": bullets,
                    "events": [_compact_event(e) for e in events_for_brain[-_ACTIVE_EVENTS_LIMIT:]],
                    "pinned": False,
                },
            )
        self._record_editorial_post(topic_key, headline, bullets, now)
        self.state.clear_pending_minor_events(minors)
        return 1

    async def _process_event_pipeline(self, session: aiohttp.ClientSession, force: bool = False) -> dict[str, int]:
        """Run the coalescer + editorial brain over persisted queues. Caller must hold _poll_lock."""
        stats = {"evaluated": 0, "ignored": 0, "minor_buffered": 0, "editorial_posts": 0}
        now = time.time()
        pending = self.state.get_pending_events()
        if pending and (force or self._coalesce_ready(pending, now)):
            stats["evaluated"] = len(pending)
            decision = await self._ask_brain(session, pending, self._recent_posts_for_brain())
            if decision is None:
                pass  # keep queued; retry on next cycle
            elif decision.action == "ignore":
                logger.info("Editorial brain ignored %d events: %s", len(pending), decision.reason)
                self.state.clear_pending_events(pending)
                stats["ignored"] = len(pending)
            elif decision.action == "minor_digest":
                self.state.add_pending_minor_events(pending, now=now)
                self.state.clear_pending_events(pending)
                stats["minor_buffered"] = len(pending)
            else:
                stats["editorial_posts"] += await self._publish_major(session, decision, pending)
                self.state.clear_pending_events(pending)

        minors = self.state.get_pending_minor_events()
        if minors and (force or self._minor_flush_due(minors, time.time())):
            stats["editorial_posts"] += await self._flush_minor_digest(session, minors)
        return stats

    async def _edit_status_safe(self, msg: Message, text: str) -> None:
        try:
            await msg.edit_text(text)
        except TelegramRetryAfter as exc:
            logger.warning("Telegram rate limit editing status (retry_after=%s)", exc.retry_after)
        except Exception as exc:
            logger.debug("Status edit skipped: %s", exc)

    async def _send_document_safe(
        self,
        chat_id: str | int,
        document: FSInputFile,
        caption: str,
        reply_markup: InlineKeyboardMarkup,
        disable_notification: bool = False,
    ) -> Message:
        try:
            return await self.bot.send_document(
                chat_id=chat_id,
                document=document,
                caption=caption,
                reply_markup=reply_markup,
                disable_notification=disable_notification,
            )
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 1)
            return await self.bot.send_document(
                chat_id=chat_id,
                document=document,
                caption=caption,
                reply_markup=reply_markup,
                disable_notification=disable_notification,
            )

    async def process_and_send_patch(
        self,
        session: aiohttp.ClientSession,
        patch: DotaPatch,
        target_chat_id: str | int,
        pin: bool = True,
    ) -> Path:
        p_name = html.escape(patch.patch_name[:80].upper())
        p_num = html.escape(patch.patch_number[:40])
        status_msg = await self.bot.send_message(
            chat_id=target_chat_id,
            text=(
                f"⏳ <b>ПАТЧ {p_name}:</b> загружаю данные героев и предметов...\n"
                f"<blockquote>Скоро выйдет подробная статья в Telegram, а затем полная HTML-страница.</blockquote>"
            ),
        )

        await self.assets.ensure_loaded(session)
        await self._edit_status_safe(
            status_msg,
            f"🤔 <b>ПАТЧ {p_name}:</b> пишу подробную статью-обзор для Telegram...",
        )

        # Stage 1: Fast rich Telegram article first
        article = await self.translator.generate_patch_article_ru(session, patch.raw_data, self.assets)
        article_text = format_patch_article_html(
            article,
            route_name=self.translator.last_used_route,
            max_len=4096,
        )
        msg_key = f"patch_{patch.patch_number}"
        article_msg = await self.bot.send_message(
            chat_id=target_chat_id,
            text=article_text,
            reply_markup=self.build_feedback_keyboard(msg_key),
        )

        # Stage 2: Full translation + standalone HTML page with live emoji progress
        emojis = ("⏳", "🤔", "🙏")
        step_counter = 0

        async def on_progress(done: int, total: int, route_used: str) -> None:
            nonlocal step_counter
            emo = emojis[step_counter % len(emojis)]
            step_counter += 1
            await self._edit_status_safe(
                status_msg,
                f"{emo} <b>ПАТЧ {p_name}:</b> перевожу детали для HTML-страницы ({done}/{total})...\n"
                f"<code>{html.escape(route_used[:80])}</code>",
            )

        await self._edit_status_safe(
            status_msg,
            f"🙏 <b>ПАТЧ {p_name}:</b> статья вышла! Перевожу полный патчноут для HTML-страницы...",
        )
        translated = await self.translator.translate_patch_data(
            session,
            patch.raw_data,
            progress_cb=on_progress,
        )
        tg_pages, tg_total = await self.telegraph.publish_patch(session, translated, self.assets)

        tg_url_buttons: list[tuple[str, str]] = []
        if tg_pages:
            if len(tg_pages) == 1:
                tg_url_buttons = [("📖 Открыть в Telegraph", tg_pages[0][1])]
            else:
                tg_url_buttons = [
                    (f"📖 Telegraph ({idx}/{len(tg_pages)})", u) for idx, (_, u) in enumerate(tg_pages[:4], 1)
                ]

        tg_links_block = ""
        if tg_pages:
            links = [f'• <a href="{html.escape(u, quote=True)}">{html.escape(t)}</a>' for t, u in tg_pages]
            tg_header = (
                "📖 <b>Полный патч в Telegraph (Instant View):</b>\n"
                if len(tg_pages) == tg_total
                else f"⚠️ <b>Патч в Telegraph (опубликовано {len(tg_pages)} из {tg_total} частей):</b>\n"
            )
            tg_links_block = f"\n\n{tg_header}" + "\n".join(links)
            # Update the earlier Telegram article with the Telegraph Instant View links
            final_article = article_text.replace(
                "⏳ <i>Полная HTML-версия патча уже готовится...</i>",
                tg_header + "\n".join(links),
            )
            if len(final_article) <= 4096:
                try:
                    await article_msg.edit_text(
                        final_article,
                        reply_markup=self.build_feedback_keyboard(msg_key, url_buttons=tg_url_buttons or None),
                        disable_web_page_preview=True,
                    )
                except Exception:
                    pass

        heroes_cnt = len(patch.raw_data.get("heroes", []))
        items_cnt = len(patch.raw_data.get("items", []))
        _, badge_en, _ = classify_patch_kind(patch.patch_number, heroes_cnt)
        route_info = f"\nМодель: <code>{html.escape(self.translator.last_used_route[:80])}</code>" if self.translator.last_used_route else ""
        base_caption = (
            f"📜 <b>{badge_en} · ПАТЧ {p_name} (HTML / RU)</b>\n"
            f"<blockquote>Изменено героев: <b>{heroes_cnt}</b> · предметов: <b>{items_cnt}</b></blockquote>"
            f"{route_info}\n"
            f"Официальная ссылка: https://www.dota2.com/patches/{p_num}"
        )
        if tg_links_block and len(base_caption) + len(tg_links_block) <= 1024:
            caption = base_caption + tg_links_block
        else:
            caption = base_caption
        msg_key = f"patch_{patch.patch_number}"
        async with self._file_lock:
            html_path = self.renderer.render_patch(translated)
            doc_msg = await self._send_document_safe(
                chat_id=target_chat_id,
                document=FSInputFile(html_path),
                caption=caption,
                reply_markup=self.build_feedback_keyboard(msg_key, url_buttons=tg_url_buttons or None),
            )
        if tg_pages and len(tg_pages) == tg_total:
            self.state.save_patch_library_entry(
                patch_number=patch.patch_number,
                patch_name=patch.patch_name,
                badge=badge_en,
                heroes_count=heroes_cnt,
                items_count=items_cnt,
                telegraph_pages=tg_pages,
                html_path=str(html_path),
                updated_at=time.time(),
            )
        if pin:
            await self._pin_safe(target_chat_id, doc_msg.message_id)
        if str(target_chat_id) == str(self.settings.telegram_chat_id):
            patch_topic = f"patch_{_slugify(patch.patch_number or patch.patch_name)}"
            patch_headline = str(article.get("headline") or f"ПАТЧ {patch.patch_name}").strip().upper()
            patch_bullets = [
                b
                for b in (
                    str(article.get("tldr") or "").strip(),
                    f"Официальный патч Dota 2 {patch.patch_name} (героев: {heroes_cnt}, предметов: {items_cnt})",
                )
                if b
            ]
            self._record_editorial_post(patch_topic, patch_headline, patch_bullets, time.time())
        await self._edit_status_safe(
            status_msg,
            f"✅ <b>ПАТЧ {p_name}:</b> статья и полная HTML-страница готовы!",
        )
        return html_path

    async def process_and_send_news_batch(
        self,
        session: aiohttp.ClientSession,
        items: list[DotaNewsItem],
        target_chat_id: str | int,
        pin: bool = True,
    ) -> Path:
        banner_url = ""
        tg_url: str | None = None
        if len(items) == 1:
            item = items[0]
            banner_url = str(getattr(item, "image_url", "") or "").strip()
            tr = await self.translator.translate_news_event(session, item.title, item.contents)
            tg_url = await self.telegraph.publish_news(
                session,
                title_ru=tr["title_ru"],
                subtitle_ru=tr["subtitle_ru"],
                body_html_ru=tr["body_html_ru"],
                source_url=item.url,
            )
            safe_url = item.url if item.url.strip().lower().startswith(("http://", "https://")) else "https://www.dota2.com/news"
            title_html = f"📣 <b>{html.escape(tr['title_ru'][:160].upper())}</b>\n\n"
            route_info = f"\nМодель: <code>{html.escape(self.translator.last_used_route[:80])}</code>" if self.translator.last_used_route else ""
            tg_line = f'\n📖 <a href="{html.escape(tg_url, quote=True)}">Читать в Telegraph (Instant View)</a>' if tg_url else ""
            link_html = f"{tg_line}{route_info}\n🔗 <a href=\"{html.escape(safe_url[:220])}\">Открыть оригинал</a>"
            raw_summary = tr["summary_ru"][: max(0, 960 - len(title_html) - len(link_html))]
            summary_escaped = html.escape(raw_summary) if raw_summary else ""
            while len(title_html) + len(summary_escaped) + len(link_html) + 45 > 1024 and len(raw_summary) > 20:
                raw_summary = raw_summary[: int(len(raw_summary) * 0.8)]
                summary_escaped = html.escape(raw_summary)
            quote_block = f"<blockquote expandable>{summary_escaped}</blockquote>" if summary_escaped else ""
            caption = f"{title_html}{quote_block}{link_html}"
            msg_key = f"news_{item.gid}"
        else:
            translated_parts: list[dict[str, str]] = []
            for item in items:
                if not banner_url and getattr(item, "image_url", ""):
                    banner_url = str(item.image_url).strip()
                tr = await self.translator.translate_news_event(session, item.title, item.contents)
                safe_url = item.url if item.url.strip().lower().startswith(("http://", "https://")) else "https://www.dota2.com/news"
                translated_parts.append({**tr, "url": safe_url})

            combined_body = "\n".join(
                f"<h3>{idx}. {html.escape(part['title_ru'])}</h3>\n"
                f"{part['body_html_ru']}\n"
                f"<p><a href=\"{html.escape(part['url'], quote=True)}\">Оригинал новости</a></p>"
                for idx, part in enumerate(translated_parts, 1)
            )
            digest_gid = f"digest_{items[0].gid}_{len(items)}"
            digest_title = f"Дайджест обновлений Dota 2 ({len(items)} новостей)"
            tg_url = await self.telegraph.publish_news(
                session,
                title_ru=digest_title,
                subtitle_ru="Сводка всех новых официальных анонсов и событий",
                body_html_ru=combined_body,
                source_url=translated_parts[-1]["url"],
            )

            title_html = f"📣 <b>БОЛЬШОЕ ОБНОВЛЕНИЕ DOTA 2 ({len(items)} НОВОСТЕЙ)</b>\n\n"
            tg_line = f'\n📖 <a href="{html.escape(tg_url, quote=True)}">Читать в Telegraph (Instant View)</a>' if tg_url else ""
            route_info = f"{tg_line}\nМодель: <code>{html.escape(self.translator.last_used_route[:80])}</code>" if self.translator.last_used_route else tg_line
            raw_budget = max(80, 820 - len(title_html) - len(route_info))
            per_item = max(40, raw_budget // len(translated_parts))
            bullets = []
            used_chars = 0
            for idx, part in enumerate(translated_parts, 1):
                line = f"{idx}. {part['title_ru']}: {part['summary_ru']}"[:per_item]
                if used_chars + len(line) + 1 > raw_budget:
                    break
                bullets.append(html.escape(line))
                used_chars += len(line) + 1
            body_preview = "\n".join(bullets)
            while len(title_html) + len(body_preview) + len(route_info) + 45 > 1024 and len(bullets) > 1:
                bullets.pop()
                body_preview = "\n".join(bullets)
            caption = f"{title_html}<blockquote expandable>{body_preview}</blockquote>{route_info}"
            msg_key = digest_gid

        news_url_buttons = [("📖 Открыть в Telegraph", tg_url)] if tg_url else None
        keyboard = self.build_feedback_keyboard(msg_key, url_buttons=news_url_buttons)

        photo_msg: Message | None = None
        if banner_url:
            photo_msg = await self._send_photo_safe(
                chat_id=target_chat_id,
                photo_url=banner_url,
                caption=caption,
                reply_markup=keyboard,
            )

        async with self._file_lock:
            if len(items) == 1:
                html_path = self.renderer.render_news(
                    gid=item.gid,
                    title_ru=tr["title_ru"],
                    subtitle_ru=tr["subtitle_ru"],
                    body_html_ru=tr["body_html_ru"],
                    source_url=item.url,
                    timestamp=item.date,
                    slug_hint=item.title,
                )
            else:
                html_path = self.renderer.render_news(
                    gid=digest_gid,
                    title_ru=digest_title,
                    subtitle_ru="Сводка всех новых официальных анонсов и событий",
                    body_html_ru=combined_body,
                    source_url=translated_parts[-1]["url"],
                    timestamp=items[-1].date,
                    slug_hint=f"dota2_digest_{items[-1].title}",
                )
            if photo_msg is not None:
                # Banner card already delivered the rich summary + Telegraph button; attach HTML quietly
                doc_caption = "📄 <b>HTML-версия новости (RU)</b>"
                try:
                    await self._send_document_safe(
                        chat_id=target_chat_id,
                        document=FSInputFile(html_path),
                        caption=doc_caption,
                        reply_markup=InlineKeyboardMarkup(
                            inline_keyboard=[[InlineKeyboardButton(text="📖 Открыть в Telegraph", url=tg_url)]]
                        ) if tg_url else self.build_feedback_keyboard(msg_key),
                        disable_notification=True,
                    )
                except Exception as exc:
                    logger.warning("Supplementary HTML document send failed (banner card already delivered): %s", exc)
                primary_msg = photo_msg
            else:
                primary_msg = await self._send_document_safe(
                    chat_id=target_chat_id,
                    document=FSInputFile(html_path),
                    caption=caption,
                    reply_markup=keyboard,
                )
        if pin:
            await self._pin_safe(target_chat_id, primary_msg.message_id)
        if str(target_chat_id) == str(self.settings.telegram_chat_id):
            if len(items) == 1:
                news_topic = f"news_{_slugify(item.gid or item.title)}"
                news_headline = str(tr.get("title_ru") or item.title).strip().upper()
                news_bullets = [
                    b
                    for b in (
                        str(tr.get("subtitle_ru") or "").strip(),
                        str(tr.get("summary_ru") or "").strip(),
                        item.title.strip(),
                    )
                    if b
                ]
                self._record_editorial_post(news_topic, news_headline, news_bullets, time.time())
            else:
                news_topic = f"news_{_slugify(digest_gid)}"
                news_bullets = [
                    f"{part['title_ru']}: {part['summary_ru'][:120]}"
                    for part in translated_parts
                    if part.get("title_ru") or part.get("summary_ru")
                ]
                self._record_editorial_post(news_topic, digest_title.upper(), news_bullets, time.time())
        return html_path

    async def run_poll_cycle(self, session: aiohttp.ClientSession) -> dict[str, int]:
        async with self._poll_lock:
            ingest = await self._ingest_sources(session)
            pipeline = {"evaluated": 0, "ignored": 0, "minor_buffered": 0, "editorial_posts": 0}
            try:
                pipeline = await self._process_event_pipeline(session)
            except Exception as exc:
                # Events stay persisted in state.json and are retried next cycle; patches/news still run
                logger.exception("Editorial pipeline failed (events kept queued): %s", exc)

            patches = await self.dota_monitor.poll_patches(session)
            sent_patches = 0
            for p in patches:
                await self.process_and_send_patch(session, p, self.settings.telegram_chat_id, pin=True)
                self.state.mark_patch_seen(p.patch_number)
                sent_patches += 1

            news = await self.dota_monitor.poll_news(session)
            sent_news = 0
            if news:
                await self.process_and_send_news_batch(session, news, self.settings.telegram_chat_id)
                for n in news:
                    self.state.mark_news_seen(n.gid)
                sent_news = len(news)

            return {
                "commits": ingest["commits"],
                "channel_posts": ingest["channel_posts"],
                "queued": ingest["queued"],
                "editorial_posts": pipeline["editorial_posts"],
                "patches": sent_patches,
                "news": sent_news,
            }

    async def monitor_loop(self, session: aiohttp.ClientSession) -> None:
        logger.info("Starting monitor loop (interval=%ds)...", self.settings.poll_interval_seconds)
        while True:
            try:
                await self.run_poll_cycle(session)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Unhandled error in monitor loop: %s", exc)
            await asyncio.sleep(self.settings.poll_interval_seconds)

    # --- Telegram command handlers ---

    async def cmd_start(self, message: Message) -> None:
        await message.answer(
            "<b>Dota 2 Patch &amp; Client Monitor Bot</b>\n\n"
            "Что я умею:\n"
            "• Отслеживаю коммиты в <code>muk-as/DOTA2_CLIENT</code> и <code>muk-as/DOTA2_WEB</code>, "
            "а также датамайн-каналы <code>t.me/DataVPK</code> и <code>t.me/DataVPKchanges</code>\n"
            "• LLM-редактор объединяет все источники в ОДИН осмысленный пост: шум игнорируется, "
            "мелочи собираются в спокойный дайджест, закрепляются только по-настоящему крупные события\n"
            "• Перевожу патчи и новости Dota 2 на русский через LLM и собираю HTML-страницу в стиле dota2.com\n\n"
            "Команды:\n"
            "/status — статус мониторинга и очередей\n"
            "/check_now — проверить обновления прямо сейчас\n"
            "/brain_flush — (админ) немедленно отдать очередь событий LLM-редактору\n"
            "/patch [версия] — перевести и сгенерировать HTML для патча (например <code>/patch 7.42a</code>)\n"
            "/patches — библиотека уже переведённых патчей с кнопками Telegraph\n"
            "/news [число] — перевести и опубликовать последние новости с сайта Dota 2 (например <code>/news 2</code>)"
        )

    async def cmd_status(self, message: Message) -> None:
        if not self._is_authorized(message):
            await message.answer("⛔ Недостаточно прав для выполнения этой команды.")
            return
        commits = self.state.data.get("last_commits", {})
        patches = self.state.data.get("seen_patches", [])
        latest_patch = patches[-1] if patches else "не определён"
        routes = self.settings.llm_routes
        if routes:
            top_routes = ", ".join(f"{r.provider}/{r.model}" for r in routes[:4])
            llm_status = f"{len(routes)} маршр. ({top_routes}...)"
        else:
            llm_status = "нет ключей"
        now = time.time()
        pending = self.state.get_pending_events()
        minors = self.state.get_pending_minor_events()
        minor_since = self.state.get_pending_minor_since()
        lines = [
            "<b>Статус бота</b>",
            f"• Целевой чат: <code>{html.escape(self.settings.telegram_chat_id)}</code>",
            f"• Авто-закрепление: <b>{'вкл' if self.settings.auto_pin_enabled else 'выкл'}</b>",
            f"• LLM: <code>{html.escape(llm_status)}</code>",
            f"• Последний известный патч: <b>{html.escape(str(latest_patch))}</b>",
            "• Последние коммиты:",
        ]
        for repo, sha in list(commits.items())[:10]:
            lines.append(f"  - <code>{html.escape(str(repo))}</code>: <code>{html.escape(str(sha)[:7])}</code>")
        lines.append("• Telegram-каналы (последний пост):")
        for channel in self.settings.channel_list[:10]:
            cursor = self.state.get_last_channel_post(channel)
            lines.append(
                f"  - <code>{html.escape(channel)}</code>: <code>{'#' + str(cursor) if cursor is not None else 'не задан'}</code>"
            )
        lines.append(
            f"• Очередь LLM-редактора: <b>{len(pending)}</b> событий "
            f"(тишина {self.settings.event_coalesce_quiet_seconds}с / макс. {self.settings.event_coalesce_max_wait_seconds}с)"
        )
        minor_age = f", копится {int((now - minor_since) // 60)} мин." if minors and minor_since else ""
        lines.append(
            f"• Мелкие для дайджеста: <b>{len(minors)}</b>/{self.settings.minor_digest_max_commits}"
            f" (раз в {self.settings.minor_digest_interval_seconds // 60} мин.{minor_age})"
        )
        active_major = self.state.get_active_post("major")
        if active_major:
            left = self.settings.major_merge_window_seconds - (now - float(active_major.get("started_at", 0.0)))
            if left > 0:
                lines.append(f"• Активный крупный пост (live-edit): ещё <b>{int(left // 60)}</b> мин.")
        recent = self.state.get_recent_editorial_posts()
        if recent:
            lines.append(f"• Последний редакционный пост: <i>{html.escape(str(recent[-1].get('headline', ''))[:120])}</i>")
        # Bounded: <=10 repos, <=10 channels, short escaped fields -> always far below 4096 chars
        await message.answer("\n".join(lines))

    def _can_run_admin_command(self, message: Message) -> bool:
        if self.settings.admin_ids:
            return self._is_admin(message)
        return self._is_authorized(message)

    async def cmd_brain_flush(self, message: Message) -> None:
        if not self._can_run_admin_command(message):
            await message.answer("⛔ Команда доступна только администраторам.")
            return
        assert self._http_session is not None
        pending_n = len(self.state.get_pending_events())
        minor_n = len(self.state.get_pending_minor_events())
        if not pending_n and not minor_n:
            await message.answer("🧠 Очереди пусты — LLM-редактору нечего оценивать.")
            return
        if self._poll_lock.locked():
            await message.answer("Проверка уже выполняется, подождите...")
            return
        await message.answer(
            f"🧠 Отдаю LLM-редактору: событий — <b>{pending_n}</b>, мелких в дайджесте — <b>{minor_n}</b>..."
        )
        try:
            async with self._poll_lock:
                stats = await self._process_event_pipeline(self._http_session, force=True)
            await message.answer(
                f"✅ Готово: опубликовано/обновлено постов — <b>{stats['editorial_posts']}</b>, "
                f"проигнорировано — <b>{stats['ignored']}</b>, "
                f"отправлено в дайджест — <b>{stats['minor_buffered']}</b>."
            )
        except Exception as exc:
            logger.exception("Failed /brain_flush command: %s", exc)
            await message.answer("❌ Ошибка LLM-редактора, события остались в очереди.")

    async def cmd_check_now(self, message: Message) -> None:
        if not self._is_authorized(message):
            await message.answer("⛔ Недостаточно прав для выполнения этой команды.")
            return
        assert self._http_session is not None
        if self._poll_lock.locked():
            await message.answer("Проверка уже выполняется, подождите...")
            return
        await message.answer("Проверяю обновления...")
        try:
            stats = await self.run_poll_cycle(self._http_session)
            await message.answer(
                f"Готово: коммитов — <b>{stats['commits']}</b>, "
                f"постов DataVPK — <b>{stats['channel_posts']}</b>, "
                f"в очереди редактора — <b>{len(self.state.get_pending_events())}</b>, "
                f"редакционных постов — <b>{stats['editorial_posts']}</b>, "
                f"патчей — <b>{stats['patches']}</b>, "
                f"новостей — <b>{stats['news']}</b>."
            )
        except Exception as exc:
            logger.exception("Failed /check_now command: %s", exc)
            await message.answer("❌ Ошибка при проверке обновлений, попробуй позже.")

    async def cmd_patches(self, message: Message) -> None:
        """Show library of already translated patches with direct Telegraph Instant View buttons."""
        entries = self.state.list_patch_library(limit=15)
        if not entries:
            await message.answer(
                "📚 <b>БИБЛИОТЕКА ПАТЧЕЙ ПУСТА</b>\n\n"
                "Пока нет сохранённых переводов. Напиши <code>/patch</code>, чтобы перевести актуальный патч — "
                "он сразу появится здесь с кнопкой «📖 Открыть в Telegraph»."
            )
            return

        lines = ["📚 <b>БИБЛИОТЕКА ГОТОВЫХ ПАТЧЕЙ DOTA 2</b>", "━━━━━━━━━━━━━━━━━━━━"]
        btn_rows: list[list[InlineKeyboardButton]] = []
        row_buf: list[InlineKeyboardButton] = []

        for entry in entries:
            p_name = str(entry.get("patch_name") or entry.get("patch_number") or "?")
            badge = str(entry.get("badge") or "").strip()
            heroes_c = int(entry.get("heroes_count", 0))
            items_c = int(entry.get("items_count", 0))
            pages = [p for p in (entry.get("telegraph_pages") or []) if isinstance(p, dict) and p.get("url")]
            badge_tag = f"[{html.escape(badge)}] " if badge else ""
            valid_pages = [
                p for p in pages if str(p.get("url", "")).lower().startswith(("http://", "https://"))
            ]
            parts_links = ""
            if len(valid_pages) > 1:
                p_links = " · ".join(
                    f'<a href="{html.escape(str(p["url"]), quote=True)}">ч.{idx}</a>'
                    for idx, p in enumerate(valid_pages[:6], 1)
                )
                parts_links = f" ({p_links})"
            lines.append(
                f"• {badge_tag}<b>Патч {html.escape(p_name.upper())}</b> "
                f"— героев: {heroes_c}, предметов: {items_c}{parts_links}"
            )
            if valid_pages:
                first_url = str(valid_pages[0]["url"])
                row_buf.append(
                    InlineKeyboardButton(
                        text=f"📖 Патч {p_name}"[:48],
                        url=first_url,
                    )
                )
                if len(row_buf) == 2:
                    btn_rows.append(row_buf)
                    row_buf = []
        if row_buf:
            btn_rows.append(row_buf)

        lines.append("\n<i>Нажми на кнопку ниже, чтобы мгновенно открыть полный перевод в Telegraph!</i>")
        kb = InlineKeyboardMarkup(inline_keyboard=btn_rows) if btn_rows else None
        await message.answer("\n".join(lines), reply_markup=kb, disable_web_page_preview=True)

    async def cmd_patch(self, message: Message, command: CommandObject) -> None:
        raw_args = (command.args or "").strip().split()
        force_retranslate = False
        if raw_args and raw_args[-1].lower() == "force" and self._is_admin(message):
            force_retranslate = True
            raw_args = raw_args[:-1]
        requested_ver = " ".join(raw_args).strip()

        assert self._http_session is not None
        try:
            version = requested_ver
            if not version:
                version = await self.dota_monitor.get_latest_patch_version(self._http_session) or ""
            if not version:
                await message.answer("Не удалось определить версию патча.")
                return

            # Serve cached translation from patch_library instantly without LLM spend or cooldown!
            if not force_retranslate:
                cached = self.state.get_patch_library_entry(version)
                if cached and cached.get("telegraph_pages"):
                    pages = [
                        (str(p.get("title", f"Патч {version}")), str(p["url"]))
                        for p in cached["telegraph_pages"]
                        if isinstance(p, dict) and p.get("url")
                    ]
                    if pages:
                        p_name = html.escape(str(cached.get("patch_name") or version).upper())
                        badge = html.escape(str(cached.get("badge") or "PATCH"))
                        h_cnt = int(cached.get("heroes_count", 0))
                        i_cnt = int(cached.get("items_count", 0))
                        links = "\n".join(
                            f'• <a href="{html.escape(u, quote=True)}">{html.escape(t[:100])}</a>' for t, u in pages[:10]
                        )
                        url_btns = (
                            [("📖 Открыть в Telegraph", pages[0][1])]
                            if len(pages) == 1
                            else [(f"📖 Telegraph ({idx}/{len(pages)})", u) for idx, (_, u) in enumerate(pages[:4], 1)]
                        )
                        msg_key = f"patch_{cached.get('patch_number', version)}"
                        card = (
                            f"📜 <b>{badge} · ПАТЧ {p_name} (ИЗ БИБЛИОТЕКИ)</b>\n"
                            f"━━━━━━━━━━━━━━━━━━━━\n"
                            f"<blockquote>Изменено героев: <b>{h_cnt}</b> · предметов: <b>{i_cnt}</b></blockquote>\n\n"
                            f"📖 <b>Полный патч в Telegraph (Instant View):</b>\n{links}"
                        )
                        html_path_str = str(cached.get("html_path", "") or "")
                        kb = self.build_feedback_keyboard(msg_key, url_buttons=url_btns)
                        if html_path_str and Path(html_path_str).exists() and len(card) <= 1024:
                            await self._send_document_safe(
                                chat_id=message.chat.id,
                                document=FSInputFile(Path(html_path_str)),
                                caption=card,
                                reply_markup=kb,
                            )
                        else:
                            await message.answer(card, reply_markup=kb, disable_web_page_preview=True)
                        return

            remaining = self._check_cooldown(message, "patch")
            if remaining > 0:
                await message.answer(f"⏳ Подожди ещё <b>{remaining} сек.</b> перед повторным вызовом <code>/patch</code>.")
                return

            patch = await self.dota_monitor.fetch_patch_details(self._http_session, version)
            if not patch:
                await message.answer(f"Патч <code>{html.escape(version)}</code> не найден.")
                return

            latest_ver = await self.dota_monitor.get_latest_patch_version(self._http_session)
            in_target_group = str(message.chat.id) == str(self.settings.telegram_chat_id)
            should_pin = in_target_group and (not latest_ver or patch.patch_number == latest_ver)
            async with self._translate_sem:
                await self.process_and_send_patch(
                    self._http_session,
                    patch,
                    target_chat_id=message.chat.id,
                    pin=should_pin,
                )
        except Exception as exc:
            logger.exception("Failed /patch command: %s", exc)
            await message.answer("❌ Не удалось обработать патч, попробуй позже.")

    async def cmd_news(self, message: Message, command: CommandObject) -> None:
        remaining = self._check_cooldown(message, "news")
        if remaining > 0:
            await message.answer(f"⏳ Подожди ещё <b>{remaining} сек.</b> перед повторным вызовом <code>/news</code>.")
            return
        assert self._http_session is not None
        arg = (command.args or "").strip()
        count = int(arg) if arg.isdigit() else 1
        count = min(max(count, 1), 5)

        status_msg = await message.answer(f"⏳ Загружаю и перевожу последние новости Dota 2 ({count})...")
        items = await self.dota_monitor.fetch_latest_news(self._http_session, count=count)
        if not items:
            await self._edit_status_safe(status_msg, "Не удалось найти официальные новости Dota 2.")
            return

        await self._edit_status_safe(status_msg, f"🤔 Перевожу {len(items)} новост(ь/и) и собираю HTML-страницу...")
        try:
            async with self._translate_sem:
                await self.process_and_send_news_batch(
                    self._http_session,
                    items,
                    target_chat_id=message.chat.id,
                    pin=False,
                )
            await self._edit_status_safe(status_msg, "✅ Готово!")
        except Exception as exc:
            logger.exception("Failed /news command: %s", exc)
            await self._edit_status_safe(status_msg, "❌ Не удалось отправить новости, попробуй позже.")

    async def _start_health_server(self) -> web.AppRunner | None:
        port_raw = os.environ.get("PORT", "").strip()
        if not port_raw.isdigit():
            return None
        app = web.Application()
        app.router.add_get("/", lambda _: web.Response(text="ok"))
        app.router.add_get("/health", lambda _: web.Response(text="ok"))
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", int(port_raw))
        await site.start()
        logger.info("Healthcheck HTTP server listening on port %s", port_raw)
        return runner

    async def start(self) -> None:
        health_runner = await self._start_health_server()
        async with aiohttp.ClientSession() as session:
            self._http_session = session
            # Seed initial state on startup without crashing if an upstream API is temporarily down
            try:
                await self.run_poll_cycle(session)
            except Exception as exc:
                logger.warning("Initial poll cycle failed (will retry in monitor loop): %s", exc)
            monitor_task = asyncio.create_task(self.monitor_loop(session))
            try:
                await self.dp.start_polling(self.bot)
            finally:
                monitor_task.cancel()
                await asyncio.gather(monitor_task, return_exceptions=True)
                await self.bot.session.close()
                if health_runner:
                    await health_runner.cleanup()
