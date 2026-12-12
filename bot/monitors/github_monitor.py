from dataclasses import dataclass, field
import logging
import re
import time
from typing import Any
import xml.etree.ElementTree as ET

import aiohttp

from bot.state import StateStore

logger = logging.getLogger(__name__)

MAJOR_FILES_MIN_THRESHOLD = 50

MAJOR_FILE_MARKERS = (
    "npc_heroes",
    "npc_abilities",
    "items.txt",
    "patchnotes",
)

GAMEPLAY_UI_PATH_MARKERS = (
    "scripts/",
    "panorama/",
    "dota_addons/",
    "dota2_heroes/",
    "dota2_abilities/",
    "dota2_items/",
)

_NEW_ACT_OR_EVENT_RE = re.compile(
    r"(?:^|[/_\-.])(?:act[_-]?\d+|crownfall|comic)(?:[/_\-.]|$)",
    re.IGNORECASE,
)

IGNORED_APP_MARKERS = (
    "team fortress 2",
    "440 - team fortress",
    "232250 - team fortress",
    "deadlock",
    "3488080",
    "3488100",
    "1422450",
    "dota 2 staging",
    "2305270",
    "2305290",
    "dota 2 test",
    "247040 - dota 2 test",
    "counter-strike",
)

ALLOWED_STEAM_APP_IDS = (
    "570",
    "373310",
)

ALLOWED_DOTA_WEB_PREFIXES = (
    "dota2_heroes",
    "dota2_abilities",
    "dota2_items",
    "dota2_news",
    "dota2_client",
)

NOISE_FILE_MARKERS = (
    "_history_",
    ".rabin.txt",
    ".radata.txt",
    ".signatures",
)

LOCALIZATION_LANGUAGES = (
    "english",
    "russian",
    "schinese",
    "tchinese",
    "koreana",
    "korean",
    "japanese",
    "french",
    "german",
    "spanish",
    "latam",
    "portuguese",
    "brazilian",
    "italian",
    "polish",
    "turkish",
    "thai",
    "vietnamese",
    "ukrainian",
    "czech",
    "danish",
    "dutch",
    "finnish",
    "greek",
    "hungarian",
    "norwegian",
    "romanian",
    "swedish",
    "bulgarian",
    "indonesian",
    "arabic",
)

_LANG_SUFFIX_RE = re.compile(
    r"_(?:" + "|".join(LOCALIZATION_LANGUAGES) + r")\.(?:txt|json)$",
    re.IGNORECASE,
)
NON_ENGLISH_LOCALIZATION_LANGUAGES = tuple(
    lang for lang in LOCALIZATION_LANGUAGES if lang != "english"
)
_NON_ENGLISH_LANG_SUFFIX_RE = re.compile(
    r"_(?:" + "|".join(NON_ENGLISH_LOCALIZATION_LANGUAGES) + r")\.(?:txt|json)$",
    re.IGNORECASE,
)
_NON_ENGLISH_MSG_RE = re.compile(
    r"_(?:" + "|".join(NON_ENGLISH_LOCALIZATION_LANGUAGES) + r")(?:\.(?:txt|json))?$",
    re.IGNORECASE,
)
_LANG_DIR_SET = frozenset(LOCALIZATION_LANGUAGES)
_NON_ENGLISH_LANG_DIR_SET = _LANG_DIR_SET - {"english"}
_STEAM_APP_FILE_RE = re.compile(r"^(\d+)\s*-\s*")

BINARY_DUMP_EXTENSIONS = (
    ".dll",
    ".so",
    ".dylib",
    ".exe",
    ".pdb",
    ".strings.txt",
    ".vtable.txt",
    ".exports.txt",
    ".imports.txt",
    ".symbols.txt",
)

BINARY_DIR_MARKERS = (
    "/bin/win64/",
    "/bin/win32/",
    "/bin/linuxsteamrt64/",
    "/bin/osx64/",
    "game/bin/",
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
    diff_summary: str = ""
    diff_snippet: str = ""
    is_major: bool = False
    major_reason: str = ""
    category_tag: str = "#dota2_update"

    def to_event_dict(self) -> dict[str, Any]:
        """Convert commit into the unified event dictionary consumed by the LLM Editorial Brain."""
        first_line = next((ln.strip() for ln in self.message.splitlines() if ln.strip()), "")
        title = first_line[:120] if first_line else self.short_sha
        parts = [p for p in (self.message, self.diff_summary, self.diff_snippet) if p]
        return {
            "source": f"github:{self.repo}",
            "id": self.sha,
            "title": title,
            "text": "\n".join(parts),
            "url": self.html_url,
            "files_changed": self.files_changed,
            "is_major_hint": self.is_major,
            "hint_reason": self.major_reason,
            "published_at": self.committed_at,
        }


def _is_noise_file(filename: str) -> bool:
    """Return True for auto-generated history/binary-signature noise files."""
    fn = filename.lower()
    return any(marker in fn for marker in NOISE_FILE_MARKERS)


def _is_localization_file(filename: str) -> bool:
    """Return True for translation/localization files (bulk language updates)."""
    fn = filename.lower().replace("\\", "/")
    if "localization/" in fn or "/resource/tokens" in fn:
        return True
    if _LANG_SUFFIX_RE.search(fn):
        return True
    parts = [p for p in fn.split("/") if p]
    if any(part in _LANG_DIR_SET for part in parts[:-1]):
        return True
    return False


def _is_non_english_localization_file(filename: str) -> bool:
    """Return True for non-English translation/localization files (e.g. _thai.json, _spanish.json)."""
    fn = filename.lower().replace("\\", "/")
    if _NON_ENGLISH_LANG_SUFFIX_RE.search(fn):
        return True
    parts = [p for p in fn.split("/") if p]
    if any(part in _NON_ENGLISH_LANG_DIR_SET for part in parts[:-1]):
        return True
    return False


def _is_binary_dump_file(filename: str) -> bool:
    """Return True for routine binary/symbol dump files in client builds."""
    fn = filename.lower().replace("\\", "/")
    if any(fn.endswith(ext) for ext in BINARY_DUMP_EXTENSIONS):
        return True
    if any(marker in fn for marker in BINARY_DIR_MARKERS):
        return True
    return False


def _is_gameplay_or_ui_file(filename: str) -> bool:
    """Return True for meaningful gameplay, script, or Panorama UI files."""
    fn = filename.lower().replace("\\", "/")
    if (
        not fn
        or _is_noise_file(fn)
        or _is_localization_file(fn)
        or _is_binary_dump_file(fn)
        or _is_ignored_file(fn)
    ):
        return False
    return any(marker in fn for marker in GAMEPLAY_UI_PATH_MARKERS)


def _is_ignored_file(filename: str) -> bool:
    """Return True if a single file belongs to a non-Dota2 or staging Steam app."""
    fn = filename.lower().replace("\\", "/")
    if any(marker in fn for marker in IGNORED_APP_MARKERS):
        return True

    basename = fn.rsplit("/", 1)[-1]
    app_match = _STEAM_APP_FILE_RE.match(basename)
    if app_match:
        return app_match.group(1) not in ALLOWED_STEAM_APP_IDS

    if fn.startswith("steam_api/") or "/steam_api/" in fn:
        if any(prefix in fn for prefix in ALLOWED_DOTA_WEB_PREFIXES):
            return False
        return not any(
            re.search(rf"(?:^|[/\s_-]){app_id}(?:\b|\s*-)", fn)
            for app_id in ALLOWED_STEAM_APP_IDS
        )

    return False


def _is_ignored_commit(files: list[dict[str, Any]], message: str) -> bool:
    """Skip non-Dota2/staging commits, pure _HISTORY_/noise commits, and non-English localization-only commits."""
    named_files = [f.get("filename", "") for f in files if f.get("filename")]
    if named_files:
        non_noise = [fn for fn in named_files if not _is_noise_file(fn)]
        if not non_noise:
            return True
        if all(_is_ignored_file(fn) or _is_non_english_localization_file(fn) for fn in non_noise):
            return True
        return False

    msg_l = message.lower().strip()
    if any(m in msg_l for m in IGNORED_APP_MARKERS):
        return True
    if "_history_" in msg_l:
        return True
    if _NON_ENGLISH_MSG_RE.search(msg_l):
        return True
    app_match = re.search(r"(?:^|\b)(\d+)\s*-\s*", msg_l)
    if app_match and app_match.group(1) not in ALLOWED_STEAM_APP_IDS:
        return True
    return False


def _extract_new_entity_name(file_info: dict[str, Any], folder: str) -> str | None:
    """Extract hero/ability stem when a new canonical JSON file is added."""
    if file_info.get("status") != "added":
        return None
    raw_name = (file_info.get("filename") or "").replace("\\", "/")
    fn_lower = raw_name.lower()
    if not fn_lower.endswith(".json"):
        return None

    prefix = f"{folder}/"
    if fn_lower.startswith(prefix):
        rel = raw_name[len(prefix):]
    elif f"/{prefix}" in fn_lower:
        idx = fn_lower.index(f"/{prefix}") + len(f"/{prefix}")
        rel = raw_name[idx:]
    else:
        return None

    parts = [p for p in rel.split("/") if p]
    if not parts:
        return None
    # Skip non-English translation subfolders (e.g. dota2_heroes/russian/bex.json)
    if len(parts) > 1 and parts[0].lower() in _NON_ENGLISH_LANG_DIR_SET:
        return None

    basename = parts[-1]
    if _LANG_SUFFIX_RE.search(basename) and not basename.lower().endswith("_english.json"):
        return None
    stem = basename[:-5]  # strip .json
    return stem or None


def summarize_commit_diff(files: list[dict[str, Any]]) -> str:
    """Extract a concise human-readable summary of what actually changed inside the commit files."""
    meaningful = [
        f for f in files
        if f.get("filename") and not _is_noise_file(f.get("filename", ""))
    ]
    if not meaningful:
        return ""

    highlights: list[str] = []
    for f in meaningful[:4]:
        fname = f.get("filename", "")
        short_name = fname.rsplit("/", 1)[-1]
        patch = f.get("patch", "") or ""
        # Look for simple version/number changes in JSON/txt patches
        removed = [ln[1:].strip() for ln in patch.splitlines() if ln.startswith("-") and not ln.startswith("---")]
        added = [ln[1:].strip() for ln in patch.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
        ver_old = next((re.search(r'"?(?:buildid|version|patch|timeupdated)"?\s*:\s*"?([^",\s]+)', x, re.I) for x in removed if re.search(r'"?(?:buildid|version|patch|timeupdated)"?\s*:\s*"?([^",\s]+)', x, re.I)), None)
        ver_new = next((re.search(r'"?(?:buildid|version|patch|timeupdated)"?\s*:\s*"?([^",\s]+)', x, re.I) for x in added if re.search(r'"?(?:buildid|version|patch|timeupdated)"?\s*:\s*"?([^",\s]+)', x, re.I)), None)
        if ver_old and ver_new and ver_old.group(1) != ver_new.group(1):
            highlights.append(f"{short_name}: {ver_old.group(1)} → {ver_new.group(1)}")
        elif added and not removed:
            highlights.append(f"{short_name} (+{len(added)} строк)")
        elif removed and added:
            highlights.append(f"{short_name} (~{len(added)} изм.)")
        elif f.get("status") == "added":
            highlights.append(f"{short_name} (новый)")
        else:
            highlights.append(short_name)

    extra = f" (+ ещё {len(meaningful) - len(highlights)})" if len(meaningful) > len(highlights) else ""
    return "; ".join(highlights) + extra


def extract_diff_snippet(files: list[dict[str, Any]], max_chars: int = 400) -> str:
    """Extract compact +/- lines from GitHub patches so LLM sees what actually changed inside files."""
    lines: list[str] = []
    used = 0
    for f in files:
        fn = f.get("filename", "")
        if _is_noise_file(fn) or _is_binary_dump_file(fn) or _is_ignored_file(fn):
            continue
        patch = f.get("patch", "") or ""
        if not patch:
            continue
        short_fn = fn.rsplit("/", 1)[-1]
        file_changes = [
            ln.strip()
            for ln in patch.splitlines()
            if (ln.startswith("+") or ln.startswith("-"))
            and not ln.startswith(("+++", "---"))
            and len(ln.strip()) > 2
        ][:6]
        if not file_changes:
            continue
        block = f"[{short_fn}] " + " | ".join(x[:90] for x in file_changes)
        if used + len(block) > max_chars:
            remaining = max_chars - used
            if remaining > 30:
                lines.append(block[:remaining])
            break
        lines.append(block)
        used += len(block) + 1
    return "\n".join(lines)


def classify_commit(
    repo: str,
    message: str,
    files: list[dict[str, Any]],
    files_threshold: int = MAJOR_FILES_MIN_THRESHOLD,
) -> tuple[bool, str, str]:
    """Determine whether a GitHub commit is strictly MAJOR, why, and its category tag."""
    meaningful_files = [
        f for f in files
        if f.get("filename") and not _is_noise_file(f.get("filename", ""))
    ]
    file_names = [f.get("filename", "").lower() for f in meaningful_files]
    msg_lower = message.lower()

    if "dota2_client" in repo.lower():
        tag = "#dota2_client"
    elif "dota2_news" in msg_lower or any("dota2_news" in fn for fn in file_names):
        tag = "#dota2_news"
    elif (
        "steam_api" in msg_lower
        or "app_info" in msg_lower
        or any("steam_api/" in fn or "app_info/" in fn for fn in file_names)
    ):
        tag = "#steam_api"
    elif "dota2_web" in repo.lower():
        tag = "#dota2_web"
    else:
        tag = "#dota2_update"

    # 1. New heroes and/or new abilities (canonical JSONs added)
    new_heroes: list[str] = []
    new_abilities: list[str] = []
    for f in meaningful_files:
        hero_name = _extract_new_entity_name(f, "dota2_heroes")
        if hero_name and hero_name not in new_heroes:
            new_heroes.append(hero_name)
        ability_name = _extract_new_entity_name(f, "dota2_abilities")
        if ability_name and ability_name not in new_abilities:
            new_abilities.append(ability_name)

    if new_heroes or new_abilities:
        reason_parts: list[str] = []
        if new_heroes:
            label = "Новый герой" if len(new_heroes) == 1 else "Новые герои"
            reason_parts.append(f"{label}: {', '.join(new_heroes[:3])}")
        if new_abilities:
            label = "Новая способность" if len(new_abilities) == 1 else "Новые способности"
            reason_parts.append(f"{label}: {', '.join(new_abilities[:3])}")
        return True, "; ".join(reason_parts), tag

    # 2. Brand-new English news announcement or new Act/Event added (never non-English translations)
    is_new_english_news = any(
        fn.endswith("_english.json")
        and f.get("status") == "added"
        and ("dota2_news" in fn or "dota2_news" in msg_lower)
        for f, fn in zip(meaningful_files, file_names)
    )
    if is_new_english_news or "dota2.com/newsentry" in msg_lower:
        return True, "Новая новость Dota 2", tag

    is_new_act_or_event = any(
        f.get("status") == "added"
        and not _is_non_english_localization_file(fn)
        and not _is_binary_dump_file(fn)
        and _NEW_ACT_OR_EVENT_RE.search(fn) is not None
        for f, fn in zip(meaningful_files, file_names)
    )
    if is_new_act_or_event:
        return True, "Новый акт / событие Dota 2", tag

    # 3. Core gameplay balance files (npc_heroes, npc_abilities, items.txt, patchnotes)
    substantive_files = [
        f for f in meaningful_files
        if not _is_localization_file(f.get("filename", ""))
        and not _is_binary_dump_file(f.get("filename", ""))
        and not _is_ignored_file(f.get("filename", ""))
    ]
    substantive_names = [f.get("filename", "").lower() for f in substantive_files]

    for marker in MAJOR_FILE_MARKERS:
        if any(marker in fn for fn in substantive_names):
            return True, f"Затронут игровой файл ({marker})", tag

    # 4. Large-scale gameplay/scripts/panorama update (>= 50 meaningful files, never routine 20-file noise)
    effective_threshold = max(files_threshold, MAJOR_FILES_MIN_THRESHOLD)
    gameplay_ui_files = [
        f for f in meaningful_files
        if _is_gameplay_or_ui_file(f.get("filename", ""))
    ]
    if len(gameplay_ui_files) >= effective_threshold:
        return True, f"Крупное обновление ({len(gameplay_ui_files)} игровых файлов)", tag

    return False, "", tag


class GitHubMonitor:
    """Polls muk-as/DOTA2_CLIENT and muk-as/DOTA2_WEB for new commits."""

    BASE_URL = "https://api.github.com"

    def __init__(
        self,
        repos: list[str],
        state: StateStore,
        github_token: str = "",
        major_files_threshold: int = MAJOR_FILES_MIN_THRESHOLD,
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
            if _is_ignored_commit([], title):
                if not results:
                    self.state.set_last_commit(repo, sha)
                continue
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
        pending_etag: str | None = None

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
                # Tentative; cleared below if any commit detail fails
                pending_etag = new_etag

            if last_seen is None:
                # First run: seed current head without flooding
                latest_sha = commits[0]["sha"]
                self.state.set_last_commit(repo, latest_sha)
                if pending_etag:
                    self._etags[repo] = pending_etag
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
            if pending_etag:
                self._etags[repo] = pending_etag
            return []

        if not found_last_seen:
            logger.warning("Last seen commit %s not found in recent 90 commits of %s; processing fetched window.", last_seen[:7], repo)

        # Process oldest to newest
        new_commits.reverse()
        results: list[RepoChange] = []
        detail_failed = False

        for c in new_commits:
            sha = c["sha"]
            detail, _, _ = await self._get_json(session, f"{self.BASE_URL}/repos/{repo}/commits/{sha}")
            if not detail:
                logger.warning("Stopping %s poll at %s due to missing commit details.", repo, sha[:7])
                detail_failed = True
                break

            raw_files = detail.get("files", [])
            msg = detail.get("commit", {}).get("message", "").strip()
            if _is_ignored_commit(raw_files, msg):
                if not results:
                    self.state.set_last_commit(repo, sha)
                continue

            # Filter out ignored app files in mixed commits
            files = [f for f in raw_files if not _is_ignored_file(f.get("filename", ""))] or raw_files

            committed_at = detail.get("commit", {}).get("committer", {}).get("date", "")
            html_url = detail.get("html_url", f"https://github.com/{repo}/commit/{sha}")
            meaningful_names = [
                f.get("filename", "")
                for f in files
                if f.get("filename") and not _is_noise_file(f.get("filename", ""))
            ]
            diff_summary = summarize_commit_diff(files)
            diff_snippet = extract_diff_snippet(files)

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
                    files_changed=len(meaningful_names) or len(files),
                    file_names=meaningful_names[:15],
                    diff_summary=diff_summary,
                    diff_snippet=diff_snippet,
                    is_major=is_major,
                    major_reason=reason,
                    category_tag=tag,
                )
            )

        if detail_failed:
            self._etags.pop(repo, None)
        elif not results and pending_etag:
            self._etags[repo] = pending_etag

        return results
