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


def test_ignore_deadlock_staging_and_keep_dota2_apps() -> None:
    # Deadlock Experimental client & server
    assert _is_ignored_commit(
        [
            {"filename": "steam_api/versions/3488080 - Deadlock Experimental.json"},
            {"filename": "steam_api/_HISTORY_by_date.txt"},
        ],
        "steam_api | 2 files",
    ) is True
    assert _is_ignored_commit(
        [{"filename": "steam_api/versions/3488100 - Deadlock Experimental Server.json"}],
        "steam_api | 1 file",
    ) is True

    # Dota 2 Staging client & server
    assert _is_ignored_commit(
        [{"filename": "steam_api/versions/2305270 - Dota 2 Staging.json"}],
        "steam_api | 1 file",
    ) is True
    assert _is_ignored_commit(
        [{"filename": "steam_api/versions/2305290 - Dota 2 Staging Server.json"}],
        "steam_api | 1 file",
    ) is True

    # Unknown non-Dota2 Steam app in steam_api/
    assert _is_ignored_commit(
        [{"filename": "steam_api/versions/730 - Counter-Strike 2.json"}],
        "steam_api | 1 file",
    ) is True

    # Atom-style message-only filtering
    assert _is_ignored_commit([], "3488080 - Deadlock Experimental | 1 file") is True
    assert _is_ignored_commit([], "2305270 - Dota 2 Staging | 1 file") is True

    # Allowed Dota 2 main app (570), server (373310), and dota2_* folders
    for allowed_path in (
        "steam_api/versions/570 - Dota 2.json",
        "steam_api/versions/373310 - Dota 2 Server.json",
        "dota2_heroes/global/bex.json",
        "dota2_abilities/global/bex_engorge.json",
        "dota2_items/global/item_blink.json",
        "dota2_news/123/123_english.json",
        "dota2_client/version.txt",
    ):
        assert _is_ignored_commit([{"filename": allowed_path}], "update") is False


def test_detect_new_hero_ability_and_english_news_as_major() -> None:
    hero_files = [
        {"filename": "dota2_heroes/global/bex.json", "status": "added"},
        {"filename": "dota2_heroes/_HISTORY_by_date.txt", "status": "modified"},
    ]
    is_major, reason, tag = classify_commit("muk-as/DOTA2_WEB", "dota2_heroes | 2 files", hero_files, 20)
    assert is_major is True
    assert reason == "Новый герой: bex"
    assert tag == "#dota2_web"

    ability_files = [
        {"filename": "dota2_abilities/global/bex_engorge.json", "status": "added"},
        {"filename": "dota2_abilities/_HISTORY_by_date.txt", "status": "modified"},
    ]
    is_major, reason, _ = classify_commit("muk-as/DOTA2_WEB", "dota2_abilities | 2 files", ability_files, 20)
    assert is_major is True
    assert reason == "Новая способность: bex_engorge"

    combined_files = [
        {"filename": "dota2_heroes/global/bex.json", "status": "added"},
        {"filename": "dota2_abilities/global/bex_engorge.json", "status": "added"},
    ]
    is_major, reason, _ = classify_commit("muk-as/DOTA2_WEB", "dota2_heroes | 2 files", combined_files, 20)
    assert is_major is True
    assert "Новый герой: bex" in reason
    assert "Новая способность: bex_engorge" in reason

    en_news_files = [
        {"filename": "dota2_news/999/999_english.json", "status": "added"},
        {"filename": "dota2_news/999/999_russian.json", "status": "added"},
    ]
    is_major, reason, tag = classify_commit("muk-as/DOTA2_WEB", "dota2_news | 2 files", en_news_files, 20)
    assert is_major is True
    assert reason == "Новая новость Dota 2"
    assert tag == "#dota2_news"


def test_bulk_translations_and_routine_binary_builds_not_major() -> None:
    # 30 news translation files (no added _english.json)
    langs = [
        "russian", "schinese", "tchinese", "koreana", "japanese", "french",
        "german", "spanish", "latam", "portuguese", "brazilian", "italian",
        "polish", "turkish", "thai", "vietnamese", "ukrainian", "czech",
        "danish", "dutch", "finnish", "greek", "hungarian", "norwegian",
        "romanian", "swedish", "bulgarian", "indonesian", "arabic",
    ]
    news_trans_files = [
        {"filename": f"dota2_news/689775938650507805/689775938650507805_{lang}.json", "status": "added"}
        for lang in langs
    ] + [{"filename": "dota2_news/_HISTORY_by_date.txt", "status": "modified"}]
    is_major, reason, tag = classify_commit("muk-as/DOTA2_WEB", "dota2_news | 30 files", news_trans_files, 20)
    assert is_major is False
    assert reason == ""
    assert tag == "#dota2_news"

    # 25 ability translation files
    ability_trans_files = [
        {"filename": f"dota2_abilities/{lang}/pudge_meat_hook.json", "status": "modified"}
        for lang in langs[:25]
    ]
    is_major, reason, _ = classify_commit("muk-as/DOTA2_WEB", "dota2_abilities | 25 files", ability_trans_files, 20)
    assert is_major is False
    assert reason == ""

    # Routine build 7021 with 31 rabin/radata/signatures/binary files
    routine_build_files = (
        [{"filename": f"game/dota/bin/linuxsteamrt64/libclient_{i}.so.rabin.txt"} for i in range(15)]
        + [{"filename": f"game/dota/bin/linuxsteamrt64/libserver_{i}.so.radata.txt"} for i in range(10)]
        + [{"filename": f"game/dota/bin/win64/client_{i}.dll.signatures"} for i in range(4)]
        + [{"filename": "game/dota/bin/win64/client.dll"}, {"filename": "game/dota/bin/linuxsteamrt64/libclient.so"}]
    )
    is_major, reason, tag = classify_commit("muk-as/DOTA2_CLIENT", "7021 | 31 files", routine_build_files, 20)
    assert is_major is False
    assert reason == ""
    assert tag == "#dota2_client"

    # Atom-style placeholder empty filenames should not trigger major threshold
    is_major_atom, _, _ = classify_commit(
        "muk-as/DOTA2_CLIENT",
        "7022 | 31 files",
        [{"filename": ""}] * 31,
        20,
    )
    assert is_major_atom is False


def test_summarize_commit_diff_ignores_noise_files() -> None:
    diff_text = summarize_commit_diff([
        {"filename": "game/dota/bin/linuxsteamrt64/libclient.so.rabin.txt", "patch": "+ sym"},
        {"filename": "game/dota/bin/linuxsteamrt64/libserver.so.radata.txt", "patch": "+ data"},
        {"filename": "game/dota/bin/win64/client.dll.signatures", "patch": "+ sig"},
        {"filename": "dota2_heroes/_HISTORY_by_date.txt", "patch": "+ hist"},
    ])
    assert diff_text == ""

    hero_diff = summarize_commit_diff([
        {"filename": "dota2_heroes/_HISTORY_by_date.txt", "patch": "+ hist"},
        {"filename": "dota2_heroes/global/bex.json", "status": "added"},
    ])
    assert "bex.json (новый)" in hero_diff
    assert "_HISTORY_" not in hero_diff
