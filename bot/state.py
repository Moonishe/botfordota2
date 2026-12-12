import json
import logging
from pathlib import Path
import shutil
from typing import Any

logger = logging.getLogger(__name__)


class StateStore:
    """Persistent JSON store for tracking already processed commits, patches, and news."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {
            "last_commits": {},       # repo -> sha
            "seen_patches": [],       # list of patch_number strings
            "seen_news_gids": [],     # list of Steam news gid strings
            "feedback": {},           # msg_key -> {"likes": [user_id], "dislikes": [user_id]}
            "last_channel_posts": {},  # telegram channel -> last processed post_id
            "pending_events": [],     # unified event dicts awaiting the quiet-window coalescer
            "pending_minor_events": [],  # minor-classified events awaiting the periodic digest
            "pending_minor_since": 0.0,  # wall-clock ts when the current minor batch started
            "recent_editorial_posts": [],  # last published {topic_key, headline, summary, ts}
            "active_posts": {},       # "major"/"minor" -> live-editable post metadata
            "patch_library": {},      # patch_number -> {patch_name, badge, heroes_count, items_count, telegraph_pages, html_path, updated_at}
        }
        self.load()

    def load(self) -> None:
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning("Corrupted or unreadable state file %s: %s", self.path, exc)
                try:
                    shutil.copy2(self.path, self.path.with_suffix(".json.corrupt"))
                except OSError:
                    pass

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def get_last_commit(self, repo: str) -> str | None:
        return self.data.get("last_commits", {}).get(repo)

    def set_last_commit(self, repo: str, sha: str) -> None:
        self.data.setdefault("last_commits", {})[repo] = sha
        self.save()

    def is_patch_seen(self, patch_number: str) -> bool:
        return patch_number in self.data.get("seen_patches", [])

    def mark_patch_seen(self, patch_number: str) -> None:
        seen = self.data.setdefault("seen_patches", [])
        if patch_number not in seen:
            seen.append(patch_number)
            self.save()

    def is_news_seen(self, gid: str) -> bool:
        return str(gid) in self.data.get("seen_news_gids", [])

    def mark_news_seen(self, gid: str) -> None:
        seen = self.data.setdefault("seen_news_gids", [])
        gid_s = str(gid)
        if gid_s not in seen:
            seen.append(gid_s)
            if len(seen) > 200:
                self.data["seen_news_gids"] = seen[-200:]
            self.save()

    def toggle_feedback(self, msg_key: str, user_id: int, vote: str) -> tuple[int, int, str]:
        """Toggle like/dislike for a message key; returns (likes_count, dislikes_count, status_msg)."""
        fb = self.data.setdefault("feedback", {})
        entry = fb.setdefault(msg_key, {"likes": [], "dislikes": []})
        likes: list[int] = entry.setdefault("likes", [])
        dislikes: list[int] = entry.setdefault("dislikes", [])

        if vote == "like":
            if user_id in likes:
                likes.remove(user_id)
                status = "Оценка снята"
            else:
                if user_id in dislikes:
                    dislikes.remove(user_id)
                likes.append(user_id)
                status = "👍 Спасибо за оценку!"
        else:
            if user_id in dislikes:
                dislikes.remove(user_id)
                status = "Оценка снята"
            else:
                if user_id in likes:
                    likes.remove(user_id)
                dislikes.append(user_id)
                status = "👎 Учли! Будем улучшать перевод"

        if len(fb) > 200:
            oldest_keys = list(fb.keys())[: len(fb) - 200]
            for k in oldest_keys:
                fb.pop(k, None)
        self.save()
        return len(likes), len(dislikes), status

    def get_feedback_counts(self, msg_key: str) -> tuple[int, int]:
        entry = self.data.get("feedback", {}).get(msg_key, {})
        return len(entry.get("likes", [])), len(entry.get("dislikes", []))

    # --- Telegram datamine channels (DataVPK / DataVPKchanges) ---

    @staticmethod
    def _norm_channel(channel: str) -> str:
        return str(channel or "").strip().lstrip("@").strip("/").lower()

    def get_last_channel_post(self, channel: str) -> int | None:
        norm = self._norm_channel(channel)
        if not norm:
            return None
        posts = self.data.get("last_channel_posts", {})
        best: int | None = None
        for key, raw in posts.items():
            if self._norm_channel(key) != norm:
                continue
            try:
                val = int(raw)
            except (TypeError, ValueError):
                continue
            if best is None or val > best:
                best = val
        return best

    def set_last_channel_post(self, channel: str, post_id: int) -> None:
        norm = self._norm_channel(channel)
        if not norm:
            return
        posts = self.data.setdefault("last_channel_posts", {})
        current = self.get_last_channel_post(norm)
        # Cursors only move forward so a stale/duplicate page never rewinds us into re-posting
        if current is not None and int(post_id) <= current:
            return
        # Remove any legacy mixed-case variants so DataVPK and datavpk never duplicate
        for key in [k for k in posts if self._norm_channel(k) == norm and k != norm]:
            posts.pop(key, None)
        posts[norm] = int(post_id)
        self.save()

    # --- Unified event queues ---

    @staticmethod
    def event_key(event: dict[str, Any]) -> tuple[str, str]:
        return str(event.get("source", "")), str(event.get("id", ""))

    def _queue(self, name: str) -> list[dict[str, Any]]:
        queue = self.data.get(name)
        if not isinstance(queue, list):
            queue = []
            self.data[name] = queue
        return queue

    def _extend_queue(self, name: str, events: list[dict[str, Any]], max_len: int) -> int:
        queue = self._queue(name)
        seen = {self.event_key(e) for e in queue if isinstance(e, dict)}
        added = 0
        for ev in events:
            if not isinstance(ev, dict):
                continue
            key = self.event_key(ev)
            if key in seen:
                continue
            seen.add(key)
            queue.append(dict(ev))
            added += 1
        if len(queue) > max_len:
            del queue[: len(queue) - max_len]
        return added

    def get_pending_events(self) -> list[dict[str, Any]]:
        return [dict(e) for e in self._queue("pending_events") if isinstance(e, dict)]

    def add_pending_events(self, events: list[dict[str, Any]], max_len: int = 300) -> int:
        """Persist new unified events (deduped by (source, id)); returns how many were added."""
        added = self._extend_queue("pending_events", events, max_len)
        if added:
            self.save()
        return added

    def clear_pending_events(self, events: list[dict[str, Any]] | None = None) -> None:
        """Clear all pending events, or only the given ones (events that arrived meanwhile survive)."""
        if events is None:
            self.data["pending_events"] = []
        else:
            done = {self.event_key(e) for e in events}
            self.data["pending_events"] = [e for e in self._queue("pending_events") if self.event_key(e) not in done]
        self.save()

    def get_pending_minor_events(self) -> list[dict[str, Any]]:
        return [dict(e) for e in self._queue("pending_minor_events") if isinstance(e, dict)]

    def get_pending_minor_since(self) -> float:
        try:
            return float(self.data.get("pending_minor_since") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def add_pending_minor_events(self, events: list[dict[str, Any]], now: float, max_len: int = 300) -> int:
        queue_was_empty = not self._queue("pending_minor_events")
        added = self._extend_queue("pending_minor_events", events, max_len)
        if added and (queue_was_empty or not self.get_pending_minor_since()):
            self.data["pending_minor_since"] = float(now)
        if added:
            self.save()
        return added

    def clear_pending_minor_events(self, events: list[dict[str, Any]] | None = None) -> None:
        if events is None:
            self.data["pending_minor_events"] = []
        else:
            done = {self.event_key(e) for e in events}
            self.data["pending_minor_events"] = [
                e for e in self._queue("pending_minor_events") if self.event_key(e) not in done
            ]
        if not self.data["pending_minor_events"]:
            self.data["pending_minor_since"] = 0.0
        self.save()

    # --- Recently published editorial posts (cross-source dedup context for the LLM brain) ---

    def get_recent_editorial_posts(self) -> list[dict[str, Any]]:
        return [dict(p) for p in self._queue("recent_editorial_posts") if isinstance(p, dict)]

    def add_recent_editorial_post(
        self,
        topic_key: str,
        headline: str,
        summary: str,
        ts: float,
        max_len: int = 10,
    ) -> None:
        posts = self._queue("recent_editorial_posts")
        entry = {
            "topic_key": str(topic_key)[:80],
            "headline": str(headline)[:200],
            "summary": str(summary)[:600],
            "ts": float(ts),
        }
        # Live-edited posts replace their previous record instead of duplicating it
        posts[:] = [p for p in posts if not (isinstance(p, dict) and p.get("topic_key") == entry["topic_key"] and entry["topic_key"])]
        posts.append(entry)
        if len(posts) > max_len:
            del posts[: len(posts) - max_len]
        self.save()

    # --- Live-editable active posts ("major" / "minor") ---

    def get_active_post(self, kind: str) -> dict[str, Any] | None:
        post = self.data.get("active_posts", {}).get(kind)
        return dict(post) if isinstance(post, dict) and post.get("message_id") else None

    def set_active_post(self, kind: str, post: dict[str, Any] | None) -> None:
        active = self.data.setdefault("active_posts", {})
        if post is None:
            active.pop(kind, None)
        else:
            active[kind] = post
        self.save()

    # --- Patch library cache (already translated patches + Telegraph links) ---

    def save_patch_library_entry(
        self,
        patch_number: str,
        patch_name: str,
        badge: str,
        heroes_count: int,
        items_count: int,
        telegraph_pages: list[tuple[str, str]],
        html_path: str = "",
        updated_at: float = 0.0,
        max_entries: int = 50,
    ) -> None:
        key = str(patch_number).strip().lower()
        if not key:
            return
        lib = self.data.setdefault("patch_library", {})
        if not isinstance(lib, dict):
            lib = {}
            self.data["patch_library"] = lib
        lib[key] = {
            "patch_number": str(patch_number).strip(),
            "patch_name": str(patch_name).strip() or str(patch_number).strip(),
            "badge": str(badge).strip(),
            "heroes_count": int(heroes_count),
            "items_count": int(items_count),
            "telegraph_pages": [{"title": str(t), "url": str(u)} for t, u in telegraph_pages if u],
            "html_path": str(html_path),
            "updated_at": float(updated_at),
        }
        if len(lib) > max_entries:
            ordered = sorted(lib.items(), key=lambda kv: float(kv[1].get("updated_at", 0.0)))
            for old_k, _ in ordered[: len(lib) - max_entries]:
                lib.pop(old_k, None)
        self.save()

    def get_patch_library_entry(self, patch_number: str) -> dict[str, Any] | None:
        key = str(patch_number).strip().lower()
        if not key:
            return None
        lib = self.data.get("patch_library", {})
        if not isinstance(lib, dict):
            return None
        entry = lib.get(key)
        return dict(entry) if isinstance(entry, dict) else None

    def list_patch_library(self, limit: int = 15) -> list[dict[str, Any]]:
        lib = self.data.get("patch_library", {})
        if not isinstance(lib, dict):
            return []
        items = [dict(v) for v in lib.values() if isinstance(v, dict)]
        items.sort(key=lambda x: float(x.get("updated_at", 0.0)), reverse=True)
        return items[:limit]
