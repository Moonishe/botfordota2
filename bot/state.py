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
