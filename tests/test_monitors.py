from pathlib import Path
from unittest.mock import MagicMock

import pytest

from bot.monitors.github_monitor import (
    GitHubMonitor,
    RepoChange,
    _is_ignored_commit,
    classify_commit,
    summarize_commit_diff,
)
from bot.monitors.telegram_channel_monitor import (
    ChannelPost,
    TelegramChannelMonitor,
    classify_channel_post,
    parse_telegram_channel_html,
)
from bot.state import StateStore


def test_classify_commit_major_by_file_count() -> None:
    # 25 generic files (old threshold) must NOT be major anymore
    generic_files = [{"filename": f"file_{i}.txt"} for i in range(25)]
    is_major, reason, tag = classify_commit(
        repo="muk-as/DOTA2_CLIENT",
        message="7011 | 25 files",
        files=generic_files,
        files_threshold=20,
    )
    assert is_major is False
    assert reason == ""
    assert tag == "#dota2_client"

    # 49 gameplay/scripts/panorama files must NOT be major
    under_threshold = [
        {"filename": f"game/dota/scripts/vscripts/mod_{i}.lua"} for i in range(49)
    ]
    is_major_49, _, _ = classify_commit(
        repo="muk-as/DOTA2_CLIENT",
        message="7028 | 49 files",
        files=under_threshold,
        files_threshold=20,
    )
    assert is_major_49 is False

    # 60 non-gameplay files (e.g. Protobufs / misc metadata) must NOT be major
    non_gameplay = [{"filename": f"Protobufs/msg_{i}.proto"} for i in range(60)]
    is_major_proto, _, _ = classify_commit(
        repo="muk-as/DOTA2_CLIENT",
        message="7028 | 60 files",
        files=non_gameplay,
        files_threshold=50,
    )
    assert is_major_proto is False

    # >= 50 meaningful gameplay/scripts/panorama files IS major
    gameplay_ui_files = (
        [{"filename": f"game/dota/scripts/vscripts/ability_{i}.lua"} for i in range(30)]
        + [{"filename": f"game/dota/panorama/layout/hud_{i}.xml"} for i in range(25)]
    )
    is_major_55, reason_55, tag_55 = classify_commit(
        repo="muk-as/DOTA2_CLIENT",
        message="7030 | 55 files",
        files=gameplay_ui_files,
        files_threshold=50,
    )
    assert is_major_55 is True
    assert "55" in reason_55
    assert tag_55 == "#dota2_client"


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


def test_ignore_pure_history_and_non_english_localization_commits() -> None:
    # Pure _HISTORY_* commit -> ignored
    assert _is_ignored_commit(
        [{"filename": "dota2_news/_HISTORY_by_date.txt", "status": "modified"}],
        "dota2_news | 1 file",
    ) is True

    # Pure rabin/radata/signatures noise commit -> ignored
    assert _is_ignored_commit(
        [
            {"filename": "game/dota/bin/linuxsteamrt64/libclient.so.rabin.txt"},
            {"filename": "game/dota/bin/win64/client.dll.signatures"},
        ],
        "7029 | 2 files",
    ) is True

    # Pure non-English dota2_news localization commits -> ignored
    for lang in ("thai", "spanish", "danish", "ukrainian", "schinese", "tchinese", "russian"):
        assert _is_ignored_commit(
            [
                {"filename": f"dota2_news/689775938650507805/689775938650507805_{lang}.json", "status": "added"},
                {"filename": "dota2_news/_HISTORY_by_date.txt", "status": "modified"},
            ],
            "dota2_news | 2 files",
        ) is True

    # Non-English ability/hero subfolder localization only -> ignored
    assert _is_ignored_commit(
        [
            {"filename": "dota2_abilities/ukrainian/pudge_meat_hook.json", "status": "modified"},
            {"filename": "dota2_abilities/schinese/pudge_meat_hook.json", "status": "modified"},
        ],
        "dota2_abilities | 2 files",
    ) is True

    # Atom-style message-only non-English localization commit -> ignored
    assert _is_ignored_commit([], "501689139151766973_thai") is True
    assert _is_ignored_commit([], "dota2_news/_HISTORY_by_date.txt") is True

    # Mixed commit containing English news + non-English translations -> NOT ignored
    assert _is_ignored_commit(
        [
            {"filename": "dota2_news/999/999_english.json", "status": "added"},
            {"filename": "dota2_news/999/999_thai.json", "status": "added"},
        ],
        "dota2_news | 2 files",
    ) is False

    # Dota 2 (570) and Dota 2 Server (373310) version ticks -> NOT ignored, but is_major=False
    tick_files = [
        {"filename": "steam_api/versions/570 - Dota 2.json", "status": "modified"},
        {"filename": "steam_api/versions/373310 - Dota 2 Server.json", "status": "modified"},
        {"filename": "steam_api/app_info/570_depot_1.json", "status": "modified"},
        {"filename": "steam_api/app_info/570_depot_2.json", "status": "modified"},
        {"filename": "steam_api/app_info/570_depot_3.json", "status": "modified"},
        {"filename": "steam_api/app_info/570_depot_4.json", "status": "modified"},
    ]
    assert _is_ignored_commit(tick_files, "570 - Dota 2 | 6 files") is False
    is_major_tick, reason_tick, tag_tick = classify_commit(
        "muk-as/DOTA2_WEB",
        "570 - Dota 2 | 6 files",
        tick_files,
        files_threshold=50,
    )
    assert is_major_tick is False
    assert reason_tick == ""
    assert tag_tick == "#steam_api"


def test_detect_new_act_as_major_and_repo_change_to_event_dict() -> None:
    act_files = [
        {"filename": "game/dota/panorama/layout/events/act_2_map.xml", "status": "added"},
    ]
    is_major, reason, _ = classify_commit("muk-as/DOTA2_CLIENT", "7035 | 1 file", act_files, 50)
    assert is_major is True
    assert "акт" in reason.lower()

    change = RepoChange(
        repo="muk-as/DOTA2_CLIENT",
        sha="abcdef1234567890",
        short_sha="abcdef1",
        message="7035 | 1 file",
        html_url="https://github.com/muk-as/DOTA2_CLIENT/commit/abcdef1234567890",
        committed_at="2026-12-12T10:00:00Z",
        files_changed=1,
        diff_summary="act_2_map.xml (новый)",
        diff_snippet="[act_2_map.xml] + <Panel id='Act2'/>",
        is_major=True,
        major_reason=reason,
    )
    ev = change.to_event_dict()
    assert ev["source"] == "github:muk-as/DOTA2_CLIENT"
    assert ev["id"] == "abcdef1234567890"
    assert ev["is_major_hint"] is True
    assert ev["hint_reason"] == reason
    assert "act_2_map.xml" in ev["text"]


SAMPLE_DATAVPK_HTML = """
<!DOCTYPE html>
<html><body>
<div class="tgme_widget_message_wrap js-widget_message_wrap">
  <div class="tgme_widget_message service_message js-widget_message" data-post="DataVPK/190">
    <div class="tgme_widget_message_service_date">December 10</div>
  </div>
</div>
<div class="tgme_widget_message_wrap js-widget_message_wrap">
  <div class="tgme_widget_message js-widget_message" data-post="DataVPK/192">
    <div class="tgme_widget_message_bubble">
      <a class="tgme_widget_message_reply" href="https://t.me/DataVPK/185">
        <div class="tgme_widget_message_text js-message_reply_text" dir="auto">Quoted text must not leak!</div>
      </a>
      <div class="tgme_widget_message_text js-message_text" dir="auto">👳 DataVPK | DataVPK.com</div>
      <div class="tgme_widget_message_footer">
        <a class="tgme_widget_message_date" href="https://t.me/DataVPK/192">
          <time datetime="2026-12-10T02:41:35+00:00" class="time">02:41</time>
        </a>
      </div>
    </div>
  </div>
</div>
<div class="tgme_widget_message_wrap js-widget_message_wrap">
  <div class="tgme_widget_message js-widget_message" data-post="DataVPK/194">
    <div class="tgme_widget_message_bubble">
      <div class="tgme_widget_message_photo_wrap"></div>
      <div class="tgme_widget_message_footer">
        <a class="tgme_widget_message_date" href="https://t.me/DataVPK/194">
          <time datetime="2026-12-10T12:40:37+00:00" class="time">12:40</time>
        </a>
      </div>
    </div>
  </div>
</div>
<div class="tgme_widget_message_wrap js-widget_message_wrap">
  <div class="tgme_widget_message js-widget_message" data-post="DataVPK/195">
    <div class="tgme_widget_message_bubble">
      <div class="tgme_widget_message_text js-message_text" dir="auto"><div class="tgme_widget_message_text js-message_text" dir="auto">По всей видимости сет для ЦМ &quot;prototype&quot; использовался для Bex</div></div>
      <div class="tgme_widget_message_footer">
        <a class="tgme_widget_message_date" href="https://t.me/DataVPK/195">
          <time datetime="2026-12-10T13:25:32+00:00" class="time">13:25</time>
        </a>
      </div>
    </div>
  </div>
</div>
<div class="tgme_widget_message_wrap js-widget_message_wrap">
  <div class="tgme_widget_message js-widget_message" data-post="DataVPK/197">
    <div class="tgme_widget_message_bubble">
      <a class="tgme_widget_message_reply" href="https://t.me/DataVPK/186">
        <div class="tgme_widget_message_text js-message_reply_text" dir="auto">Old replied message</div>
      </a>
      <div class="tgme_widget_message_text js-message_text" dir="auto"><b>БАЛАНСНЫЙ ПАТЧ ДЛЯ БАЛАГАНА БЕЗУМИЯ</b><br/><br/><tg-emoji emoji-id="1"><i class="emoji"><b>🚇</b></i></tg-emoji> <b>Dota 2</b>: <code>7026 → 7028</code><br/><blockquote>1. <b>Rod of Atos</b> и <b>Gleipnir</b> наносят урон при касте.<br/>2. Prince&#39;s Knife работает как Mage Slayer.</blockquote></div>
      <div class="tgme_widget_message_footer">
        <a class="tgme_widget_message_date" href="https://t.me/DataVPK/197">
          <time datetime="2026-12-11T22:12:02+00:00" class="time">22:12</time>
        </a>
      </div>
    </div>
  </div>
</div>
</body></html>
"""

SAMPLE_DATAVPKCHANGES_HTML = """
<!DOCTYPE html>
<html><body>
<div class="tgme_widget_message_wrap js-widget_message_wrap">
  <div class="tgme_widget_message js-widget_message" data-post="DataVPKchanges/563">
    <div class="tgme_widget_message_bubble">
      <div class="tgme_widget_message_text js-message_text" dir="auto"><b>НОВЫЙ ПАТЧ - 174 МБ</b><br/><br/><b>Dota 2</b>: <code>7028 → 7029</code></div>
      <div class="tgme_widget_message_footer">
        <a class="tgme_widget_message_date" href="https://t.me/DataVPKchanges/563">
          <time datetime="2026-12-12T00:10:46+00:00" class="time">00:10</time>
        </a>
      </div>
    </div>
  </div>
</div>
<div class="tgme_widget_message_wrap js-widget_message_wrap">
  <div class="tgme_widget_message js-widget_message" data-post="DataVPKchanges/564">
    <div class="tgme_widget_message_bubble">
      <div class="tgme_widget_message_text js-message_text" dir="auto"><b>7029 загружен на DATA.VPK</b><br/><br/>&nbsp;&nbsp;&nbsp;&nbsp;Локализация: 74<br/>&nbsp;&nbsp;&nbsp;&nbsp;Изменения в Коде: 22</div>
      <div class="tgme_widget_message_footer">
        <a class="tgme_widget_message_date" href="https://t.me/DataVPKchanges/564">
          <time datetime="2026-12-12T00:12:44+00:00" class="time">00:12</time>
        </a>
      </div>
    </div>
  </div>
</div>
</body></html>
"""


def test_parse_telegram_channel_html_real_structure() -> None:
    posts, max_id = parse_telegram_channel_html(SAMPLE_DATAVPK_HTML, "DataVPK")
    assert max_id == 197
    # Service (#190), watermark-only (#192), media-only (#194) skipped -> only #195 and #197
    assert [p.post_id for p in posts] == [195, 197]

    p195 = posts[0]
    assert p195.url == "https://t.me/DataVPK/195"
    assert p195.published_at == "2026-12-10T13:25:32+00:00"
    assert p195.text == 'По всей видимости сет для ЦМ "prototype" использовался для Bex'
    assert p195.is_major_hint is False

    p197 = posts[1]
    assert p197.url == "https://t.me/DataVPK/197"
    assert p197.published_at == "2026-12-11T22:12:02+00:00"
    assert "Old replied message" not in p197.text
    assert "БАЛАНСНЫЙ ПАТЧ ДЛЯ БАЛАГАНА БЕЗУМИЯ" in p197.text
    assert "Prince's Knife" in p197.text
    assert "\n" in p197.text
    assert p197.is_major_hint is True

    ev = p197.to_event_dict()
    assert ev["source"] == "telegram:datavpk"
    assert ev["id"] == "197"
    assert ev["url"] == "https://t.me/DataVPK/197"
    assert ev["files_changed"] == 0
    assert ev["is_major_hint"] is True

    changes_posts, changes_max = parse_telegram_channel_html(SAMPLE_DATAVPKCHANGES_HTML, "DataVPKchanges")
    assert changes_max == 564
    assert [p.post_id for p in changes_posts] == [563, 564]
    assert all(p.is_major_hint is False for p in changes_posts)
    assert "\xa0" not in changes_posts[1].text
    assert "Локализация: 74\nИзменения в Коде: 22" in changes_posts[1].text


class _FakeResponse:
    def __init__(self, status: int, text: str) -> None:
        self.status = status
        self._text = text

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


@pytest.mark.asyncio
async def test_telegram_channel_monitor_seed_poll_and_manual_ack(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    monitor = TelegramChannelMonitor(["DataVPK", "DataVPKchanges"], store)

    pages = {
        "https://t.me/s/DataVPK": SAMPLE_DATAVPK_HTML,
        "https://t.me/s/DataVPKchanges": SAMPLE_DATAVPKCHANGES_HTML,
    }
    session = MagicMock()
    session.get.side_effect = lambda url, **kwargs: _FakeResponse(200, pages[url])

    # First run seeds latest post_id without flooding
    initial = await monitor.poll(session)
    assert initial == []
    assert monitor.get_last_channel_post("DataVPK") == 197
    assert monitor.get_last_channel_post("DataVPKchanges") == 564

    # Verify persistence across reload
    reloaded = StateStore(tmp_path / "state.json")
    monitor2 = TelegramChannelMonitor(["DataVPK", "DataVPKchanges"], reloaded)
    assert monitor2.get_last_channel_post("DataVPK") == 197

    # Simulate two new posts arriving on DataVPK (out of order in HTML to verify sorting)
    pages["https://t.me/s/DataVPK"] = SAMPLE_DATAVPK_HTML.replace(
        "</body></html>",
        """
        <div class="tgme_widget_message_wrap"><div class="tgme_widget_message" data-post="DataVPK/199">
          <div class="tgme_widget_message_text js-message_text">Second new post</div>
          <time datetime="2026-12-12T12:05:00+00:00"></time>
        </div></div>
        <div class="tgme_widget_message_wrap"><div class="tgme_widget_message" data-post="DataVPK/198">
          <div class="tgme_widget_message_text js-message_text">First new post</div>
          <time datetime="2026-12-12T12:00:00+00:00"></time>
        </div></div>
        </body></html>
        """,
    )

    unseen = await monitor2.poll(session)
    assert isinstance(unseen[0], ChannelPost)
    assert [(p.channel, p.post_id) for p in unseen] == [("DataVPK", 198), ("DataVPK", 199)]
    # State MUST NOT advance before caller acknowledges!
    assert monitor2.get_last_channel_post("DataVPK") == 197

    # Polling again without ack returns the same posts
    unseen_again = await monitor2.poll(session)
    assert [p.post_id for p in unseen_again] == [198, 199]

    # Acknowledge post 198 -> only 199 remains
    monitor2.ack_channel_post("DataVPK", 198)
    assert monitor2.get_last_channel_post("DataVPK") == 198
    remaining = await monitor2.poll(session)
    assert [p.post_id for p in remaining] == [199]

    # Acknowledge post 199, and verify monotonic guard ignores older id
    monitor2.ack_channel_post("DataVPK", 199)
    monitor2.ack_channel_post("DataVPK", 195)
    assert monitor2.get_last_channel_post("DataVPK") == 199
    assert monitor2.get_last_channel_post("datavpk") == 199
    assert await monitor2.poll(session) == []


def test_classify_channel_post_requires_explicit_major_keyword_not_length() -> None:
    # Long routine post (>= 240 chars) without any explicit major keyword must NOT be major
    long_routine = (
        "Небольшие технические изменения в файлах локализации и косметических предметах клиента. "
        "Обновлены строки интерфейса, исправлены мелкие опечатки в описаниях наборов и турнирных билетов. "
        "Также Valve подправила порядок отображения нескольких иконок в меню профиля и арсенала, "
        "никаких изменений баланса или новых механик в этом обновлении не найдено."
    )
    assert len(long_routine) >= 240
    is_major, reason = classify_channel_post("DataVPK", long_routine)
    assert is_major is False
    assert reason == ""

    # Explicit major keywords DO trigger major hint
    for sample in (
        "В файлах игры найден новый герой Bex с несколькими заготовками анимаций и моделей!",
        "Вышел новый акт ивента с новой картой и наградами для всех игроков Dota 2!",
        "Обнаружена новая Arcana на популярного героя с альтернативными стилями в клиенте!",
        "Вышел крупный геймплейный патч с переработкой экономики и талантов большинства героев!",
    ):
        flag, hint = classify_channel_post("DataVPK", sample)
        assert flag is True, sample
        assert hint


def test_channel_case_insensitive_normalization_and_html_external_links(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    # Simulate legacy mixed-case state key
    store.data["last_channel_posts"]["DataVPK"] = 100
    store.save()

    monitor = TelegramChannelMonitor(["DataVPK", "datavpk", "@DATAVPK"], store)
    assert monitor.channels == ["DataVPK"]
    assert monitor.get_last_channel_post("datavpk") == 100
    assert monitor.get_last_channel_post("DataVPK") == 100

    monitor.ack_channel_post("datavpk", 105)
    assert monitor.get_last_channel_post("DataVPK") == 105
    assert list(store.data["last_channel_posts"].keys()) == ["datavpk"]

    p_upper = ChannelPost("DataVPK", 10, "https://t.me/DataVPK/10", "Test", "")
    p_lower = ChannelPost("datavpk", 10, "https://t.me/datavpk/10", "Test", "")
    assert p_upper.to_event_dict()["source"] == p_lower.to_event_dict()["source"] == "telegram:datavpk"

    html_with_links = """
    <div class="tgme_widget_message" data-post="DataVPK/201">
      <div class="tgme_widget_message_text js-message_text">
        Вышел <a href="https://www.dota2.com/patches/7.40b">балансный патч 7.40b</a>!<br/>
        Прямая ссылка: <a href="https://www.dota2.com/newsentry/12345">https://www.dota2.com/newsentry/12345</a><br/>
        Канал: <a href="https://t.me/DataVPK">@DataVPK</a>
      </div>
      <time datetime="2026-12-12T10:00:00+00:00"></time>
    </div>
    """
    posts, _ = parse_telegram_channel_html(html_with_links, "DataVPK")
    assert len(posts) == 1
    text = posts[0].text
    assert "балансный патч 7.40b (https://www.dota2.com/patches/7.40b)" in text
    assert text.count("https://www.dota2.com/newsentry/12345") == 1
    assert "https://t.me/DataVPK" not in text


class _FakeJsonResponse:
    def __init__(self, status: int, data=None, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._data = data
        self.headers = headers or {}

    async def json(self):
        return self._data

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    async def __aenter__(self) -> "_FakeJsonResponse":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


@pytest.mark.asyncio
async def test_github_monitor_pending_etag_preserved_across_pages_and_no_new_commits(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    repo = "muk-as/DOTA2_WEB"
    store.set_last_commit(repo, "sha_last")
    monitor = GitHubMonitor([repo], store)

    # 1. No new commits -> pending_etag is saved so next poll gets 304 Not Modified
    seen_etags: list[str] = []

    def fake_get_no_new(url: str, headers: dict[str, str], **kwargs):
        seen_etags.append(headers.get("If-None-Match", ""))
        if headers.get("If-None-Match") == '"etag-idle"':
            return _FakeJsonResponse(304)
        return _FakeJsonResponse(200, [{"sha": "sha_last"}], {"ETag": '"etag-idle"'})

    session = MagicMock()
    session.get.side_effect = fake_get_no_new

    assert await monitor._poll_repo(session, repo) == []
    assert monitor._etags[repo] == '"etag-idle"'
    assert await monitor._poll_repo(session, repo) == []
    assert seen_etags == ["", '"etag-idle"']

    # 2. Multi-page poll where page 2 has no ETag and all commits are ignored -> page 1 ETag is NOT overwritten with None
    monitor._etags.clear()
    page1_commits = [{"sha": f"sha_p1_{i}"} for i in range(30)]
    page2_commits = [{"sha": "sha_p2_0"}, {"sha": "sha_last"}]

    def fake_get_multipage(url: str, headers: dict[str, str], **kwargs):
        if "page=1" in url:
            return _FakeJsonResponse(200, page1_commits, {"ETag": '"etag-page1"'})
        if "page=2" in url:
            return _FakeJsonResponse(200, page2_commits, {})
        # All commit details are ignored _HISTORY_ commits -> results stays empty
        return _FakeJsonResponse(
            200,
            {
                "commit": {"message": "dota2_news | 1 file", "committer": {"date": ""}},
                "files": [{"filename": "dota2_news/_HISTORY_by_date.txt", "status": "modified"}],
            },
        )

    session.get.side_effect = fake_get_multipage
    assert await monitor._poll_repo(session, repo) == []
    assert monitor._etags[repo] == '"etag-page1"'


def test_extract_steam_news_image_and_channel_photo_url() -> None:
    from bot.monitors.dota_monitor import extract_steam_news_image
    from bot.monitors.telegram_channel_monitor import parse_telegram_channel_html

    bb = "[img]{STEAM_CLAN_IMAGE}/3703047/banner_act2.png[/img] Welcome to Act II!"
    assert extract_steam_news_image(bb) == "https://clan.fastly.steamstatic.com/images/3703047/banner_act2.png"
    assert extract_steam_news_image('<img src="https://cdn.dota2.com/event.jpg">') == "https://cdn.dota2.com/event.jpg"
    assert extract_steam_news_image("No images here") == ""

    html_photo = """
    <div class="tgme_widget_message js-widget_message" data-post="DataVPK/301">
      <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn4.cdn-telegram.org/file/hero_bex.jpg')"></a>
      <div class="tgme_widget_message_text js-message_text">Новый герой Bex найден в файлах клиента!</div>
      <time datetime="2026-12-12T10:00:00+00:00"></time>
    </div>
    """
    posts, max_id = parse_telegram_channel_html(html_photo, "DataVPK")
    assert max_id == 301
    assert len(posts) == 1
    assert posts[0].image_url == "https://cdn4.cdn-telegram.org/file/hero_bex.jpg"
    assert posts[0].to_event_dict()["image_url"] == "https://cdn4.cdn-telegram.org/file/hero_bex.jpg"
