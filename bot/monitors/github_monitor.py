from dataclasses import dataclass, field
import logging
from typing import Any

import aiohttp

from bot.state import StateStore

logger = logging.getLogger(__name__)

MAJOR_FILE_MARKERS = (
    "npc_heroes",
    "npc_abilities",
    "items.txt",
    "patchnotes",
    "client.dll",
    "server.dll",
    "libclient",
    "libserver",
    "dota2_news",
)


@dataclass
class RepoChange:
    repo: str
    sha: str
    short_sha: str
    message: str
    html_url: str
    committed_at: str
    files_changed: int
    file_names: list[str] = field(default_factory=list)
    is_major: bool = False
    major_reason: str = ""
    category_tag: str = "#dota2_update"


def classify_commit(
    repo: str,
    message: str,
    files: list[dict[str, Any]],
    files_threshold: int,
) -> tuple[bool, str, str]:
    """Determine whether a GitHub commit is MAJOR, why, and its category tag."""
    files_count = len(files)
    file_names = [f.get("filename", "").lower() for f in files]
    msg_lower = message.lower()

    if "dota2_client" in repo.lower():
        tag = "#dota2_client"
    elif "dota2_news" in msg_lower or any("news" in fn for fn in file_names):
        tag = "#dota2_news"
    elif "steam_api" in msg_lower or "app_info" in msg_lower:
        tag = "#steam_api"
    elif "dota2_web" in repo.lower():
        tag = "#dota2_web"
    else:
        tag = "#dota2_update"

    if files_count >= files_threshold:
        return True, f"Изменено файлов: {files_count} (>= {files_threshold})", tag

    for marker in MAJOR_FILE_MARKERS:
        if any(marker in fn for fn in file_names):
            return True, f"Затронут ключевой файл ({marker})", tag

    if "newsentry" in msg_lower or "dota2.com/newsentry" in msg_lower:
        return True, "Новый пост / новость Dota 2", tag

    if ("570 - dota 2" in msg_lower or "373310 - dota 2 server" in msg_lower) and files_count >= 5:
        return True, f"Обновление версии клиента/сервера ({files_count} файлов)", tag

    return False, "", tag


class GitHubMonitor:
    """Polls muk-as/DOTA2_CLIENT and muk-as/DOTA2_WEB for new commits."""

    BASE_URL = "https://api.github.com"

    def __init__(
        self,
        repos: list[str],
        state: StateStore,
        github_token: str = "",
        major_files_threshold: int = 20,
    ) -> None:
        self.repos = repos
        self.state = state
        self.github_token = github_token
        self.major_files_threshold = major_files_threshold

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "botfordota2/1.0",
        }
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"
        return headers

    async def _get_json(self, session: aiohttp.ClientSession, url: str) -> Any:
        async with session.get(url, headers=self._headers(), timeout=aiohttp.ClientTimeout(total=20)) as resp:
            if resp.status == 403:
                logger.warning("GitHub API rate limit or 403 for %s", url)
                return None
            resp.raise_for_status()
            return await resp.json()

    async def poll(self, session: aiohttp.ClientSession) -> list[RepoChange]:
        changes: list[RepoChange] = []
        for repo in self.repos:
            try:
                repo_changes = await self._poll_repo(session, repo)
                changes.extend(repo_changes)
            except Exception as exc:
                logger.exception("Error polling GitHub repo %s: %s", repo, exc)
        return changes

    async def _poll_repo(self, session: aiohttp.ClientSession, repo: str) -> list[RepoChange]:
        last_seen = self.state.get_last_commit(repo)
        new_commits: list[dict[str, Any]] = []
        found_last_seen = False

        for page in range(1, 4):
            commits = await self._get_json(
                session, f"{self.BASE_URL}/repos/{repo}/commits?per_page=30&page={page}"
            )
            if not commits or not isinstance(commits, list):
                break

            if last_seen is None:
                # First run: seed current head without flooding
                latest_sha = commits[0]["sha"]
                self.state.set_last_commit(repo, latest_sha)
                logger.info("Seeded %s at %s", repo, latest_sha[:7])
                return []

            for c in commits:
                if c["sha"] == last_seen:
                    found_last_seen = True
                    break
                new_commits.append(c)

            if found_last_seen or len(commits) < 30:
                break

        if not new_commits:
            return []

        if not found_last_seen:
            logger.warning("Last seen commit %s not found in recent 90 commits of %s; processing fetched window.", last_seen[:7], repo)

        # Process oldest to newest
        new_commits.reverse()
        results: list[RepoChange] = []

        for c in new_commits:
            sha = c["sha"]
            detail = await self._get_json(session, f"{self.BASE_URL}/repos/{repo}/commits/{sha}")
            if not detail:
                logger.warning("Stopping %s poll at %s due to missing commit details.", repo, sha[:7])
                break

            files = detail.get("files", [])
            msg = detail.get("commit", {}).get("message", "").strip()
            committed_at = detail.get("commit", {}).get("committer", {}).get("date", "")
            html_url = detail.get("html_url", f"https://github.com/{repo}/commit/{sha}")

            is_major, reason, tag = classify_commit(
                repo=repo,
                message=msg,
                files=files,
                files_threshold=self.major_files_threshold,
            )

            results.append(
                RepoChange(
                    repo=repo,
                    sha=sha,
                    short_sha=sha[:7],
                    message=msg,
                    html_url=html_url,
                    committed_at=committed_at,
                    files_changed=len(files),
                    file_names=[f.get("filename", "") for f in files[:25]],
                    is_major=is_major,
                    major_reason=reason,
                    category_tag=tag,
                )
            )

        return results
