from dataclasses import dataclass
import logging
import time
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)

CDN_BASE = "https://cdn.cloudflare.steamstatic.com/apps/dota2/images/dota_react"

# Special non-hero unit IDs that Valve occasionally emits in patchnotes.heroes
SPECIAL_UNITS: dict[int, tuple[str, str]] = {
    1961: ("lone_druid", "Spirit Bear (Lone Druid)"),
}


@dataclass
class HeroMeta:
    hero_id: int
    slug: str
    name_ru: str
    primary_attr: int

    @property
    def image_url(self) -> str:
        return f"{CDN_BASE}/heroes/{self.slug}.png"


@dataclass
class AbilityMeta:
    ability_id: int
    name_raw: str
    name_ru: str
    is_item: bool = False

    @property
    def image_url(self) -> str:
        if self.is_item:
            slug = self.name_raw.removeprefix("item_")
            return f"{CDN_BASE}/items/{slug}.png"
        return f"{CDN_BASE}/abilities/{self.name_raw}.png"


class DotaAssets:
    """Caches Dota 2 hero, item, and ability metadata from official datafeeds."""

    HERO_LIST_URL = "https://www.dota2.com/datafeed/herolist?language=russian"
    ITEM_LIST_URL = "https://www.dota2.com/datafeed/itemlist?language=russian"
    ABILITY_LIST_URL = "https://www.dota2.com/datafeed/abilitylist?language=russian"

    def __init__(self) -> None:
        self.heroes: dict[int, HeroMeta] = {}
        self.items: dict[int, AbilityMeta] = {}
        self.abilities: dict[int, AbilityMeta] = {}
        self._loaded_at: float = 0.0

    async def ensure_loaded(self, session: aiohttp.ClientSession, force: bool = False) -> None:
        if not force and self._loaded_at and (time.monotonic() - self._loaded_at) < 3600:
            return
        ok_h = await self._load_heroes(session)
        ok_i = await self._load_items(session)
        await self._load_abilities(session)
        if ok_h and ok_i:
            self._loaded_at = time.monotonic()
        else:
            logger.warning("DotaAssets refresh incomplete (ok_h=%s, ok_i=%s); will retry later.", ok_h, ok_i)

    async def _fetch_json(self, session: aiohttp.ClientSession, url: str) -> dict[str, Any]:
        try:
            async with session.get(
                url,
                headers={"User-Agent": "botfordota2/1.0"},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status != 200:
                    return {}
                return await resp.json()
        except Exception as exc:
            logger.warning("Failed to fetch %s: %s", url, exc)
            return {}

    async def _load_heroes(self, session: aiohttp.ClientSession) -> bool:
        data = await self._fetch_json(session, self.HERO_LIST_URL)
        heroes = data.get("result", {}).get("data", {}).get("heroes", [])
        for h in heroes:
            hid = int(h["id"])
            raw_name = str(h.get("name", ""))
            slug = raw_name.removeprefix("npc_dota_hero_")
            self.heroes[hid] = HeroMeta(
                hero_id=hid,
                slug=slug,
                name_ru=str(h.get("name_loc") or h.get("name_english_loc") or slug),
                primary_attr=int(h.get("primary_attr", 0)),
            )
        return bool(heroes)

    async def _load_items(self, session: aiohttp.ClientSession) -> bool:
        data = await self._fetch_json(session, self.ITEM_LIST_URL)
        items = data.get("result", {}).get("data", {}).get("itemabilities", [])
        for item in items:
            aid = int(item["id"])
            raw_name = str(item.get("name", ""))
            self.items[aid] = AbilityMeta(
                ability_id=aid,
                name_raw=raw_name,
                name_ru=str(item.get("name_loc") or item.get("name_english_loc") or raw_name),
                is_item=True,
            )
        return bool(items)

    async def _load_abilities(self, session: aiohttp.ClientSession) -> None:
        data = await self._fetch_json(session, self.ABILITY_LIST_URL)
        for ab in data.get("result", {}).get("data", {}).get("itemabilities", []):
            aid = int(ab["id"])
            raw_name = str(ab.get("name", ""))
            self.abilities[aid] = AbilityMeta(
                ability_id=aid,
                name_raw=raw_name,
                name_ru=str(ab.get("name_loc") or ab.get("name_english_loc") or raw_name),
                is_item=False,
            )

    def get_hero(self, hero_id: int) -> HeroMeta:
        if hero_id in self.heroes:
            return self.heroes[hero_id]
        if hero_id in SPECIAL_UNITS:
            slug, name_ru = SPECIAL_UNITS[hero_id]
            return HeroMeta(hero_id=hero_id, slug=slug, name_ru=name_ru, primary_attr=0)
        return HeroMeta(hero_id=hero_id, slug="default", name_ru=f"Юнит #{hero_id}", primary_attr=0)

    def get_item(self, ability_id: int) -> AbilityMeta:
        if ability_id in self.items:
            return self.items[ability_id]
        return AbilityMeta(ability_id=ability_id, name_raw=f"item_{ability_id}", name_ru=f"Item #{ability_id}", is_item=True)

    def get_ability(self, ability_id: int) -> AbilityMeta:
        if ability_id in self.abilities:
            return self.abilities[ability_id]
        if ability_id in self.items:
            return self.items[ability_id]
        return AbilityMeta(ability_id=ability_id, name_raw=f"ability_{ability_id}", name_ru=f"Способность #{ability_id}", is_item=False)
