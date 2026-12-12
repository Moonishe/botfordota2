from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import Settings
from bot.monitors.github_monitor import RepoChange
from bot.monitors.telegram_channel_monitor import ChannelPost
from bot.services.llm_translator import EditorialDecision
from bot.state import StateStore
from bot.telegram_bot import DotaBotApp, format_editorial_post_html


def _make_settings(tmp_path, **overrides) -> Settings:
    params = dict(
        _env_file=None,  # type: ignore[call-arg]
        telegram_bot_token="123456:ABCdefGHIjklMNOpqrsTUVwxyz",
        telegram_chat_id="-1001",
        state_file=tmp_path / "state.json",
        output_dir=tmp_path / "output",
        event_coalesce_quiet_seconds=180,
        event_coalesce_max_wait_seconds=600,
        minor_digest_interval_seconds=7200,
        minor_digest_max_commits=20,
        major_merge_window_seconds=1800,
    )
    params.update(overrides)
    return Settings(**params)


def _make_app(tmp_path, **overrides) -> DotaBotApp:
    app = DotaBotApp(_make_settings(tmp_path, **overrides))
    msg_seq = iter(range(700, 900))
    app.bot.send_message = AsyncMock(side_effect=lambda **_: SimpleNamespace(message_id=next(msg_seq)))  # type: ignore[method-assign]
    app.bot.edit_message_text = AsyncMock()  # type: ignore[method-assign]
    app.bot.pin_chat_message = AsyncMock()  # type: ignore[method-assign]
    app.dota_monitor.poll_patches = AsyncMock(return_value=[])  # type: ignore[method-assign]
    app.dota_monitor.poll_news = AsyncMock(return_value=[])  # type: ignore[method-assign]
    return app


def _make_change(
    sha: str,
    repo: str = "muk-as/DOTA2_WEB",
    message: str = "dota2_heroes | 1 file",
    is_major: bool = False,
    major_reason: str = "",
    file_names: list[str] | None = None,
) -> RepoChange:
    return RepoChange(
        repo=repo,
        sha=sha,
        short_sha=sha[:7],
        message=message,
        html_url=f"https://github.com/{repo}/commit/{sha}",
        committed_at="2026-12-12T10:00:00Z",
        files_changed=len(file_names) if file_names else 1,
        file_names=file_names or ["dota2_heroes/global/bex.json"],
        is_major=is_major,
        major_reason=major_reason,
        category_tag="#dota2_web",
    )


def _make_channel_post(
    post_id: int,
    channel: str = "DataVPK",
    text: str = "В файлах игры найден новый герой Bex и способность Engorge.",
    is_major_hint: bool = True,
) -> ChannelPost:
    return ChannelPost(
        channel=channel,
        post_id=post_id,
        url=f"https://t.me/{channel}/{post_id}",
        text=text,
        published_at="2026-12-12T10:01:00+00:00",
        is_major_hint=is_major_hint,
        hint_reason=f"Крупный пост @{channel}" if is_major_hint else "",
    )


def test_config_anti_spam_defaults_and_channels(tmp_path) -> None:
    s = Settings(
        _env_file=None,  # type: ignore[call-arg]
        telegram_bot_token="123456:ABCdefGHIjklMNOpqrsTUVwxyz",
        telegram_chat_id="-1001",
        state_file=tmp_path / "state.json",
        output_dir=tmp_path / "output",
    )
    assert s.channel_list == ["DataVPK", "DataVPKchanges"]
    assert s.major_change_files_threshold == 50
    assert s.event_coalesce_quiet_seconds == 180
    assert s.event_coalesce_max_wait_seconds == 600
    assert s.minor_digest_interval_seconds == 7200
    assert s.minor_digest_max_commits == 20
    assert s.major_merge_window_seconds == 1800

    custom = Settings(
        _env_file=None,  # type: ignore[call-arg]
        telegram_bot_token="123456:ABCdefGHIjklMNOpqrsTUVwxyz",
        telegram_chat_id="-1001",
        telegram_channels="@DataVPK, datavpk, https://t.me/s/DataVPKchanges/, DATAVPKCHANGES, DataVPK",
    )
    assert custom.channel_list == ["DataVPK", "DataVPKchanges"]


def test_state_store_persistence_and_dedup(tmp_path) -> None:
    path = tmp_path / "state.json"
    st = StateStore(path)

    # Monotonic channel cursors
    st.set_last_channel_post("DataVPK", 120)
    st.set_last_channel_post("DataVPK", 115)  # ignored rewind
    assert st.get_last_channel_post("DataVPK") == 120

    # Pending events deduped by (source, id)
    e1 = {"source": "github:muk-as/DOTA2_WEB", "id": "aaa111", "title": "t1", "ts": 100.0}
    e2 = {"source": "telegram:DataVPK", "id": "121", "title": "t2", "ts": 105.0}
    assert st.add_pending_events([e1, e1, e2]) == 2
    st.clear_pending_events([e1])
    assert [e["id"] for e in st.get_pending_events()] == ["121"]

    # Minor queue + recent editorial posts cap at 10
    st.add_pending_minor_events([e1], now=500.0)
    for i in range(12):
        st.add_recent_editorial_post(f"topic_{i}", f"HEAD {i}", f"sum {i}", ts=1000.0 + i)

    reloaded = StateStore(path)
    assert reloaded.get_last_channel_post("DataVPK") == 120
    assert len(reloaded.get_pending_minor_events()) == 1
    assert reloaded.get_pending_minor_since() == 500.0
    recent = reloaded.get_recent_editorial_posts()
    assert len(recent) == 10
    assert recent[0]["topic_key"] == "topic_2"
    assert recent[-1]["topic_key"] == "topic_11"


@pytest.mark.asyncio
async def test_ignore_decision_sends_zero_messages(tmp_path, monkeypatch) -> None:
    clock = [10_000.0]
    monkeypatch.setattr("bot.telegram_bot.time.time", lambda: clock[0])

    app = _make_app(tmp_path)
    app.github_monitor.poll = AsyncMock(  # type: ignore[method-assign]
        return_value=[_make_change("noise111", message="570 - Dota 2 | ClientVersion bump", file_names=["steam.inf"])]
    )
    app.channel_monitor.poll = AsyncMock(return_value=[])  # type: ignore[method-assign]
    app.translator.evaluate_and_compose_updates_ru = AsyncMock(  # type: ignore[method-assign]
        return_value=EditorialDecision(
            action="ignore",
            should_pin=False,
            headline="",
            bullets=[],
            topic_key="version_bump",
            reason="Рутинный bump версии без игровых изменений",
        )
    )

    # First poll queues event & advances cursor, does NOT call brain yet (quiet window not elapsed)
    await app.run_poll_cycle(None)  # type: ignore[arg-type]
    assert app.state.get_last_commit("muk-as/DOTA2_WEB") == "noise111"
    assert len(app.state.get_pending_events()) == 1
    assert app.translator.evaluate_and_compose_updates_ru.await_count == 0
    assert app.bot.send_message.await_count == 0

    # Advance past quiet window -> brain decides ignore -> 0 sends, 0 pins, queues empty
    app.github_monitor.poll = AsyncMock(return_value=[])  # type: ignore[method-assign]
    clock[0] += 181.0
    await app.run_poll_cycle(None)  # type: ignore[arg-type]

    assert app.translator.evaluate_and_compose_updates_ru.await_count == 1
    assert app.bot.send_message.await_count == 0
    assert app.bot.pin_chat_message.await_count == 0
    assert app.state.get_pending_events() == []
    assert app.state.get_pending_minor_events() == []


@pytest.mark.asyncio
async def test_minor_digest_buffers_without_spam_and_flushes_on_interval(tmp_path, monkeypatch) -> None:
    clock = [20_000.0]
    monkeypatch.setattr("bot.telegram_bot.time.time", lambda: clock[0])

    app = _make_app(tmp_path, minor_digest_interval_seconds=7200, minor_digest_max_commits=20)
    app.github_monitor.poll = AsyncMock(  # type: ignore[method-assign]
        return_value=[_make_change("min0001", message="Minor tooltip fix", file_names=["resource/dota_english.txt"])]
    )
    app.channel_monitor.poll = AsyncMock(return_value=[])  # type: ignore[method-assign]
    app.translator.evaluate_and_compose_updates_ru = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            EditorialDecision(
                action="minor_digest",
                should_pin=False,
                headline="МЕЛКИЕ ПРАВКИ",
                bullets=["Исправлены мелкие описания способностей"],
                topic_key="minor_fixes_dec12",
                reason="Мелкая правка для дайджеста",
            ),
            EditorialDecision(
                action="minor_digest",
                should_pin=False,
                headline="ДАЙДЖЕСТ МЕЛКИХ ОБНОВЛЕНИЙ DOTA 2",
                bullets=["Обновлены тексты и тултипы нескольких способностей"],
                topic_key="minor_fixes_dec12",
                reason="Спокойный дайджест за 2 часа",
            ),
        ]
    )

    # T=0: ingest
    await app.run_poll_cycle(None)  # type: ignore[arg-type]
    app.github_monitor.poll = AsyncMock(return_value=[])  # type: ignore[method-assign]

    # T=+200s: quiet window passes -> classified as minor_digest -> moved to persistent minor buffer, NO send!
    clock[0] += 200.0
    await app.run_poll_cycle(None)  # type: ignore[arg-type]
    assert app.bot.send_message.await_count == 0
    assert app.state.get_pending_events() == []
    assert len(app.state.get_pending_minor_events()) == 1

    # T=+1 hour: still < 2h -> still NO send!
    clock[0] += 3600.0
    await app.run_poll_cycle(None)  # type: ignore[arg-type]
    assert app.bot.send_message.await_count == 0

    # T=+2 hours after buffering: flushes ONE calm, UNPINNED digest
    clock[0] += 3700.0
    await app.run_poll_cycle(None)  # type: ignore[arg-type]
    assert app.bot.send_message.await_count == 1
    assert app.bot.pin_chat_message.await_count == 0
    assert app.bot.send_message.await_args.kwargs["disable_notification"] is True
    assert app.state.get_pending_minor_events() == []
    sent_text = app.bot.send_message.await_args.kwargs["text"]
    assert "ДАЙДЖЕСТ МЕЛКИХ ОБНОВЛЕНИЙ DOTA 2" in sent_text
    assert "<blockquote expandable>" in sent_text


@pytest.mark.asyncio
async def test_minor_digest_dropped_quietly_if_brain_ignores_on_flush(tmp_path, monkeypatch) -> None:
    clock = [25_000.0]
    monkeypatch.setattr("bot.telegram_bot.time.time", lambda: clock[0])

    app = _make_app(tmp_path, minor_digest_interval_seconds=7200)
    app.state.add_pending_minor_events(
        [{"source": "github:muk-as/DOTA2_CLIENT", "id": "x1", "title": "tiny tweak", "text": "tweak", "url": "https://github.com/a/b/commit/x1", "ts": 25_000.0}],
        now=25_000.0,
    )
    app.github_monitor.poll = AsyncMock(return_value=[])  # type: ignore[method-assign]
    app.channel_monitor.poll = AsyncMock(return_value=[])  # type: ignore[method-assign]
    app.translator.evaluate_and_compose_updates_ru = AsyncMock(  # type: ignore[method-assign]
        return_value=EditorialDecision(action="ignore", should_pin=False, headline="", bullets=[], reason="Несущественно")
    )

    clock[0] += 7300.0
    await app.run_poll_cycle(None)  # type: ignore[arg-type]
    assert app.bot.send_message.await_count == 0
    assert app.state.get_pending_minor_events() == []


@pytest.mark.asyncio
async def test_major_update_merges_github_and_datavpk_pins_only_when_should_pin_and_live_edits(
    tmp_path, monkeypatch
) -> None:
    clock = [30_000.0]
    monkeypatch.setattr("bot.telegram_bot.time.time", lambda: clock[0])

    app = _make_app(tmp_path, event_coalesce_quiet_seconds=180, major_merge_window_seconds=1800)

    # Burst 1: GitHub commit arrives at T=0, DataVPK arrives 60s later -> coalesced into ONE brain call
    gh1 = _make_change("aaa1111", is_major=True, major_reason="Новый герой: bex", file_names=["dota2_heroes/global/bex.json"])
    vpk1 = _make_channel_post(501, channel="DataVPK", text="В клиенте появился новый герой Bex и иконки способностей!")

    app.github_monitor.poll = AsyncMock(return_value=[gh1])  # type: ignore[method-assign]
    app.channel_monitor.poll = AsyncMock(return_value=[])  # type: ignore[method-assign]
    app.translator.evaluate_and_compose_updates_ru = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            # First major decision: should_pin=False -> must NOT pin!
            EditorialDecision(
                action="major_update",
                should_pin=False,
                headline="НОВЫЙ ГЕРОЙ BEX В ФАЙЛАХ DOTA 2",
                bullets=[
                    "В файлах игры обнаружен новый герой Bex и заготовка способности Engorge",
                    "DataVPK подтвердил появление иконок способностей в клиенте",
                ],
                topic_key="hero_bex",
                reason="Совместная утечка GitHub + DataVPK",
            ),
            # Second burst within 30-min window: brain classifies new event as major_update (should_pin=True)
            EditorialDecision(
                action="major_update",
                should_pin=True,
                headline="НОВЫЙ ГЕРОЙ BEX: ПОЛНЫЙ НАБОР СПОСОБНОСТЕЙ",
                bullets=["Добавлена полная механика способности bex_engorge"],
                topic_key="hero_bex",
                reason="Подтверждены способности нового героя",
            ),
            # Re-synthesis for live-edit combining old + new events
            EditorialDecision(
                action="major_update",
                should_pin=True,
                headline="НОВЫЙ ГЕРОЙ BEX: ИКОНКИ И СПОСОБНОСТИ В КЛИЕНТЕ",
                bullets=[
                    "В файлах игры появился новый герой Bex",
                    "DataVPK подтвердил иконки и данные способности bex_engorge",
                ],
                topic_key="hero_bex",
                reason="Объединённый крупный пост",
            ),
        ]
    )

    await app.run_poll_cycle(None)  # type: ignore[arg-type]
    assert app.bot.send_message.await_count == 0

    # T=+60s: DataVPK post arrives, resetting the 180s quiet timer
    clock[0] += 60.0
    app.github_monitor.poll = AsyncMock(return_value=[])  # type: ignore[method-assign]
    app.channel_monitor.poll = AsyncMock(return_value=[vpk1])  # type: ignore[method-assign]
    await app.run_poll_cycle(None)  # type: ignore[arg-type]
    assert app.state.get_last_channel_post("DataVPK") == 501
    assert len(app.state.get_pending_events()) == 2
    assert app.bot.send_message.await_count == 0

    # T=+150s from DataVPK (<180s): still waiting in quiet window
    clock[0] += 150.0
    app.channel_monitor.poll = AsyncMock(return_value=[])  # type: ignore[method-assign]
    await app.run_poll_cycle(None)  # type: ignore[arg-type]
    assert app.bot.send_message.await_count == 0

    # T=+200s from DataVPK (>180s): brain called ONCE with BOTH GitHub + DataVPK!
    clock[0] += 50.0
    await app.run_poll_cycle(None)  # type: ignore[arg-type]
    assert app.translator.evaluate_and_compose_updates_ru.await_count == 1
    passed_events = app.translator.evaluate_and_compose_updates_ru.await_args.args[1]
    assert {e["source"] for e in passed_events} == {"github:muk-as/DOTA2_WEB", "telegram:datavpk"}
    assert app.bot.send_message.await_count == 1
    assert app.bot.send_message.await_args.kwargs["disable_notification"] is False
    assert app.bot.pin_chat_message.await_count == 0  # should_pin was False!
    sent_text = app.bot.send_message.await_args.kwargs["text"]
    assert "https://github.com/muk-as/DOTA2_WEB/commit/aaa1111" in sent_text
    assert "https://t.me/DataVPK/501" in sent_text
    assert app.state.get_recent_editorial_posts()[-1]["topic_key"] == "hero_bex"

    # Second wave within 30-min major window: live-edits the SAME message AND pins because should_pin=True!
    clock[0] += 300.0
    gh2 = _make_change(
        "bbb2222",
        is_major=True,
        major_reason="Новая способность: bex_engorge",
        file_names=["dota2_abilities/global/bex_engorge.json"],
    )
    app.github_monitor.poll = AsyncMock(return_value=[gh2])  # type: ignore[method-assign]
    await app.run_poll_cycle(None)  # type: ignore[arg-type]

    clock[0] += 200.0
    app.github_monitor.poll = AsyncMock(return_value=[])  # type: ignore[method-assign]
    await app.run_poll_cycle(None)  # type: ignore[arg-type]

    assert app.bot.send_message.await_count == 1  # NO second message sent!
    assert app.bot.edit_message_text.await_count == 1  # Live-edited in place!
    assert app.bot.pin_chat_message.await_count == 1  # Now pinned because should_pin=True!
    edited_text = app.bot.edit_message_text.await_args.kwargs["text"]
    assert "https://github.com/muk-as/DOTA2_WEB/commit/bbb2222" in edited_text
    assert "https://t.me/DataVPK/501" in edited_text


@pytest.mark.asyncio
async def test_coalesce_max_wait_forces_evaluation_during_continuous_burst(tmp_path, monkeypatch) -> None:
    clock = [40_000.0]
    monkeypatch.setattr("bot.telegram_bot.time.time", lambda: clock[0])

    app = _make_app(tmp_path, event_coalesce_quiet_seconds=180, event_coalesce_max_wait_seconds=600)
    app.channel_monitor.poll = AsyncMock(return_value=[])  # type: ignore[method-assign]
    app.translator.evaluate_and_compose_updates_ru = AsyncMock(  # type: ignore[method-assign]
        return_value=EditorialDecision(
            action="major_update",
            should_pin=True,
            headline="КРУПНЫЙ ПАТЧ DOTA 2",
            bullets=["Вышла серия связанных обновлений клиента"],
            topic_key="big_wave",
            reason="Большая волна обновлений",
        )
    )

    # Event arrives every 120s (<180s quiet), so quiet timer keeps resetting until max_wait (600s) triggers!
    for i in range(6):
        app.github_monitor.poll = AsyncMock(return_value=[_make_change(f"sha000{i}")])  # type: ignore[method-assign]
        await app.run_poll_cycle(None)  # type: ignore[arg-type]
        if i < 5:
            assert app.bot.send_message.await_count == 0
            clock[0] += 120.0

    assert app.bot.send_message.await_count == 1
    assert app.bot.pin_chat_message.await_count == 1
    assert app.state.get_pending_events() == []


def test_format_editorial_post_html_enforces_4096_limit_and_escapes() -> None:
    events = [
        {
            "source": "telegram:DataVPK",
            "id": str(i),
            "url": f"https://t.me/DataVPK/{i}",
            "label": f"DataVPK <script> #{i}",
        }
        for i in range(20)
    ]
    bullets = [f"Hero<{i}> & Item: " + ("Очень длинное описание изменения " * 20) for i in range(30)]
    rendered = format_editorial_post_html("ЗАГОЛОВОК <script>&", bullets, events, kind="major")
    assert len(rendered) <= 4096
    assert "<script>" not in rendered
    assert "&lt;script&gt;" in rendered


@pytest.mark.asyncio
async def test_admin_brain_flush_and_status_command(tmp_path, monkeypatch) -> None:
    clock = [50_000.0]
    monkeypatch.setattr("bot.telegram_bot.time.time", lambda: clock[0])

    app = _make_app(tmp_path, admin_user_ids="42")
    app._http_session = SimpleNamespace()  # type: ignore[assignment]
    app.state.set_last_channel_post("DataVPK", 888)
    app.state.set_last_channel_post("DataVPKchanges", 999)
    app.state.add_pending_events(
        [
            {
                "source": "telegram:DataVPK",
                "id": "889",
                "title": "Новый Акт",
                "text": "В клиенте обнаружен новый Акт ивента",
                "url": "https://t.me/DataVPK/889",
                "files_changed": 0,
                "is_major_hint": True,
                "hint_reason": "Крупный пост @DataVPK",
                "ts": clock[0],
            }
        ]
    )
    app.translator.evaluate_and_compose_updates_ru = AsyncMock(  # type: ignore[method-assign]
        return_value=EditorialDecision(
            action="major_update",
            should_pin=True,
            headline="НОВЫЙ АКТ В DOTA 2",
            bullets=["В файлах клиента обнаружен новый Акт ивента"],
            topic_key="new_act",
            reason="Крупный ивент",
        )
    )

    # Non-admin blocked from /brain_flush
    non_admin_msg = SimpleNamespace(from_user=SimpleNamespace(id=99), chat=SimpleNamespace(id=-1001), answer=AsyncMock())
    await app.cmd_brain_flush(non_admin_msg)  # type: ignore[arg-type]
    assert app.bot.send_message.await_count == 0
    assert "администраторам" in non_admin_msg.answer.await_args.args[0].lower()

    # /status shows DataVPK, DataVPKchanges cursors and queue counts
    admin_msg = SimpleNamespace(from_user=SimpleNamespace(id=42), chat=SimpleNamespace(id=-1001), answer=AsyncMock())
    await app.cmd_status(admin_msg)  # type: ignore[arg-type]
    status_text = admin_msg.answer.await_args.args[0]
    assert "DataVPK" in status_text and "#888" in status_text
    assert "DataVPKchanges" in status_text and "#999" in status_text
    assert "Очередь LLM-редактора: <b>1</b>" in status_text

    # Admin runs /brain_flush -> bypasses 180s quiet window and publishes immediately!
    await app.cmd_brain_flush(admin_msg)  # type: ignore[arg-type]
    assert app.bot.send_message.await_count == 1
    assert app.bot.pin_chat_message.await_count == 1
    assert app.state.get_pending_events() == []


@pytest.mark.asyncio
async def test_publish_major_sends_separate_post_for_different_topic_within_window(tmp_path, monkeypatch) -> None:
    clock = [60_000.0]
    monkeypatch.setattr("bot.telegram_bot.time.time", lambda: clock[0])

    app = _make_app(tmp_path, major_merge_window_seconds=1800)
    ev1 = {
        "source": "github:muk-as/DOTA2_WEB",
        "id": "sha1",
        "title": "New hero Bex",
        "text": "bex.json added",
        "url": "https://github.com/muk-as/DOTA2_WEB/commit/sha1",
        "ts": clock[0],
    }
    d1 = EditorialDecision(
        action="major_update",
        should_pin=True,
        headline="НОВЫЙ ГЕРОЙ BEX",
        bullets=["В файлах найден новый герой Bex"],
        topic_key="hero_bex",
    )
    await app._publish_major(None, d1, [ev1])  # type: ignore[arg-type]
    assert app.bot.send_message.await_count == 1
    assert app.bot.edit_message_text.await_count == 0

    # 5 minutes later (< 30m), a genuinely DIFFERENT major topic arrives -> separate post!
    clock[0] += 300.0
    ev2 = {
        "source": "telegram:datavpk",
        "id": "901",
        "title": "New Act 2 Cosmic Chaos",
        "text": "Act 2 files found",
        "url": "https://t.me/DataVPK/901",
        "ts": clock[0],
    }
    d2 = EditorialDecision(
        action="major_update",
        should_pin=True,
        headline="НОВЫЙ АКТ 2: COSMIC CHAOS",
        bullets=["В клиенте обнаружены файлы второго акта"],
        topic_key="act_2_cosmic_chaos",
    )
    await app._publish_major(None, d2, [ev2])  # type: ignore[arg-type]
    assert app.bot.send_message.await_count == 2
    assert app.bot.edit_message_text.await_count == 0
    assert app.state.get_active_post("major")["topic_key"] == "act_2_cosmic_chaos"

    # 2 minutes later, generic topic_key ("major_update") DOES live-edit the active post
    clock[0] += 120.0
    ev3 = {
        "source": "telegram:datavpk",
        "id": "902",
        "title": "More Act 2 details",
        "text": "Extra details",
        "url": "https://t.me/DataVPK/902",
        "ts": clock[0],
    }
    app.translator.evaluate_and_compose_updates_ru = AsyncMock(  # type: ignore[method-assign]
        return_value=EditorialDecision(
            action="major_update",
            should_pin=False,
            headline="НОВЫЙ АКТ 2: ПОДРОБНОСТИ",
            bullets=["Обнаружены файлы второго акта и дополнительные награды"],
            topic_key="act_2_cosmic_chaos",
        )
    )
    d3 = EditorialDecision(
        action="major_update",
        should_pin=False,
        headline="ДОПОЛНЕНИЕ К ОБНОВЛЕНИЮ",
        bullets=["Дополнительные детали"],
        topic_key="major_update",
    )
    await app._publish_major(None, d3, [ev3])  # type: ignore[arg-type]
    assert app.bot.send_message.await_count == 2
    assert app.bot.edit_message_text.await_count == 1


@pytest.mark.asyncio
async def test_process_and_send_patch_pins_only_once_and_records_editorial_post(tmp_path) -> None:
    from bot.monitors.dota_monitor import DotaPatch

    app = _make_app(tmp_path)
    app.bot.send_document = AsyncMock(return_value=SimpleNamespace(message_id=999))  # type: ignore[method-assign]
    app.assets.ensure_loaded = AsyncMock()  # type: ignore[method-assign]
    app.translator.generate_patch_article_ru = AsyncMock(  # type: ignore[method-assign]
        return_value={
            "headline": "ПАТЧ 7.42A — БАЛАНС",
            "tldr": "Крупные правки героев и предметов",
            "sections": [{"title": "📌 ОБЩЕЕ", "items": ["Золото изменено"]}],
        }
    )
    patch_raw = {
        "patch_number": "7.42a",
        "patch_name": "7.42a",
        "patch_timestamp": 1795507200,
        "general_notes": [],
        "items": [],
        "neutral_items": [],
        "heroes": [],
    }
    app.translator.translate_patch_data = AsyncMock(return_value=patch_raw)  # type: ignore[method-assign]
    app.telegraph.publish_patch = AsyncMock(return_value=([], 0))  # type: ignore[method-assign]

    patch = DotaPatch(
        patch_number="7.42a",
        patch_name="7.42a",
        patch_timestamp=1795507200,
        raw_data=patch_raw,
    )
    await app.process_and_send_patch(None, patch, target_chat_id="-1001", pin=True)  # type: ignore[arg-type]

    # Pinned ONLY once — the final HTML document (id=999), NOT both article and document!
    assert app.bot.pin_chat_message.await_count == 1
    assert app.bot.pin_chat_message.await_args.kwargs["message_id"] == 999

    recent = app.state.get_recent_editorial_posts()
    assert len(recent) == 1
    assert recent[0]["topic_key"] == "patch_7_42a"
    assert "7.42A" in recent[0]["headline"]


@pytest.mark.asyncio
async def test_process_and_send_news_batch_records_editorial_post(tmp_path) -> None:
    from bot.monitors.dota_monitor import DotaNewsItem

    app = _make_app(tmp_path)
    app.bot.send_document = AsyncMock(return_value=SimpleNamespace(message_id=888))  # type: ignore[method-assign]
    app.translator.translate_news_event = AsyncMock(  # type: ignore[method-assign]
        return_value={
            "title_ru": "Тёмный карнавал",
            "subtitle_ru": "Новый ивент Dota 2",
            "summary_ru": "Вышел новый кооперативный режим для четырёх игроков.",
            "body_html_ru": "<p>Описание ивента</p>",
        }
    )
    app.telegraph.publish_news = AsyncMock(return_value="")  # type: ignore[method-assign]

    item = DotaNewsItem(
        gid="689775303935921243",
        title="Dark Carnival",
        url="https://www.dota2.com/newsentry/689775303935921243",
        author="Valve",
        contents="Event details",
        date=1795507200,
        feedname="steam_community_announcements",
    )
    await app.process_and_send_news_batch(None, [item], target_chat_id="-1001", pin=True)  # type: ignore[arg-type]

    recent = app.state.get_recent_editorial_posts()
    assert len(recent) == 1
    assert recent[0]["topic_key"] == "news_689775303935921243"
    assert recent[0]["headline"] == "ТЁМНЫЙ КАРНАВАЛ"
    assert "Dark Carnival" in recent[0]["summary"]

    item2 = DotaNewsItem(
        gid="689775303935921244",
        title="Act 2",
        url="https://www.dota2.com/newsentry/689775303935921244",
        author="Valve",
        contents="Act 2 details",
        date=1795507300,
        feedname="steam_community_announcements",
    )
    await app.process_and_send_news_batch(None, [item, item2], target_chat_id="-1001", pin=True)  # type: ignore[arg-type]
    recent2 = app.state.get_recent_editorial_posts()
    assert len(recent2) == 2
    assert recent2[-1]["topic_key"].startswith("news_digest_")


@pytest.mark.asyncio
async def test_patch_library_and_cmd_patches_and_cached_cmd_patch(tmp_path) -> None:
    app = _make_app(tmp_path)
    app._http_session = SimpleNamespace()  # type: ignore[assignment]
    app.state.save_patch_library_entry(
        patch_number="7.42a",
        patch_name="7.42a",
        badge="MINOR CHANGE",
        heroes_count=40,
        items_count=3,
        telegraph_pages=[
            ("Dota 2 — Патч 7.42a (RU) (Часть 1/2)", "https://telegra.ph/patch-742a-1"),
            ("Dota 2 — Патч 7.42a (RU) (Часть 2/2)", "https://telegra.ph/patch-742a-2"),
        ],
        updated_at=1795507200.0,
    )

    msg = SimpleNamespace(
        chat=SimpleNamespace(id="-1001"),
        from_user=SimpleNamespace(id=555),
        answer=AsyncMock(),
    )
    await app.cmd_patches(msg)  # type: ignore[arg-type]
    assert msg.answer.await_count == 1
    text = msg.answer.await_args.args[0]
    assert "7.42A" in text
    assert "ч.1" in text and "ч.2" in text
    kb = msg.answer.await_args.kwargs["reply_markup"]
    assert kb.inline_keyboard[0][0].url == "https://telegra.ph/patch-742a-1"

    # /patch 7.42a serves directly from library without calling LLM or dota_monitor.fetch_patch_details
    app.dota_monitor.fetch_patch_details = AsyncMock()  # type: ignore[method-assign]
    msg2 = SimpleNamespace(
        chat=SimpleNamespace(id="-1001"),
        from_user=SimpleNamespace(id=555),
        answer=AsyncMock(),
    )
    await app.cmd_patch(msg2, SimpleNamespace(args="7.42a"))  # type: ignore[arg-type]
    assert app.dota_monitor.fetch_patch_details.await_count == 0
    assert msg2.answer.await_count == 1
    assert "ИЗ БИБЛИОТЕКИ" in msg2.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_news_banner_photo_card_and_major_hero_photo_card(tmp_path) -> None:
    from bot.monitors.dota_monitor import DotaNewsItem

    app = _make_app(tmp_path)
    app.bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=701))  # type: ignore[method-assign]
    app.bot.send_document = AsyncMock(return_value=SimpleNamespace(message_id=702))  # type: ignore[method-assign]
    app.translator.translate_news_event = AsyncMock(  # type: ignore[method-assign]
        return_value={
            "title_ru": "Космический хаос",
            "subtitle_ru": "Акт II",
            "summary_ru": "Новый кооперативный ивент уже в игре.",
            "body_html_ru": "<p>Подробности</p>",
        }
    )
    app.telegraph.publish_news = AsyncMock(return_value="https://telegra.ph/cosmic-chaos")  # type: ignore[method-assign]

    item = DotaNewsItem(
        gid="689775303935921243",
        title="Cosmic Chaos",
        url="https://www.dota2.com/newsentry/689775303935921243",
        author="Valve",
        contents="[img]{STEAM_CLAN_IMAGE}/3703047/cosmic.png[/img]",
        date=1795507200,
        feedname="steam_community_announcements",
        image_url="https://clan.fastly.steamstatic.com/images/3703047/cosmic.png",
    )
    await app.process_and_send_news_batch(None, [item], target_chat_id="-1001", pin=True)  # type: ignore[arg-type]

    assert app.bot.send_photo.await_count == 1
    assert app.bot.send_photo.await_args.kwargs["photo"] == "https://clan.fastly.steamstatic.com/images/3703047/cosmic.png"
    assert app.bot.send_document.await_count == 1
    assert app.bot.send_document.await_args.kwargs["disable_notification"] is True
    # Pinned the photo banner card (701), not the quiet HTML doc
    assert app.bot.pin_chat_message.await_args.kwargs["message_id"] == 701

    # Major hero card uses verified portrait
    app._verify_image_url = AsyncMock(return_value=True)  # type: ignore[method-assign]
    decision = EditorialDecision(
        action="major_update",
        should_pin=True,
        headline="НОВЫЙ ГЕРОЙ AXE",
        bullets=["Вышел новый герой Axe с обновлёнными способностями."],
        topic_key="hero_axe",
        reason="Новый герой",
    )
    ev = {
        "source": "github:muk-as/DOTA2_WEB",
        "id": "h1",
        "title": "axe.json",
        "text": "Added axe.json",
        "url": "https://github.com/muk-as/DOTA2_WEB/commit/h1",
        "files_changed": 1,
        "is_major_hint": True,
        "hint_reason": "Новый герой: axe",
    }
    await app._publish_major(None, decision, [ev])  # type: ignore[arg-type]
    assert app.bot.send_photo.await_count == 2
    assert app.bot.send_photo.await_args.kwargs["photo"].endswith("/heroes/axe.png")
