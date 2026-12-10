import asyncio
import html
import logging
import os
from pathlib import Path
import time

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
from bot.services.dota_assets import DotaAssets
from bot.services.html_renderer import HtmlRenderer, classify_patch_kind
from bot.services.llm_translator import LLMTranslator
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


def format_repo_change(change: RepoChange) -> str:
    badge = "🚨 <b>КРУПНОЕ ИЗМЕНЕНИЕ В КЛИЕНТЕ</b>" if change.is_major else "📦 <b>ОБНОВЛЕНИЕ КЛИЕНТА / ВЕБА</b>"
    msg_escaped = html.escape(_first_line(change.message)[:240])
    diff_line = f"\n📝 <b>Что изменилось:</b> <code>{html.escape(change.diff_summary[:300])}</code>" if change.diff_summary else ""
    reason_line = f"\n⚠️ <b>Причина:</b> {html.escape(change.major_reason[:120])}" if change.major_reason else ""

    header = (
        f"{badge}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"{html.escape(change.category_tag)} · <b>{html.escape(change.repo.upper())}</b>\n"
        f"<blockquote>{msg_escaped}</blockquote>"
        f"{diff_line}\n"
        f"📁 Файлов: <b>{change.files_changed}</b> · "
        f"🔗 <a href=\"{html.escape(change.html_url)}\">Изменения ({change.short_sha})</a>"
        f"{reason_line}"
    )

    files_lines: list[str] = []
    if change.file_names:
        for fname in change.file_names[:8]:
            candidate = f"• <code>{html.escape(fname[:160])}</code>"
            projected_len = len(header) + len("\n\n<blockquote expandable><b>Файлы:</b>\n</blockquote>") + sum(len(x) + 1 for x in files_lines) + len(candidate) + 40
            if projected_len > 3950:
                break
            files_lines.append(candidate)

    files_preview = ""
    if files_lines:
        extra = f"\n… и ещё {max(0, change.files_changed - len(files_lines))}" if change.files_changed > len(files_lines) else ""
        files_preview = "\n\n<blockquote expandable><b>Затронутые файлы:</b>\n" + "\n".join(files_lines) + extra + "</blockquote>"

    result = header + files_preview
    if len(result) > 4096:
        return header
    return result


def format_minor_changes_digest(changes: list[RepoChange], llm_summary: str = "") -> str:
    """Group multiple minor GitHub commits into one compact, readable Telegram post."""
    links = " · ".join(
        f'<a href="{html.escape(c.html_url, quote=True)}">{html.escape(c.short_sha)}</a>' for c in changes[:8]
    )
    if llm_summary.strip():
        header = f"📦 <b>МЕЛКИЕ ОБНОВЛЕНИЯ DOTA 2 ({len(changes)})</b>\n━━━━━━━━━━━━━━━━━━━━\n"
        footer = f"\n\n🔗 {links}"
        raw_sum = llm_summary.strip()[: max(200, 3800 - len(header) - len(footer))]
        escaped = html.escape(raw_sum)
        while len(header) + len(escaped) + len(footer) + 30 > 4096 and len(raw_sum) > 100:
            raw_sum = raw_sum[: int(len(raw_sum) * 0.85)]
            escaped = html.escape(raw_sum)
        return f"{header}<blockquote>{escaped}</blockquote>{footer}"

    lines: list[str] = []
    used = 0
    for ch in changes[:15]:
        first_line = _first_line(ch.message)[:80]
        summary = ch.diff_summary or first_line
        entry = (
            f"• <b>{html.escape(ch.category_tag)}</b> — {html.escape(summary[:140])} "
            f"(<a href=\"{html.escape(ch.html_url)}\">{ch.short_sha}</a>)"
        )
        if used + len(entry) + 1 > 3600:
            break
        lines.append(entry)
        used += len(entry) + 1
    if len(changes) > len(lines):
        lines.append(f"… и ещё {len(changes) - len(lines)} обновлений")
    body = "\n".join(lines)
    return (
        f"📦 <b>МЕЛКИЕ ОБНОВЛЕНИЯ DOTA 2 ({len(changes)})</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<blockquote>{body}</blockquote>"
    )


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
        self._minor_buffer: list[RepoChange] = []
        self._minor_window_start: float = 0.0
        self._active_minor_msg_id: int | None = None
        self._active_minor_changes: list[RepoChange] = []
        self._active_minor_started_at: float = 0.0

        self._active_major_msg_id: int | None = None
        self._active_major_changes: list[RepoChange] = []
        self._active_major_started_at: float = 0.0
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
        self.router.message.register(self.cmd_patch, Command("patch", "latest_patch"))
        self.router.message.register(self.cmd_news, Command("news", "latest_news"))
        self.router.callback_query.register(self.on_feedback, F.data.startswith("fb:"))

    def build_feedback_keyboard(self, msg_key: str) -> InlineKeyboardMarkup:
        likes, dislikes = self.state.get_feedback_counts(msg_key)
        return InlineKeyboardMarkup(
            inline_keyboard=[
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
            ]
        )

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
            try:
                await callback.message.edit_reply_markup(
                    reply_markup=self.build_feedback_keyboard(msg_key)
                )
            except Exception:
                pass

    async def _pin_safe(self, chat_id: str | int, message_id: int) -> None:
        if not self.settings.auto_pin_enabled:
            return
        try:
            await self.bot.pin_chat_message(
                chat_id=chat_id,
                message_id=message_id,
                disable_notification=False,
            )
        except Exception as exc:
            logger.warning("Could not pin message %s in %s: %s", message_id, chat_id, exc)

    async def _build_major_summary_text(self, session: aiohttp.ClientSession, changes: list[RepoChange]) -> str:
        """Build 4096-safe HTML summary text for a batch of major changes."""
        summary = ""
        try:
            summary = await self.translator.summarize_client_updates_ru(session, changes)
        except Exception as exc:
            logger.warning("summarize_client_updates_ru failed: %s", exc)
        if not summary:
            lines = [
                f"• <b>{html.escape(c.category_tag)}</b>: {html.escape(c.major_reason or c.diff_summary or _first_line(c.message)[:100])}"
                for c in changes[:8]
            ]
            summary = "\n".join(lines)

        links = " · ".join(
            f'<a href="{html.escape(c.html_url, quote=True)}">{html.escape(c.repo)} {c.short_sha}</a>' for c in changes[-6:]
        )
        header_line = f"🚨 <b>КРУПНОЕ ОБНОВЛЕНИЕ DOTA 2</b> (коммитов: {len(changes)})\n━━━━━━━━━━━━━━━━━━━━\n"
        links_line = f"\n\n🔗 {links}"
        raw_sum = summary[: max(200, 3800 - len(header_line) - len(links_line))]
        escaped_sum = html.escape(raw_sum)
        while len(header_line) + len(escaped_sum) + len(links_line) + 30 > 4096 and len(raw_sum) > 100:
            raw_sum = raw_sum[: int(len(raw_sum) * 0.85)]
            escaped_sum = html.escape(raw_sum)
        return f"{header_line}<blockquote>{escaped_sum}</blockquote>{links_line}"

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

    async def _send_major_summary(self, session: aiohttp.ClientSession, changes: list[RepoChange]) -> None:
        """Send or live-edit ONE pinned post merging consecutive major updates within major_merge_window_seconds."""
        now = time.monotonic()
        within_window = (
            self._active_major_msg_id is not None
            and (now - self._active_major_started_at) < self.settings.major_merge_window_seconds
        )
        merged_changes = list(changes)
        if within_window and self._active_major_msg_id is not None:
            seen = {(c.repo, c.sha) for c in self._active_major_changes}
            added = [c for c in changes if (c.repo, c.sha) not in seen]
            if not added:
                return
            merged_changes = [*self._active_major_changes, *added]
            text = await self._build_major_summary_text(session, merged_changes)
            if await self._edit_group_message_safe(self._active_major_msg_id, text):
                self._active_major_changes = merged_changes
                return
            self._active_major_msg_id = None

        text = await self._build_major_summary_text(session, merged_changes)
        msg = await self.bot.send_message(
            chat_id=self.settings.telegram_chat_id, text=text, disable_web_page_preview=True
        )
        self._active_major_msg_id = msg.message_id
        self._active_major_changes = merged_changes
        self._active_major_started_at = now
        await self._pin_safe(self.settings.telegram_chat_id, msg.message_id)

    async def flush_minor_buffer(
        self,
        session: aiohttp.ClientSession | None = None,
        force: bool = False,
    ) -> int:
        """Wait up to 10m to merge minor commits; live-edit active digest with LLM summary if more arrive."""
        now = time.monotonic()

        async def _render_minor_text(items: list[RepoChange]) -> str:
            llm_sum = ""
            if session is not None:
                try:
                    llm_sum = await self.translator.summarize_client_updates_ru(session, items)
                except Exception as exc:
                    logger.warning("Minor LLM summary failed: %s", exc)
            return format_minor_changes_digest(items, llm_summary=llm_sum)

        # If we already sent a digest in the current 10-min window and new minor commits arrived, live-edit it!
        if (
            self._minor_buffer
            and self._active_minor_msg_id is not None
            and (now - self._active_minor_started_at) < self.settings.minor_digest_interval_seconds
        ):
            seen = {(c.repo, c.sha) for c in self._active_minor_changes}
            added = [c for c in self._minor_buffer if (c.repo, c.sha) not in seen]
            if not added:
                self._minor_buffer.clear()
                self._minor_window_start = 0.0
                return 0
            merged_minor = [*self._active_minor_changes, *added]
            if await self._edit_group_message_safe(
                self._active_minor_msg_id,
                await _render_minor_text(merged_minor),
            ):
                self._active_minor_changes = merged_minor
                self._minor_buffer.clear()
                self._minor_window_start = 0.0
                return len(added)
            self._active_minor_msg_id = None

        buf = self._minor_buffer
        if not buf:
            return 0
        if self._minor_window_start == 0.0:
            self._minor_window_start = now

        due = (now - self._minor_window_start) >= self.settings.minor_digest_interval_seconds
        if not (force or due or len(buf) >= self.settings.minor_digest_max_commits):
            return 0

        batch = list(buf)
        msg = await self.bot.send_message(
            chat_id=self.settings.telegram_chat_id,
            text=await _render_minor_text(batch),
            disable_web_page_preview=True,
        )
        self._active_minor_msg_id = msg.message_id
        self._active_minor_changes = list(batch)
        self._active_minor_started_at = now
        self._minor_buffer.clear()
        self._minor_window_start = 0.0
        return len(batch)

    async def handle_repo_change(self, change: RepoChange) -> None:
        text = format_repo_change(change)
        msg = await self.bot.send_message(
            chat_id=self.settings.telegram_chat_id,
            text=text,
            disable_web_page_preview=True,
        )
        if change.is_major:
            await self._pin_safe(self.settings.telegram_chat_id, msg.message_id)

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
    ) -> Message:
        try:
            return await self.bot.send_document(
                chat_id=chat_id,
                document=document,
                caption=caption,
                reply_markup=reply_markup,
            )
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 1)
            return await self.bot.send_document(
                chat_id=chat_id,
                document=document,
                caption=caption,
                reply_markup=reply_markup,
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
        if pin:
            await self._pin_safe(target_chat_id, article_msg.message_id)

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
                        reply_markup=self.build_feedback_keyboard(msg_key),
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
                reply_markup=self.build_feedback_keyboard(msg_key),
            )
        if pin:
            await self._pin_safe(target_chat_id, doc_msg.message_id)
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
        if len(items) == 1:
            item = items[0]
            tr = await self.translator.translate_news_event(session, item.title, item.contents)
            html_path = self.renderer.render_news(
                gid=item.gid,
                title_ru=tr["title_ru"],
                subtitle_ru=tr["subtitle_ru"],
                body_html_ru=tr["body_html_ru"],
                source_url=item.url,
                timestamp=item.date,
                slug_hint=item.title,
            )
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
            html_path = self.renderer.render_news(
                gid=digest_gid,
                title_ru=digest_title,
                subtitle_ru="Сводка всех новых официальных анонсов и событий",
                body_html_ru=combined_body,
                source_url=translated_parts[-1]["url"],
                timestamp=items[-1].date,
                slug_hint=f"dota2_digest_{items[-1].title}",
            )

            title_html = f"📣 <b>БОЛЬШОЕ ОБНОВЛЕНИЕ DOTA 2 ({len(items)} НОВОСТЕЙ)</b>\n\n"
            route_info = f"\nМодель: <code>{html.escape(self.translator.last_used_route[:80])}</code>" if self.translator.last_used_route else ""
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
            msg = await self._send_document_safe(
                chat_id=target_chat_id,
                document=FSInputFile(html_path),
                caption=caption,
                reply_markup=self.build_feedback_keyboard(msg_key),
            )
        if pin:
            await self._pin_safe(target_chat_id, msg.message_id)
        return html_path

    async def run_poll_cycle(self, session: aiohttp.ClientSession) -> dict[str, int]:
        async with self._poll_lock:
            changes = await self.github_monitor.poll(session)
            sent_commits = 0
            # Keep chronological newest SHA per repo (changes is oldest -> newest)
            newest_sha_by_repo: dict[str, str] = {}
            for ch in changes:
                newest_sha_by_repo[ch.repo] = ch.sha

            major_changes = [c for c in changes if c.is_major]
            minor_changes = [c for c in changes if not c.is_major]

            if major_changes:
                await self._send_major_summary(session, major_changes)
                sent_commits += len(major_changes)

            if minor_changes:
                seen_minor = {(c.repo, c.sha) for c in self._minor_buffer}
                for c in minor_changes:
                    if (c.repo, c.sha) not in seen_minor:
                        self._minor_buffer.append(c)
                        seen_minor.add((c.repo, c.sha))
            sent_commits += await self.flush_minor_buffer(session=session)

            for repo, sha in newest_sha_by_repo.items():
                self.state.set_last_commit(repo, sha)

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

            return {"commits": sent_commits, "patches": sent_patches, "news": sent_news}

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
            "• Отслеживаю все коммиты в <code>muk-as/DOTA2_CLIENT</code> и <code>muk-as/DOTA2_WEB</code>\n"
            "• Автоматически закрепляю патчи и КРУПНЫЕ изменения в группе\n"
            "• Перевожу патчи и новости Dota 2 на русский через LLM и собираю HTML-страницу в стиле dota2.com\n\n"
            "Команды:\n"
            "/status — статус мониторинга\n"
            "/check_now — проверить обновления прямо сейчас\n"
            "/patch [версия] — перевести и сгенерировать HTML для патча (например <code>/patch 7.42a</code>)\n"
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
        lines = [
            "<b>Статус бота</b>",
            f"• Целевой чат: <code>{html.escape(self.settings.telegram_chat_id)}</code>",
            f"• Авто-закрепление: <b>{'вкл' if self.settings.auto_pin_enabled else 'выкл'}</b>",
            f"• LLM: <code>{html.escape(llm_status)}</code>",
            f"• Последний известный патч: <b>{html.escape(str(latest_patch))}</b>",
            "• Последние коммиты:",
        ]
        for repo, sha in commits.items():
            lines.append(f"  - <code>{html.escape(repo)}</code>: <code>{sha[:7]}</code>")
        await message.answer("\n".join(lines))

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
                f"патчей — <b>{stats['patches']}</b>, "
                f"новостей — <b>{stats['news']}</b>."
            )
        except Exception as exc:
            logger.exception("Failed /check_now command: %s", exc)
            await message.answer("❌ Ошибка при проверке обновлений, попробуй позже.")

    async def cmd_patch(self, message: Message, command: CommandObject) -> None:
        remaining = self._check_cooldown(message, "patch")
        if remaining > 0:
            await message.answer(f"⏳ Подожди ещё <b>{remaining} сек.</b> перед повторным вызовом <code>/patch</code>.")
            return
        assert self._http_session is not None
        try:
            version = (command.args or "").strip()
            if not version:
                version = await self.dota_monitor.get_latest_patch_version(self._http_session) or ""
            if not version:
                await message.answer("Не удалось определить версию патча.")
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
