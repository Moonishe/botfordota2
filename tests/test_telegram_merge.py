from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import Settings
from bot.monitors.github_monitor import RepoChange
from bot.telegram_bot import DotaBotApp


def _make_change(sha: str, is_major: bool = True) -> RepoChange:
    return RepoChange(
        repo="muk-as/DOTA2_WEB",
        sha=sha,
        short_sha=sha[:7],
        message="dota2_heroes | 1 file",
        html_url=f"https://github.com/muk-as/DOTA2_WEB/commit/{sha}",
        committed_at="2026-12-10T05:47:00Z",
        files_changed=1,
        file_names=["dota2_heroes/global/bex.json"],
        is_major=is_major,
        major_reason="Новый герой: bex" if is_major else "",
        category_tag="#dota2_web",
    )


@pytest.mark.asyncio
async def test_major_live_edit_within_10m_window(tmp_path) -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        telegram_bot_token="123456:ABCdefGHIjklMNOpqrsTUVwxyz",
        telegram_chat_id="-1001",
        state_file=tmp_path / "state.json",
        output_dir=tmp_path / "output",
        major_merge_window_seconds=600,
    )
    app = DotaBotApp(settings)
    app.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=777))  # type: ignore[method-assign]
    app.bot.edit_message_text = AsyncMock()  # type: ignore[method-assign]
    app.bot.pin_chat_message = AsyncMock()  # type: ignore[method-assign]
    app.translator.summarize_client_updates_ru = AsyncMock(side_effect=["• Первый пост", "• Объединённый пост"])  # type: ignore[method-assign]

    await app._send_major_summary(None, [_make_change("aaa1111")])  # type: ignore[arg-type]
    assert app.bot.send_message.await_count == 1
    assert app.bot.edit_message_text.await_count == 0

    await app._send_major_summary(None, [_make_change("bbb2222")])  # type: ignore[arg-type]
    assert app.bot.send_message.await_count == 1
    assert app.bot.edit_message_text.await_count == 1
    assert len(app._active_major_changes) == 2
