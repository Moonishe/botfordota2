from pathlib import Path

from bot.monitors.github_monitor import classify_commit
from bot.state import StateStore


def test_classify_commit_major_by_file_count() -> None:
    files = [{"filename": f"file_{i}.txt"} for i in range(25)]
    is_major, reason, tag = classify_commit(
        repo="muk-as/DOTA2_CLIENT",
        message="7011 | 25 files",
        files=files,
        files_threshold=20,
    )
    assert is_major is True
    assert "25" in reason
    assert tag == "#dota2_client"


def test_classify_commit_major_by_key_file() -> None:
    files = [{"filename": "game/dota/scripts/npc/npc_heroes.txt"}]
    is_major, reason, tag = classify_commit(
        repo="muk-as/DOTA2_CLIENT",
        message="minor update",
        files=files,
        files_threshold=20,
    )
    assert is_major is True
    assert "npc_heroes" in reason
    assert tag == "#dota2_client"


def test_classify_commit_minor() -> None:
    files = [{"filename": "localization/dota_russian.txt"}]
    is_major, reason, tag = classify_commit(
        repo="muk-as/DOTA2_WEB",
        message="501689139151766973_russian",
        files=files,
        files_threshold=20,
    )
    assert is_major is False
    assert reason == ""
    assert tag == "#dota2_web"


def test_state_store_persistence(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    store = StateStore(state_file)
    store.set_last_commit("muk-as/DOTA2_CLIENT", "abc1234")
    store.mark_patch_seen("7.42a")
    store.mark_news_seen("1851095567571964")

    reloaded = StateStore(state_file)
    assert reloaded.get_last_commit("muk-as/DOTA2_CLIENT") == "abc1234"
    assert reloaded.is_patch_seen("7.42a") is True
    assert reloaded.is_news_seen("1851095567571964") is True
    assert reloaded.is_patch_seen("7.99") is False


def test_state_store_feedback_toggle(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    likes, dislikes, _ = store.toggle_feedback("patch_7.42a", 101, "like")
    assert (likes, dislikes) == (1, 0)
    # Switch vote to dislike
    likes, dislikes, _ = store.toggle_feedback("patch_7.42a", 101, "dislike")
    assert (likes, dislikes) == (0, 1)
    # Toggle off
    likes, dislikes, _ = store.toggle_feedback("patch_7.42a", 101, "dislike")
    assert (likes, dislikes) == (0, 0)
