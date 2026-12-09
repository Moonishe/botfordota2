from pathlib import Path

from bot.monitors.github_monitor import _is_ignored_commit, classify_commit, summarize_commit_diff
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


def test_ignore_tf2_and_news_localization_not_major() -> None:
    tf2_files = [
        {"filename": "steam_api/versions/440 - Team Fortress 2.json"},
        {"filename": "steam_api/_HISTORY_by_date.txt"},
    ]
    assert _is_ignored_commit(tf2_files, "steam_api | 2 files") is True

    thai_news = [
        {"filename": "dota2_news/689775938650507805/689775938650507805_thai.json", "status": "added"},
        {"filename": "dota2_news/_HISTORY_by_date.txt", "status": "modified"},
    ]
    is_major, _, tag = classify_commit("muk-as/DOTA2_WEB", "dota2_news | 2 files", thai_news, 20)
    assert is_major is False
    assert tag == "#dota2_news"

    en_news = [
        {"filename": "dota2_news/689775938650507805/689775938650507805_english.json", "status": "added"},
    ]
    is_major_en, _, _ = classify_commit("muk-as/DOTA2_WEB", "dota2_news | 1 file", en_news, 20)
    assert is_major_en is True

    diff_text = summarize_commit_diff([
        {"filename": "steam_api/versions/570 - Dota 2.json", "patch": '- "buildid": "6301"\n+ "buildid": "6302"'},
        {"filename": "steam_api/_HISTORY_by_date.txt", "patch": "+ line"},
    ])
    assert "570 - Dota 2.json: 6301 → 6302" in diff_text
    assert "_HISTORY_" not in diff_text
