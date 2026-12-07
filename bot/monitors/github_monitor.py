from dataclasses import dataclass, field
import logging
import re
import time
from typing import Any
import xml.etree.ElementTree as ET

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
        self._etags: dict[str, str] = {}
        self._rate_limit_until: float = 0.0

    def _headers(self, etag: str = "") -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "botfordota2/1.0",
        }
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"
        if etag:
            headers["If-None-Match"] = etag
        return headers

    async def _get_json(
        self,
        session: aiohttp.ClientSession,
        url: str,
        etag: str = "",
    ) -> tuple[Any, str | None, bool]:
        """Returns (json_data, new_etag, is_not_modified)."""
        async with session.get(url, headers=self._headers(etag), timeout=aiohttp.ClientTimeout(total=20)) as resp:
            if resp.status == 304:
                return None, etag, True
            if resp.status in (403, 429):
                reset_ts = resp.headers.get("X-RateLimit-Reset")
                wait_sec = 300.0
                if reset_ts and reset_ts.isdigit():
                    wait_sec = max(60.0, float(int(reset_ts) - int(time.time()) + 5))
                self._rate_limit_until = time.monotonic() + min(wait_sec, 3600.0)
                logger.warning("GitHub API rate limit (%s) for %s; pausing REST API for %.0fs", resp.status, url, min(wait_sec, 3600.0))
                return None, None, False
            resp.raise_for_status()
            return await resp.json(), resp.headers.get("ETag"), False

    async def _poll_repo_atom(self, session: aiohttp.ClientSession, repo: str) -> list[RepoChange]:
        """Fallback to public commits.atom feed when REST API is rate-limited."""
        url = f"https://github.com/{repo}/commits.atom"
        async with session.get(url, headers={"User-Agent": "botfordota2/1.0"}, timeout=aiohttp.ClientTimeout(total=20)) as resp:
            if resp.status != 200:
                return []
            xml_text = await resp.text()

        root = ET.fromstring(xml_text)
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        entries = root.findall("atom:entry", ns)
        if not entries:
            return []

        def parse_entry(entry: ET.Element) -> tuple[str, str, str, str]:
            id_text = entry.findtext("atom:id", default="", namespaces=ns)
            sha = id_text.rsplit("/", 1)[-1].strip()
            title = entry.findtext("atom:title", default="", namespaces=ns).strip()
            updated = entry.findtext("atom:updated", default="", namespaces=ns).strip()
            link_el = entry.find("atom:link", ns)
            href = link_el.attrib.get("href", f"https://github.com/{repo}/commit/{sha}") if link_el is not None else f"https://github.com/{repo}/commit/{sha}"
            return sha, title, href, updated

        latest_sha, _, _, _ = parse_entry(entries[0])
        last_seen = self.state.get_last_commit(repo)
        if last_seen is None:
            self.state.set_last_commit(repo, latest_sha)
            logger.info("Seeded %s via Atom at %s", repo, latest_sha[:7])
            return []

        if last_seen == latest_sha:
            return []

        new_entries: list[tuple[str, str, str, str]] = []
        for entry in entries:
            sha, title, href, updated = parse_entry(entry)
            if sha == last_seen:
                break
            new_entries.append((sha, title, href, updated))

        new_entries.reverse()
        results: list[RepoChange] = []
        for sha, title, href, updated in new_entries:
            m = re.search(r"(\d+)\s+files?", title, re.IGNORECASE)
            files_cnt = int(m.group(1)) if m else 1
            is_major, reason, tag = classify_commit(
                repo=repo,
                message=title,
                files=[{"filename": ""}] * files_cnt,
                files_threshold=self.major_files_threshold,
            )
            results.append(
                RepoChange(
                    repo=repo,
                    sha=sha,
                    short_sha=sha[:7],
                    message=title,
                    html_url=href,
                    committed_at=updated,
                    files_changed=files_cnt,
                    file_names=[],
                    is_major=is_major,
                    major_reason=reason,
                    category_tag=tag,
                )
            )
        return results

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
        if time.monotonic() < self._rate_limit_until:
            return await self._poll_repo_atom(session, repo)

        last_seen = self.state.get_last_commit(repo)
        new_commits: list[dict[str, Any]] = []
        found_last_seen = False

        for page in range(1, 4):
            etag = self._etags.get(repo, "") if page == 1 else ""
            commits, new_etag, not_modified = await self._get_json(
                session, f"{self.BASE_URL}/repos/{repo}/commits?per_page=30&page={page}", etag=etag
            )
            if not_modified:
                return []
            if commits is None:
                return await self._poll_repo_atom(session, repo)
            if not isinstance(commits, list) or not commits:
                break
            if page == 1 and new_etag:
                self._etags[repo] = new_etag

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
            detail, _, _ = await self._get_json(session, f"{self.BASE_URL}/repos/{repo}/commits/{sha}")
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
