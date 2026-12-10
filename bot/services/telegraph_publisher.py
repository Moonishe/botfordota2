import html as html_lib
import json
import logging
import re
from typing import Any

import aiohttp

from bot.services.dota_assets import DotaAssets
from bot.state import StateStore

logger = logging.getLogger(__name__)

TELEGRAPH_API = "https://api.telegra.ph"
MAX_NODE_BYTES = 52000  # Telegraph rejects pages > ~64 KB


def _node(tag: str, children: list[Any] | str | None = None, attrs: dict[str, str] | None = None) -> dict[str, Any]:
    d: dict[str, Any] = {"tag": tag}
    if attrs:
        d["attrs"] = attrs
    if children is not None:
        d["children"] = [children] if isinstance(children, str) else children
    return d


class TelegraphPublisher:
    """Publishes full translated patches and news to telegra.ph (Telegram Instant View)."""

    def __init__(self, state: StateStore) -> None:
        self.state = state

    async def _get_token(self, session: aiohttp.ClientSession) -> str | None:
        token = self.state.data.get("telegraph_token", "")
        if token:
            return str(token)
        try:
            async with session.post(
                f"{TELEGRAPH_API}/createAccount",
                data={
                    "short_name": "Dota2PatchBot",
                    "author_name": "Dota 2 Patch Monitor",
                },
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                data = await resp.json()
                if data.get("ok") and data.get("result", {}).get("access_token"):
                    token = str(data["result"]["access_token"])
                    self.state.data["telegraph_token"] = token
                    self.state.save()
                    return token
        except Exception as exc:
            logger.warning("Failed creating Telegraph account: %s", exc)
        return None

    async def _create_page(
        self,
        session: aiohttp.ClientSession,
        token: str,
        title: str,
        content_nodes: list[dict[str, Any]],
    ) -> str | None:
        payload = {
            "access_token": token,
            "title": title[:256],
            "author_name": "Dota 2 Patch Monitor",
            "content": json.dumps(content_nodes, ensure_ascii=False),
            "return_content": False,
        }
        try:
            async with session.post(
                f"{TELEGRAPH_API}/createPage",
                data=payload,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                data = await resp.json()
                if data.get("ok") and data.get("result", {}).get("url"):
                    return str(data["result"]["url"])
                logger.warning("Telegraph createPage error: %s", data)
        except Exception as exc:
            logger.warning("Telegraph createPage exception: %s", exc)
        return None

    @staticmethod
    def _notes_to_ul(notes: list[dict[str, Any]]) -> dict[str, Any] | None:
        items = []
        for n in notes:
            txt = str(n.get("note", "")).strip()
            if not txt:
                continue
            indent = int(n.get("indent_level", 1))
            prefix = "↳ " if indent >= 2 else ""
            items.append(_node("li", f"{prefix}{txt}"))
        return _node("ul", items) if items else None

    def _build_patch_chunks(
        self,
        patch_data: dict[str, Any],
        assets: DotaAssets,
    ) -> list[tuple[str, list[dict[str, Any]]]]:
        """Build Telegraph node lists, splitting into multiple parts if size exceeds 52 KB."""
        patch_name = str(patch_data.get("patch_name") or patch_data.get("patch_number") or "")
        sections: list[list[dict[str, Any]]] = []

        # General notes
        gen_nodes: list[dict[str, Any]] = []
        for g in patch_data.get("general_notes", []):
            title = str(g.get("title", "")).strip()
            if title:
                gen_nodes.append(_node("h3", title))
            ul = self._notes_to_ul(g.get("generic", []))
            if ul:
                gen_nodes.append(ul)
        if gen_nodes:
            sections.append([_node("h3", "📌 ОБЩИЕ ИЗМЕНЕНИЯ"), *gen_nodes])

        # Items
        item_nodes: list[dict[str, Any]] = []
        for it in patch_data.get("items", []):
            meta = assets.get_item(int(it.get("ability_id", 0)))
            ul = self._notes_to_ul(it.get("ability_notes", []))
            if ul:
                item_nodes.append(_node("h4", meta.name_ru))
                item_nodes.append(ul)
        for it in patch_data.get("neutral_items", []):
            meta = assets.get_item(int(it.get("ability_id", 0)))
            ul = self._notes_to_ul(it.get("ability_notes", []))
            if ul:
                item_nodes.append(_node("h4", f"{meta.name_ru} (Нейтральный)"))
                item_nodes.append(ul)
        if item_nodes:
            sections.append([_node("h3", "🛡 ПРЕДМЕТЫ"), *item_nodes])

        # Neutral creeps
        creep_nodes: list[dict[str, Any]] = []
        for c in patch_data.get("neutral_creeps", []):
            c_name = str(c.get("name", "") or f"Крупный/нейтральный крип #{c.get('creep_id', '')}").strip()
            ul_c = self._notes_to_ul(c.get("creep_notes", []))
            if ul_c:
                creep_nodes.append(_node("h4", c_name))
                creep_nodes.append(ul_c)
        if creep_nodes:
            sections.append([_node("h3", "🐾 НЕЙТРАЛЬНЫЕ КРИПЫ"), *creep_nodes])

        # Heroes (1 section per hero so we can split cleanly between heroes)
        for h in patch_data.get("heroes", []):
            hero_meta = assets.get_hero(int(h.get("hero_id", 0)))
            hero_block: list[dict[str, Any]] = [_node("h3", f"⚔️ {hero_meta.name_ru}")]
            raw_hero_notes = h.get("hero_notes", [])
            if raw_hero_notes and str(raw_hero_notes[0].get("note", "")).strip().lower() == hero_meta.name_ru.strip().lower():
                raw_hero_notes = raw_hero_notes[1:]
            ul_h = self._notes_to_ul(raw_hero_notes)
            if ul_h:
                hero_block.append(ul_h)
            for ab in h.get("abilities", []):
                ab_meta = assets.get_ability(int(ab.get("ability_id", 0)))
                ul_ab = self._notes_to_ul(ab.get("ability_notes", []))
                if ul_ab:
                    hero_block.append(_node("h4", ab_meta.name_ru))
                    hero_block.append(ul_ab)
            ul_t = self._notes_to_ul(h.get("talent_notes", []))
            if ul_t:
                hero_block.append(_node("h4", "Таланты"))
                hero_block.append(ul_t)
            if len(hero_block) > 1:
                sections.append(hero_block)

        # Pack nodes cleanly into <= MAX_NODE_BYTES pages (even if a single section is huge)
        pages: list[list[dict[str, Any]]] = []
        cur_nodes: list[dict[str, Any]] = []
        cur_bytes = 2
        for sec in sections:
            sec_bytes = len(json.dumps(sec, ensure_ascii=False).encode("utf-8"))
            if sec_bytes <= MAX_NODE_BYTES:
                if cur_nodes and cur_bytes + sec_bytes > MAX_NODE_BYTES:
                    pages.append(cur_nodes)
                    cur_nodes = []
                    cur_bytes = 2
                cur_nodes.extend(sec)
                cur_bytes += sec_bytes
            else:
                for node in sec:
                    n_bytes = len(json.dumps(node, ensure_ascii=False).encode("utf-8")) + 1
                    if cur_nodes and cur_bytes + n_bytes > MAX_NODE_BYTES:
                        pages.append(cur_nodes)
                        cur_nodes = []
                        cur_bytes = 2
                    cur_nodes.append(node)
                    cur_bytes += n_bytes
        if cur_nodes:
            pages.append(cur_nodes)

        total_parts = len(pages)
        result: list[tuple[str, list[dict[str, Any]]]] = []
        for idx, nodes in enumerate(pages, 1):
            suffix = f" (Часть {idx}/{total_parts})" if total_parts > 1 else ""
            result.append((f"Dota 2 — Патч {patch_name} (RU){suffix}", nodes))
        return result

    async def publish_patch(
        self,
        session: aiohttp.ClientSession,
        patch_data: dict[str, Any],
        assets: DotaAssets,
    ) -> tuple[list[tuple[str, str]], int]:
        """Publish full translated patch to telegra.ph. Returns ([(title, url)], total_parts)."""
        token = await self._get_token(session)
        if not token:
            return [], 0
        pages = self._build_patch_chunks(patch_data, assets)
        urls: list[tuple[str, str]] = []
        for title, nodes in pages:
            url = await self._create_page(session, token, title, nodes)
            if url:
                urls.append((title, url))
        return urls, len(pages)

    async def publish_news(
        self,
        session: aiohttp.ClientSession,
        title_ru: str,
        subtitle_ru: str,
        body_html_ru: str,
        source_url: str,
    ) -> str | None:
        """Publish translated news/digest to telegra.ph and return URL."""
        token = await self._get_token(session)
        if not token:
            return None
        nodes: list[dict[str, Any]] = []
        if subtitle_ru:
            nodes.append(_node("blockquote", subtitle_ru))
        # Convert simple sanitized HTML tags (<p>, <h3>, <li>) into clean Telegraph nodes
        clean_blocks = re.findall(r"<(h3|p|li)[^>]*>([\s\S]*?)</\1>", body_html_ru, re.IGNORECASE)
        if clean_blocks:
            for tag, inner in clean_blocks:
                text = html_lib.unescape(re.sub(r"<[^>]+>", "", inner)).strip()
                if text:
                    t = "h3" if tag.lower() == "h3" else "p"
                    prefix = "• " if tag.lower() == "li" else ""
                    nodes.append(_node(t, f"{prefix}{text}"))
        else:
            plain = html_lib.unescape(re.sub(r"<[^>]+>", "", body_html_ru)).strip()
            if plain:
                nodes.append(_node("p", plain[:40000]))
        if source_url.startswith(("http://", "https://")):
            nodes.append(_node("p", [_node("a", "Открыть оригинал на dota2.com", attrs={"href": source_url})]))
        return await self._create_page(session, token, title_ru, nodes)
