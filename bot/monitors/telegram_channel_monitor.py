from dataclasses import dataclass
from html.parser import HTMLParser
import logging
import re
from typing import Any

import aiohttp

from bot.state import StateStore

logger = logging.getLogger(__name__)

_VOID_TAGS = frozenset({
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
})

_CHANNEL_WATERMARK_RE = re.compile(
    r"(?:^|\n)[^\n]{0,12}\bdatavpk\s*\|\s*datavpk\.com\b[^\n]*$",
    re.IGNORECASE,
)

_MAJOR_CHANNEL_MARKERS = (
    "балансный патч",
    "геймплейный патч",
    "новый патч",
    "новый герой",
    "новая способность",
    "новый акт",
    "новый ивент",
    "новая аркана",
    "аркана",
    "компендиум",
    "боевой пропуск",
    "battle pass",
    "крупное обновление",
    "глобальный патч",
    "new hero",
    "new ability",
    "new act",
    "new event",
    "balance patch",
    "gameplay patch",
    "arcana",
)


def _normalize_channel_name(channel: str) -> str:
    return str(channel or "").strip().lstrip("@").strip("/").lower()


def _is_external_http_url(href: str) -> bool:
    low = href.strip().lower()
    if not low.startswith(("http://", "https://")):
        return False
    rest = low.split("://", 1)[1]
    host = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if host in ("t.me", "www.t.me", "telegram.me", "www.telegram.me", "telegram.dog"):
        return False
    return bool(host)


@dataclass
class ChannelPost:
    channel: str
    post_id: int
    url: str
    text: str
    published_at: str
    is_major_hint: bool = False
    hint_reason: str = ""
    image_url: str = ""

    def to_event_dict(self) -> dict[str, Any]:
        """Convert post into the unified event dictionary consumed by the LLM Editorial Brain."""
        first_line = next((ln.strip() for ln in self.text.splitlines() if ln.strip()), "")
        norm_channel = _normalize_channel_name(self.channel)
        title = first_line[:120] if first_line else f"@{self.channel}/{self.post_id}"
        return {
            "source": f"telegram:{norm_channel}",
            "id": str(self.post_id),
            "title": title,
            "text": self.text,
            "url": self.url,
            "files_changed": 0,
            "is_major_hint": self.is_major_hint,
            "hint_reason": self.hint_reason,
            "published_at": self.published_at,
            "image_url": self.image_url,
        }


def _clean_post_text(raw_text: str) -> str:
    """Normalize extracted HTML text into clean readable plain text."""
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def classify_channel_post(channel: str, text: str) -> tuple[bool, str]:
    """Conservative major hint for Telegram channel posts (used primarily for fallback)."""
    ch_lower = channel.lower()
    if ch_lower.endswith("changes"):
        # Automated build/diff feed (e.g. DataVPKchanges): provide context to LLM Brain, never force major fallback.
        return False, ""

    body = _CHANNEL_WATERMARK_RE.sub("", text).strip()
    if len(body) < 60:
        return False, ""

    body_lower = body.lower()
    for marker in _MAJOR_CHANNEL_MARKERS:
        if marker in body_lower:
            return True, f"Крупный пост @{channel} ({marker})"

    return False, ""


class _TelegramWebChannelParser(HTMLParser):
    """Stdlib HTMLParser for Telegram public web preview pages (https://t.me/s/{channel})."""

    def __init__(self, channel: str) -> None:
        super().__init__(convert_charrefs=True)
        self.channel = channel
        self.posts: list[ChannelPost] = []
        self.max_post_id: int | None = None

        self._in_message: bool = False
        self._message_div_depth: int = 0
        self._current_post_id: int | None = None
        self._current_is_service: bool = False
        self._current_published_at: str = ""
        self._current_image_url: str = ""
        self._text_parts: list[str] = []

        self._in_text: bool = False
        self._text_div_depth: int = 0
        self._link_stack: list[tuple[str, int]] = []

        self._in_reply: bool = False
        self._reply_depth: int = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = set(attr_map.get("class", "").split())

        if not self._in_message:
            if tag == "div" and "tgme_widget_message" in classes:
                data_post = attr_map.get("data-post", "").strip()
                post_id = self._parse_post_id(data_post)
                self._in_message = True
                self._message_div_depth = 1
                self._current_post_id = post_id
                self._current_is_service = (
                    "service_message" in classes
                    or "tgme_widget_message_service_date" in classes
                )
                self._current_published_at = ""
                self._text_parts = []
                self._in_text = False
                self._text_div_depth = 0
                self._link_stack = []
                self._in_reply = False
                self._reply_depth = 0
                if post_id is not None and (self.max_post_id is None or post_id > self.max_post_id):
                    self.max_post_id = post_id
            return

        # Inside a message container
        if tag == "div":
            self._message_div_depth += 1

        if self._in_reply:
            if tag not in _VOID_TAGS:
                self._reply_depth += 1
            return

        if "tgme_widget_message_reply" in classes:
            if tag not in _VOID_TAGS:
                self._in_reply = True
                self._reply_depth = 1
            return

        if self._in_text:
            if tag == "div":
                self._text_div_depth += 1
            elif tag == "br":
                self._text_parts.append("\n")
            elif tag == "a":
                href = attr_map.get("href", "").strip()
                ext_href = href if _is_external_http_url(href) else ""
                self._link_stack.append((ext_href, len(self._text_parts)))
            elif tag in ("blockquote", "p", "li"):
                if self._text_parts and not self._text_parts[-1].endswith("\n"):
                    self._text_parts.append("\n")
            return

        if tag == "div":
            is_text_div = (
                "js-message_text" in classes
                or (
                    "tgme_widget_message_text" in classes
                    and "js-message_reply_text" not in classes
                )
            )
            if is_text_div:
                self._in_text = True
                self._text_div_depth = 1
                if self._text_parts and not self._text_parts[-1].endswith("\n"):
                    self._text_parts.append("\n\n")
                return

        if tag == "a" and "tgme_widget_message_photo_wrap" in classes and not self._current_image_url:
            style = attr_map.get("style", "")
            bg_m = re.search(r"background-image:\s*url\(['\"]?(https?://[^'\")]+)['\"]?\)", style, re.IGNORECASE)
            if bg_m:
                self._current_image_url = bg_m.group(1).strip()

        if tag == "time":
            dt = attr_map.get("datetime", "").strip()
            if dt:
                self._current_published_at = dt

    def handle_endtag(self, tag: str) -> None:
        if not self._in_message:
            return

        if self._in_reply:
            if tag not in _VOID_TAGS:
                self._reply_depth -= 1
                if self._reply_depth <= 0:
                    self._in_reply = False
                    self._reply_depth = 0
            if tag == "div":
                self._message_div_depth -= 1
                if self._message_div_depth <= 0:
                    self._finalize_message()
            return

        if self._in_text:
            if tag == "a":
                if self._link_stack:
                    href, start_idx = self._link_stack.pop()
                    if href:
                        anchor_text = "".join(self._text_parts[start_idx:]).strip()
                        if href.rstrip("/").lower() not in anchor_text.lower():
                            if anchor_text:
                                self._text_parts.append(f" ({href})")
                            else:
                                self._text_parts.append(f" {href} ")
            elif tag in ("blockquote", "p", "li"):
                if self._text_parts and not self._text_parts[-1].endswith("\n"):
                    self._text_parts.append("\n")
            elif tag == "div":
                self._text_div_depth -= 1
                if self._text_div_depth <= 0:
                    self._in_text = False
                    self._text_div_depth = 0
                    self._link_stack = []

        if tag == "div":
            self._message_div_depth -= 1
            if self._message_div_depth <= 0:
                self._finalize_message()

    def handle_data(self, data: str) -> None:
        if self._in_message and self._in_text and not self._in_reply:
            self._text_parts.append(data)

    def _parse_post_id(self, data_post: str) -> int | None:
        if "/" not in data_post:
            return None
        raw_ch, raw_id = data_post.rsplit("/", 1)
        if not raw_id.isdigit():
            return None
        if raw_ch.lower() != self.channel.lower():
            return None
        return int(raw_id)

    def _finalize_message(self) -> None:
        post_id = self._current_post_id
        is_service = self._current_is_service
        published_at = self._current_published_at
        image_url = self._current_image_url
        text = _clean_post_text("".join(self._text_parts))

        self._in_message = False
        self._message_div_depth = 0
        self._current_post_id = None
        self._current_is_service = False
        self._current_published_at = ""
        self._current_image_url = ""
        self._text_parts = []
        self._in_text = False
        self._text_div_depth = 0
        self._link_stack = []
        self._in_reply = False
        self._reply_depth = 0

        if is_service or post_id is None or not text:
            return
        if not _CHANNEL_WATERMARK_RE.sub("", text).strip():
            return

        is_major_hint, hint_reason = classify_channel_post(self.channel, text)
        self.posts.append(
            ChannelPost(
                channel=self.channel,
                post_id=post_id,
                url=f"https://t.me/{self.channel}/{post_id}",
                text=text,
                published_at=published_at,
                is_major_hint=is_major_hint,
                hint_reason=hint_reason,
                image_url=image_url,
            )
        )


def parse_telegram_channel_html(html: str, channel: str) -> tuple[list[ChannelPost], int | None]:
    """Parse Telegram web preview HTML and return (posts_oldest_to_newest, max_post_id)."""
    clean_channel = channel.strip().lstrip("@")
    parser = _TelegramWebChannelParser(clean_channel)
    parser.feed(html)
    parser.close()

    by_id: dict[int, ChannelPost] = {}
    for post in parser.posts:
        by_id[post.post_id] = post

    ordered = [by_id[pid] for pid in sorted(by_id)]
    return ordered, parser.max_post_id


class TelegramChannelMonitor:
    """Scrapes public Telegram channels via https://t.me/s/{channel} without extra dependencies."""

    BASE_URL = "https://t.me/s"

    def __init__(
        self,
        channels: list[str],
        state: StateStore,
        request_timeout: float = 20.0,
    ) -> None:
        self.channels: list[str] = []
        seen_lower: set[str] = set()
        for ch in channels:
            clean = ch.strip().lstrip("@").strip("/")
            norm = clean.lower()
            if clean and norm not in seen_lower:
                seen_lower.add(norm)
                self.channels.append(clean)
        self.state = state
        self.request_timeout = request_timeout

    def get_last_channel_post(self, channel: str) -> int | None:
        """Read last acknowledged post_id for a channel from StateStore (case-insensitive)."""
        norm = _normalize_channel_name(channel)
        if not norm:
            return None
        if hasattr(self.state, "get_last_channel_post"):
            val = self.state.get_last_channel_post(norm)
            return int(val) if val is not None else None
        posts = self.state.data.get("last_channel_posts", {})
        best: int | None = None
        for key, raw in posts.items():
            if _normalize_channel_name(key) != norm:
                continue
            try:
                val = int(raw)
            except (TypeError, ValueError):
                continue
            if best is None or val > best:
                best = val
        return best

    def ack_channel_post(self, channel: str, post_id: int) -> None:
        """Monotonically advance the channel cursor once the caller has persisted/processed the post."""
        norm = _normalize_channel_name(channel)
        if not norm:
            return
        pid = int(post_id)
        current = self.get_last_channel_post(norm)
        if current is not None and pid <= current:
            return
        if hasattr(self.state, "set_last_channel_post"):
            self.state.set_last_channel_post(norm, pid)
            return
        posts = self.state.data.setdefault("last_channel_posts", {})
        for key in [k for k in posts if _normalize_channel_name(k) == norm and k != norm]:
            posts.pop(key, None)
        posts[norm] = pid
        self.state.save()

    async def poll(self, session: aiohttp.ClientSession) -> list[ChannelPost]:
        """Poll all configured Telegram channels and return unseen posts oldest-to-newest."""
        results: list[ChannelPost] = []
        for channel in self.channels:
            try:
                posts = await self._poll_channel(session, channel)
                results.extend(posts)
            except Exception as exc:
                logger.exception("Error polling Telegram channel @%s: %s", channel, exc)
        return results

    async def _poll_channel(
        self,
        session: aiohttp.ClientSession,
        channel: str,
    ) -> list[ChannelPost]:
        url = f"{self.BASE_URL}/{channel}"
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/126.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        }
        async with session.get(
            url,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=self.request_timeout),
        ) as resp:
            if resp.status != 200:
                logger.warning("Telegram web preview returned HTTP %s for @%s", resp.status, channel)
                return []
            html = await resp.text()

        posts, max_post_id = parse_telegram_channel_html(html, channel)
        if max_post_id is None and posts:
            max_post_id = posts[-1].post_id

        last_seen = self.get_last_channel_post(channel)
        if last_seen is None:
            if max_post_id is not None:
                self.ack_channel_post(channel, max_post_id)
                logger.info("Seeded Telegram channel @%s at post #%s", channel, max_post_id)
            return []

        return [post for post in posts if post.post_id > last_seen]
