from dataclasses import dataclass
import logging
import re
from typing import Any

import aiohttp

from bot.state import StateStore

logger = logging.getLogger(__name__)

STEAM_CLAN_IMAGE_BASE = "https://clan.fastly.steamstatic.com/images"
_IMG_BBCODE_RE = re.compile(r"\[img\]\s*([^\[\]\s]+)\s*\[/img\]", re.IGNORECASE)
_IMG_HTML_RE = re.compile(r'<img[^>]+src=["\']([^"\']+)["\']', re.IGNORECASE)
_IMG_DIRECT_RE = re.compile(r"https?://[^\s\"'<>]+\.(?:png|jpe?g|webp)(?:\?[^\s\"'<>]*)?", re.IGNORECASE)


def extract_steam_news_image(contents: str) -> str:
    """Extract first official banner image URL from Steam News BBCode/HTML contents."""
    if not contents:
        return ""
    for pattern in (_IMG_BBCODE_RE, _IMG_HTML_RE, _IMG_DIRECT_RE):
        m = pattern.search(contents)
        if not m:
            continue
        raw = m.group(1 if pattern in (_IMG_BBCODE_RE, _IMG_HTML_RE) else 0).strip()
        resolved = raw.replace("{STEAM_CLAN_IMAGE}", STEAM_CLAN_IMAGE_BASE)
        resolved = resolved.replace("{STEAM_CLAN_LOC_IMAGE}", STEAM_CLAN_IMAGE_BASE)
        if resolved.lower().startswith(("http://", "https://")):
            return resolved
    return ""


@dataclass
class DotaPatch:
    patch_number: str
    patch_name: str
    patch_timestamp: int
    raw_data: dict[str, Any]


@dataclass
class DotaNewsItem:
    gid: str
    title: str
    url: str
    author: str
    contents: str
    date: int
    feedname: str
    image_url: str = ""


class DotaMonitor:
    """Polls official Dota 2 patchnotes datafeed and Steam News API."""

    PATCH_LIST_URL = "https://www.dota2.com/datafeed/patchnoteslist?language=english"
    PATCH_DETAIL_URL = "https://www.dota2.com/datafeed/patchnotes?version={version}&language=english"
    STEAM_NEWS_URL = "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/?appid=570&count=15&maxlength=0"

    def __init__(self, state: StateStore) -> None:
        self.state = state

    async def _get_json(self, session: aiohttp.ClientSession, url: str) -> Any:
        headers = {"User-Agent": "botfordota2/1.0"}
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as resp:
            resp.raise_for_status()
            return await resp.json()

    async def fetch_patch_details(self, session: aiohttp.ClientSession, version: str) -> DotaPatch | None:
        url = self.PATCH_DETAIL_URL.format(version=version)
        data = await self._get_json(session, url)
        if not data or not data.get("success", True):
            return None
        return DotaPatch(
            patch_number=str(data.get("patch_number", version)),
            patch_name=str(data.get("patch_name", version)),
            patch_timestamp=int(data.get("patch_timestamp", 0)),
            raw_data=data,
        )

    async def get_latest_patch_version(self, session: aiohttp.ClientSession) -> str | None:
        data = await self._get_json(session, self.PATCH_LIST_URL)
        patches = data.get("patches", []) if isinstance(data, dict) else []
        if not patches:
            return None
        return str(patches[-1]["patch_number"])

    async def poll_patches(self, session: aiohttp.ClientSession) -> list[DotaPatch]:
        try:
            data = await self._get_json(session, self.PATCH_LIST_URL)
        except Exception as exc:
            logger.exception("Error polling Dota patchnoteslist: %s", exc)
            return []

        patches = data.get("patches", []) if isinstance(data, dict) else []
        if not patches:
            return []

        # Seed on very first run so we don't spam historical patches
        if not self.state.data.get("seen_patches"):
            for p in patches:
                self.state.mark_patch_seen(str(p["patch_number"]))
            logger.info("Seeded %d existing Dota 2 patches (latest: %s)", len(patches), patches[-1]["patch_number"])
            return []

        new_patches: list[DotaPatch] = []
        for p in patches:
            ver = str(p["patch_number"])
            if not self.state.is_patch_seen(ver):
                try:
                    detail = await self.fetch_patch_details(session, ver)
                    if detail:
                        new_patches.append(detail)
                except Exception as exc:
                    logger.exception("Failed fetching patch %s: %s", ver, exc)

        return new_patches

    async def fetch_latest_news(self, session: aiohttp.ClientSession, count: int = 1) -> list[DotaNewsItem]:
        """Fetch latest official Dota 2 news/announcements on demand (for /news command)."""
        try:
            data = await self._get_json(session, self.STEAM_NEWS_URL)
        except Exception as exc:
            logger.exception("Error fetching latest Steam news: %s", exc)
            return []
        items = data.get("appnews", {}).get("newsitems", []) if isinstance(data, dict) else []
        results: list[DotaNewsItem] = []
        for item in items:
            if item.get("feedname") == "steam_community_announcements" or item.get("is_external_url") is False:
                gid = str(item["gid"])
                contents = item.get("contents", "")
                results.append(
                    DotaNewsItem(
                        gid=gid,
                        title=item.get("title", "Dota 2 Update"),
                        url=item.get("url", f"https://www.dota2.com/newsentry/{gid}"),
                        author=item.get("author", "Valve"),
                        contents=contents,
                        date=int(item.get("date", 0)),
                        feedname=item.get("feedname", ""),
                        image_url=extract_steam_news_image(contents),
                    )
                )
                if len(results) >= count:
                    break
        return results

    async def poll_news(self, session: aiohttp.ClientSession) -> list[DotaNewsItem]:
        try:
            data = await self._get_json(session, self.STEAM_NEWS_URL)
        except Exception as exc:
            logger.exception("Error polling Steam News API: %s", exc)
            return []

        items = data.get("appnews", {}).get("newsitems", []) if isinstance(data, dict) else []
        if not items:
            return []

        if not self.state.data.get("seen_news_gids"):
            for item in items:
                self.state.mark_news_seen(str(item["gid"]))
            logger.info("Seeded %d existing Steam news items", len(items))
            return []

        new_items: list[DotaNewsItem] = []
        for item in reversed(items):
            gid = str(item["gid"])
            if not self.state.is_news_seen(gid):
                # Only treat official Valve announcements / major feeds as news events
                if item.get("feedname") == "steam_community_announcements" or item.get("is_external_url") is False:
                    contents = item.get("contents", "")
                    new_items.append(
                        DotaNewsItem(
                            gid=gid,
                            title=item.get("title", "Dota 2 Update"),
                            url=item.get("url", f"https://www.dota2.com/newsentry/{gid}"),
                            author=item.get("author", "Valve"),
                            contents=contents,
                            date=int(item.get("date", 0)),
                            feedname=item.get("feedname", ""),
                            image_url=extract_steam_news_image(contents),
                        )
                    )
                else:
                    self.state.mark_news_seen(gid)
        return new_items
