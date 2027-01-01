"""Calendar, policy, OneBot scheduling, and Dashboard regression coverage."""

import asyncio
import re
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_onebot import ActionSocket, message

from xclaw.channels import onebot
from xclaw.channels import onebot_holidays as holidays
from xclaw.channels.onebot_holidays import (
    BUILT_IN_HOLIDAYS,
    HOLIDAY_POLICY_KEY,
    CustomHoliday,
    HolidayTarget,
    OneBotHolidayPolicy,
    OneBotHolidayScheduler,
    generate_holiday_greeting,
    holiday_date,
    holidays_between,
    load_holiday_policy,
    lunar_to_solar,
    save_holiday_policy,
    update_holiday_policy,
)
from xclaw.channels.onebot_transport import OneBotActionError
from xclaw.config import Settings
from xclaw.observability import app as dashboard
from xclaw.observability.actions import ActionAuditLog
from xclaw.observability.controls import BotControlsPolicy, save_bot_controls
from xclaw.storage.db import Database

GROUP = "23456"
USER = "34567"
ADMIN = 45678
LOCAL_NEW_YEAR_MORNING = datetime(2027, 1, 1, 1, tzinfo=UTC)
NEW_YEAR_DATE = "2027-01-01"
HOLIDAY_URL = "/api/napcat/holidays"
HEADERS = {"Authorization": "Bearer dashboard-test-token"}


@pytest.fixture
def workspace(tmp_path):
    settings = Settings(
        _env_file=None, data_dir=tmp_path / "data", vault_dir=tmp_path / "vault",
        onebot_mode="casual", onebot_ws_url="ws://127.0.0.1:3001", onebot_admin_user_ids=str(ADMIN),
        onebot_allowed_groups="", onebot_allowed_users="", onebot_emoji_ack_enabled=False,
        l1_api_key="", embed_api_key="", dashboard_enable_actions=True,
        dashboard_token="dashboard-test-token",
    )
    db = Database(settings.db_path)
    db.init_schema()
    return db, settings


@pytest.mark.parametrize(("year", "expected"), [
    (2025, ("01-28", "01-29", "02-12", "05-31", "08-29", "10-06", "10-29", "12-21")),
    (2026, ("02-16", "02-17", "03-03", "06-19", "08-19", "09-25", "10-18", "12-22")),
    (2027, ("02-05", "02-06", "02-20", "06-09", "08-08", "09-15", "10-08", "12-22")),
    (2028, ("01-25", "01-26", "02-09", "05-28", "08-26", "10-03", "10-26", "12-21")),
])
def test_exact_lunar_holidays_and_winter_solstice(year, expected):
    keys = (
        "lunar_new_year_eve", "spring_festival", "lantern_festival", "dragon_boat",
        "qixi", "mid_autumn", "double_ninth", "winter_solstice",
    )
    assert [holiday_date(BUILT_IN_HOLIDAYS[key], year) for key in keys] == [
        date.fromisoformat(f"{year}-{month_day}") for month_day in expected
    ]
    assert holiday_date(BUILT_IN_HOLIDAYS["lunar_new_year_eve"], year) == (
        lunar_to_solar(year, 1, 1) - timedelta(days=1)
    )


@pytest.mark.parametrize(("year", "mothers", "fathers"), [
    (2025, "05-11", "06-15"), (2026, "05-10", "06-21"),
    (2027, "05-09", "06-20"), (2028, "05-14", "06-18"),
])
def test_solar_and_nth_weekday_holidays(year, mothers, fathers):
    expected = {
        "new_year": "01-01", "valentines_day": "02-14", "labor_day": "05-01",
        "mothers_day": mothers, "childrens_day": "06-01", "fathers_day": fathers,
        "national_day": "10-01", "christmas": "12-25",
    }
    for key, month_day in expected.items():
        assert holiday_date(BUILT_IN_HOLIDAYS[key], year) == date.fromisoformat(
            f"{year}-{month_day}",
        )


def test_catalog_and_leap_spans():
    assert len(BUILT_IN_HOLIDAYS) == 16
    assert all("清明" not in holiday.name for holiday in BUILT_IN_HOLIDAYS.values())
    assert all(3 <= len(holiday.fallback_messages) <= 4 for holiday in BUILT_IN_HOLIDAYS.values())
    assert lunar_to_solar(1900, 1, 1) == date(1900, 1, 31)
    assert lunar_to_solar(2100, 12, 1) == date(2100, 12, 31)
    assert lunar_to_solar(2024, 12, 29) == date(2025, 1, 28)
    assert lunar_to_solar(2025, 12, 29) == date(2026, 2, 16)
    assert lunar_to_solar(2026, 12, 29) == date(2027, 2, 5)
    assert lunar_to_solar(2023, 12, 30) == date(2024, 2, 9)
    assert holiday_date(BUILT_IN_HOLIDAYS["lunar_new_year_eve"], 2024) == date(2024, 2, 9)
    dragon_boat = BUILT_IN_HOLIDAYS["dragon_boat"]
    assert lunar_to_solar(2028, 5, 5, leap=True) == date(2028, 6, 27)
    assert holidays_between((dragon_boat,), date(2028, 1, 1), date(2028, 12, 31)) == [
        (date(2028, 5, 28), dragon_boat),
    ]


def test_custom_date_clamping_and_previous_lunar_year():
    leap_day = CustomHoliday(id="leap", name="  闰日  ", month=2, day=29)
    assert leap_day.name == "闰日"
    assert holiday_date(leap_day, 2025) == date(2025, 2, 28)
    assert holiday_date(leap_day, 2028) == date(2028, 2, 29)
    lunar_day = CustomHoliday(id="lunar_end", name="岁末", calendar="lunar", month=12, day=30)
    assert holiday_date(lunar_day, 2024) == date(2025, 1, 28)
    assert holiday_date(lunar_day, 2025) == date(2026, 2, 16)
    assert holiday_date(lunar_day, 2026) == date(2027, 2, 5)
    assert holiday_date(lunar_day, 2023) == date(2024, 2, 9)
    assert holidays_between((lunar_day,), date(2027, 2, 5), date(2027, 2, 5)) == [
        (date(2027, 2, 5), lunar_day),
    ]


@pytest.mark.parametrize("fields", [
    {"id": "spring_festival"}, {"id": "_invalid"}, {"id": "A1"}, {"id": "x"}, {"name": " "},
    {"name": "一" * 33}, {"month": 13}, {"month": 2, "day": 30}, {"month": 4, "day": 31},
    {"calendar": "lunar", "day": 31}, {"greeting_hint": "长" * 121}, {"unknown": True},
])
def test_invalid_custom_holidays(fields):
    with pytest.raises(ValidationError):
        CustomHoliday.model_validate({
            "id": "custom", "name": "纪念日", "month": 1, "day": 1, **fields,
        })


@pytest.mark.parametrize("fields", [
    {"timezone": "Mars/Olympus"}, {"default_send_time": "24:00"}, {"default_send_time": "9:00"},
    {"window_minutes": 14}, {"window_minutes": 721}, {"default_style": "excited"},
    {"enabled_holidays": ["unknown"]}, {"unrecognized": True},
    {"targets": [{"kind": "group", "target_id": GROUP, "holiday_keys": ["unknown"]}]},
    {"targets": [{"kind": "group", "target_id": GROUP}] * 2},
    {"targets": [{"kind": "group", "target_id": str(23000 + i)} for i in range(101)]},
    {"custom_holidays": [{"id": "custom", "name": "纪念日", "month": 1, "day": 1}] * 2},
    {"custom_holidays": [
        {"id": f"custom_{i}", "name": "纪念日", "month": 1, "day": 1} for i in range(51)
    ]},
])
def test_invalid_policies(fields):
    with pytest.raises(ValidationError):
        OneBotHolidayPolicy.model_validate(fields)


@pytest.mark.parametrize("fields", [
    {"target_id": "012345"}, {"target_id": "1234"}, {"target_id": "１" * 5},
    {"target_id": "1" * 21}, {"send_time": "12:60"}, {"style": "test"},
    {"kind": "channel"}, {"label": "群" * 41}, {"unknown": True},
])
def test_invalid_holiday_targets(fields):
    with pytest.raises(ValidationError):
        HolidayTarget.model_validate({"kind": "group", "target_id": GROUP, **fields})


def test_policy_validation_and_atomic_persistence(workspace, tmp_path):
    db, _ = workspace
    old_db = Database(tmp_path / "old.db")
    assert load_holiday_policy(old_db) == OneBotHolidayPolicy()
    assert not load_holiday_policy(db).enabled
    assert OneBotHolidayPolicy().enabled_holidays == [
        "new_year", "lunar_new_year_eve", "spring_festival", "lantern_festival",
        "labor_day", "dragon_boat", "mid_autumn", "national_day",
    ]
    policy = OneBotHolidayPolicy(
        enabled=True, enabled_holidays=["new_year", "new_year"],
        custom_holidays=[CustomHoliday(id="team_day", name="团队日", month=3, day=21)],
        targets=[
            HolidayTarget(
                kind="group", target_id=f"  onebot:group:{GROUP}  ", send_time="00:00",
                holiday_keys=["new_year", "team_day", "new_year"],
            ),
            HolidayTarget(kind="private", target_id=f"onebot:private:{USER}", send_time="23:59"),
        ],
    )
    assert policy.enabled_holidays == ["new_year"]
    assert policy.targets[0].chat_id == f"onebot:group:{GROUP}"
    assert policy.targets[0].holiday_keys == ["new_year", "team_day"]
    assert policy.targets[1].target_id == USER
    assert save_holiday_policy(old_db, policy) == policy
    assert save_holiday_policy(db, policy) == load_holiday_policy(Database(db.db_path))
    with pytest.raises(ValidationError):
        update_holiday_policy(db, lambda saved: saved.model_copy(update={"custom_holidays": []}))
    assert load_holiday_policy(db) == policy
    assert update_holiday_policy(db, lambda _: None) == OneBotHolidayPolicy()
    assert db.get_app_setting(HOLIDAY_POLICY_KEY) is None
    db.set_app_setting(HOLIDAY_POLICY_KEY, "bad JSON")
    assert load_holiday_policy(db) == OneBotHolidayPolicy()


def save_new_year_policy(db, *, targets=None, **fields):
    policy = OneBotHolidayPolicy(
        **{
            "enabled": True, "use_llm": False, "enabled_holidays": ["new_year"],
            "targets": targets if targets is not None else [HolidayTarget(
                kind="group", target_id=GROUP,
            )],
            **fields,
        },
    )
    return save_holiday_policy(db, policy)


async def test_scheduler_opt_in_window_and_persisted_idempotency(workspace):
    db, settings = workspace
    messenger = SimpleNamespace(send_plain_text=AsyncMock())
    scheduler = OneBotHolidayScheduler(db, settings, messenger)
    now = LOCAL_NEW_YEAR_MORNING
    assert await scheduler.tick(now) == 0
    save_new_year_policy(db)
    assert await scheduler.tick(now - timedelta(seconds=1)) == 0
    assert await scheduler.tick(now + timedelta(hours=2, microseconds=1)) == 0
    assert await scheduler.tick(now + timedelta(hours=2)) == 1
    assert await OneBotHolidayScheduler(Database(db.db_path), settings, messenger).tick(
        now + timedelta(hours=2),
    ) == 0
    chat_id, text = messenger.send_plain_text.await_args.args
    assert chat_id == f"onebot:group:{GROUP}"
    assert text in BUILT_IN_HOLIDAYS["new_year"].fallback_messages
    messenger.send_plain_text.assert_awaited_once()
    row = db.get_holiday_dispatch(chat_id, "new_year", NEW_YEAR_DATE)
    assert (row["status"], row["attempt_count"], row["message_preview"]) == ("sent", 1, text)
    assert db.list_holiday_dispatches() == [row]


async def test_scheduler_concurrent_ticks_share_a_sqlite_claim(workspace):
    db, settings = workspace
    save_new_year_policy(db)
    entered, finish = asyncio.Event(), asyncio.Event()

    async def send(chat_id, text):
        entered.set()
        await finish.wait()

    messenger = SimpleNamespace(send_plain_text=AsyncMock(side_effect=send))
    first = OneBotHolidayScheduler(db, settings, messenger)
    second = OneBotHolidayScheduler(Database(db.db_path), settings, messenger)
    running = asyncio.create_task(first.tick(LOCAL_NEW_YEAR_MORNING))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert await second.tick(LOCAL_NEW_YEAR_MORNING) == 0
    finally:
        finish.set()
        assert await running == 1
    messenger.send_plain_text.assert_awaited_once()


async def test_failed_manual_send_preserves_a_delivery_for_the_scheduler(workspace):
    db, settings = workspace
    save_new_year_policy(db)
    messenger = SimpleNamespace(send_plain_text=AsyncMock())
    scheduler = OneBotHolidayScheduler(db, settings, messenger)
    now = LOCAL_NEW_YEAR_MORNING
    assert await scheduler.tick(now) == 1
    row = db.record_holiday_dispatch(
        f"onebot:group:{GROUP}", "group", GROUP, "new_year", "元旦", NEW_YEAR_DATE, "failed",
        error_summary="手动发送失败", dispatched_at=now.isoformat(),
    )
    assert row["status"] == "sent" and row["attempt_count"] == 2
    assert await scheduler.tick(now + timedelta(minutes=5)) == 0
    messenger.send_plain_text.assert_awaited_once()


@pytest.mark.parametrize("eventual_success", [True, False])
async def test_retry_cooldown_and_attempt_limit(workspace, eventual_success):
    db, settings = workspace
    save_new_year_policy(db)
    error = OneBotActionError("provider https://service.example/?token=secret Bearer secret-abc")
    messenger = SimpleNamespace(send_plain_text=AsyncMock(
        side_effect=[error, error, None if eventual_success else error],
    ))
    scheduler = OneBotHolidayScheduler(db, settings, messenger)
    now = LOCAL_NEW_YEAR_MORNING
    assert await scheduler.tick(now) == 0
    assert await scheduler.tick(now + timedelta(minutes=4, seconds=59)) == 0
    messenger.send_plain_text.assert_awaited_once()
    row = db.list_holiday_dispatches()[0]
    assert row["status"] == "failed" and row["attempt_count"] == 1
    assert "secret" not in row["error_summary"] and "[redacted]" in row["error_summary"]
    assert await scheduler.tick(now + timedelta(minutes=5)) == 0
    assert await scheduler.tick(now + timedelta(minutes=10)) == int(eventual_success)
    assert await scheduler.tick(now + timedelta(minutes=15)) == 0
    assert messenger.send_plain_text.await_count == 3
    row = db.list_holiday_dispatches()[0]
    assert row["attempt_count"] == 3
    assert row["status"] == ("sent" if eventual_success else "failed")


async def test_skipped_rows_are_terminal_and_audit_text_is_truncated(workspace):
    db, settings = workspace
    save_new_year_policy(db)
    row = db.record_holiday_dispatch(
        f"onebot:group:{GROUP}", "group", GROUP, "new_year", "元旦", NEW_YEAR_DATE, "skipped",
        message_preview="祝" * 201, error_summary="误" * 241,
    )
    assert len(row["message_preview"]) == 200
    assert len(row["error_summary"]) == 240
    messenger = SimpleNamespace(send_plain_text=AsyncMock())
    assert await OneBotHolidayScheduler(db, settings, messenger).tick(LOCAL_NEW_YEAR_MORNING) == 0
    messenger.send_plain_text.assert_not_awaited()


async def test_scheduler_paused_disconnected_and_effective_allowlists(workspace):
    db, settings = workspace
    settings = settings.model_copy(update={
        "onebot_allowed_groups": "77777", "onebot_allowed_users": "88888",
    })
    save_new_year_policy(db, targets=[
        HolidayTarget(kind="group", target_id=GROUP), HolidayTarget(kind="private", target_id=USER),
    ])
    messenger = SimpleNamespace(send_plain_text=AsyncMock())
    connected = Mock(return_value=False)
    scheduler = OneBotHolidayScheduler(db, settings, messenger, ready=connected)
    save_bot_controls(db, BotControlsPolicy(paused_channels=["onebot"]))
    assert await scheduler.tick(LOCAL_NEW_YEAR_MORNING) == 0
    connected.assert_not_called()
    save_bot_controls(db, BotControlsPolicy())
    assert await scheduler.tick(LOCAL_NEW_YEAR_MORNING) == 0
    connected.return_value = True
    assert await scheduler.tick(LOCAL_NEW_YEAR_MORNING) == 0
    assert db.list_holiday_dispatches() == []
    save_bot_controls(db, BotControlsPolicy(onebot_allowed_groups=[GROUP], onebot_allowed_users=[]))
    scheduler = OneBotHolidayScheduler(
        db, settings, messenger, ready=connected, sleep_fn=AsyncMock(),
    )
    assert await scheduler.tick(LOCAL_NEW_YEAR_MORNING) == 2
    assert {args.args[0] for args in messenger.send_plain_text.await_args_list} == {
        f"onebot:group:{GROUP}", f"onebot:private:{USER}",
    }


async def test_scheduler_target_filters_overrides_and_jitter(workspace, monkeypatch):
    db, settings = workspace
    custom = CustomHoliday(id="team_day", name="团队日", month=1, day=1)
    save_new_year_policy(db, custom_holidays=[custom], targets=[
        HolidayTarget(kind="group", target_id=GROUP, style="warm"),
        HolidayTarget(kind="private", target_id=USER, holiday_keys=["team_day"], style="brief"),
        HolidayTarget(kind="group", target_id="55555", enabled=False),
        HolidayTarget(kind="private", target_id="66666", holiday_keys=[]),
        HolidayTarget(kind="group", target_id="77777", send_time="10:00"),
    ])
    messenger = SimpleNamespace(send_plain_text=AsyncMock())
    sleep = AsyncMock()
    uniform = Mock(side_effect=[4.1, 5.2])
    generate = AsyncMock(return_value=("节日快乐！", "fallback"))
    monkeypatch.setattr(holidays.random, "uniform", uniform)
    monkeypatch.setattr(holidays, "generate_holiday_greeting", generate)
    scheduler = OneBotHolidayScheduler(db, settings, messenger, sleep_fn=sleep)
    assert await scheduler.tick(LOCAL_NEW_YEAR_MORNING) == 3
    assert uniform.call_args_list == [call(3.0, 8.0), call(3.0, 8.0)]
    assert sleep.await_args_list == [call(4.1), call(5.2)]
    assert [item.args for item in generate.await_args_list] == [
        (BUILT_IN_HOLIDAYS["new_year"], "group", "warm", False),
        (custom, "group", "warm", False),
        (custom, "private", "brief", False),
    ]
    assert len(db.list_holiday_dispatches(limit=2)) == 2
    rows = db.list_holiday_dispatches()
    assert [(r["target_kind"], r["holiday_key"]) for r in rows] == [
        ("private", custom.id), ("group", custom.id), ("group", "new_year"),
    ]


async def test_scheduler_rechecks_window_after_jitter(workspace, monkeypatch):
    db, settings = workspace
    save_new_year_policy(db, targets=[
        HolidayTarget(kind="group", target_id=GROUP), HolidayTarget(kind="private", target_id=USER),
    ])
    current = LOCAL_NEW_YEAR_MORNING + timedelta(hours=2, seconds=-1)

    async def sleep(delay):
        nonlocal current
        current += timedelta(seconds=delay)

    monkeypatch.setattr(holidays, "utc_now", lambda now=None: current)
    messenger = SimpleNamespace(send_plain_text=AsyncMock())
    scheduler = OneBotHolidayScheduler(db, settings, messenger, sleep_fn=sleep)
    assert await scheduler.tick() == 1
    messenger.send_plain_text.assert_awaited_once()
    assert len(db.list_holiday_dispatches()) == 1


def completion(text):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


async def test_greeting_fast_llm_prompt_semaphore_and_cleanup(workspace):
    db, settings = workspace
    semaphore = asyncio.Semaphore(1)
    custom = CustomHoliday(
        id="team_day", name="团队日", month=3, day=21, greeting_hint="感谢大家这一年的并肩努力",
    )

    async def complete(messages, **kwargs):
        assert semaphore.locked()
        return completion('  “  [CQ:at,qq=all] 今天也一起开心呀！ [cq:image,file=x] ”   ')

    router = SimpleNamespace(complete=AsyncMock(side_effect=complete))
    result = await generate_holiday_greeting(
        custom, "group", "warm", True, settings=settings, db=db, router=router,
        semaphore=semaphore,
    )
    assert result == ("今天也一起开心呀！", "llm")
    assert not semaphore.locked()
    args, kwargs = router.complete.await_args
    assert re.fullmatch(r"holiday-onebot-[a-f0-9]{8}", kwargs.pop("run_id"))
    assert kwargs == {"tier": "fast", "temperature": 0.9, "max_tokens": 160, "timeout": 15.0}
    prompt = " ".join(message["content"] for message in args[0])
    assert all(word in prompt for word in ("QQ群", "温暖正式", "团队日", custom.greeting_hint))
    assert all(word in prompt for word in ("Markdown", "CQ 码", "QQ 号"))


@pytest.mark.parametrize("result", ["[CQ:at,qq=all]", "", TimeoutError(), RuntimeError()])
async def test_blank_and_failed_llm_fall_back(workspace, result):
    db, settings = workspace
    holiday = BUILT_IN_HOLIDAYS["new_year"]
    complete = AsyncMock(side_effect=[result] if isinstance(result, Exception) else None)
    complete.return_value = completion(result if isinstance(result, str) else "")
    text, source = await generate_holiday_greeting(
        holiday, "private", "lively", True, settings=settings, db=db,
        router=SimpleNamespace(complete=complete),
    )
    assert source == "fallback" and text in holiday.fallback_messages


async def test_greeting_length_and_llm_opt_out(workspace):
    db, settings = workspace
    holiday = CustomHoliday(id="team_day", name="团队日", month=3, day=21)
    router = SimpleNamespace(complete=AsyncMock(return_value=completion("祝" * 300)))
    text, source = await generate_holiday_greeting(
        holiday, "private", "brief", True, settings=settings, db=db, router=router,
    )
    assert source == "llm" and len(text) == 260 and text.endswith("…")
    router.complete.reset_mock()
    text, source = await generate_holiday_greeting(
        holiday, "private", "brief", False, settings=settings, db=db, router=router,
    )
    assert source == "fallback" and holiday.name in text
    router.complete.assert_not_awaited()


@pytest.fixture
async def bot(workspace, monkeypatch):
    db, settings = workspace
    save_new_year_policy(db, enabled=False, targets=[])
    monkeypatch.setattr(onebot, "holiday_today", lambda policy: date(2027, 1, 1))
    actions = onebot.OneBotActionClient(asyncio.get_running_loop())
    socket = ActionSocket(actions)
    actions.attach(socket)
    messenger = onebot.OneBotAPIMessenger(actions, db)
    service = onebot.OneBotService(db, settings, messenger, plugins=[])
    try:
        yield service, socket
    finally:
        actions.detach()


async def command(bot, number, content, *, sender=ADMIN, group=None):
    service, socket = bot
    socket.requests.clear()
    assert await service.handle_event(message(number, content, user=sender, group=group))
    return "".join(
        segment["data"]["text"]
        for action, params in socket.requests if action in {"send_private_msg", "send_group_msg"}
        for segment in params["message"] if segment["type"] == "text"
    )


async def test_admin_holiday_commands(bot, workspace):
    db, _ = workspace
    assert "/holiday add" in await command(bot, 1, "/holiday")
    assert "/holiday preview" in await command(bot, 2, "/节日 help")
    assert "/holiday" in await command(bot, 3, "/groupjob help")
    assert "已启用" in await command(bot, 4, "/holiday enable")
    assert load_holiday_policy(db).enabled
    assert "2027-01-01 元旦" in await command(bot, 5, "/holiday next")
    assert "2027-01-01 元旦" in await command(bot, 6, "/holiday next 1")
    assert "1 至 366" in await command(bot, 7, "/holiday next 367")
    assert "已保存" in await command(bot, 8, f"/holiday add group {GROUP} 10:30 warm")
    assert "已保存" in await command(bot, 9, f"/holiday add private {USER} brief")
    assert "已保存" in await command(bot, 10, f"/holiday add group {GROUP} 11:00")
    result = await command(bot, 11, "/holiday list")
    assert all(part in result for part in ("new_year", GROUP, "11:00 warm", USER, "09:00 brief"))
    assert "已保存" in await command(
        bot, 12, '/holiday custom add team_day "团队 纪念日" solar 01-02 并肩 一起',
    )
    assert "已保存" in await command(
        bot, 13, '/holiday custom add team_day "团队 纪念日" solar 01-03 "新的一年"',
    )
    policy = load_holiday_policy(db)
    assert policy.custom_holidays[0].greeting_hint == "新的一年"
    assert "2027-01-03 团队 纪念日" in await command(bot, 14, "/holiday next 90")
    assert "团队 纪念日祝福预览（fallback）" in await command(
        bot, 15, '/holiday preview "团队 纪念日" private brief',
    )
    assert not db.list_holiday_dispatches()
    assert "已发送元旦" in await command(bot, 16, f"/holiday send group {GROUP} new_year lively")
    assert "已发送团队 纪念日" in await command(
        bot, 17, f'/holiday send private {USER} "团队 纪念日"',
    )
    rows = db.list_holiday_dispatches()
    assert [(row["target_id"], row["holiday_key"], row["status"]) for row in rows] == [
        (USER, "team_day", "sent"), (GROUP, "new_year", "sent"),
    ]
    status = await command(bot, 18, "/holiday status")
    assert all(text in status for text in (
        "09:00", "lively", "120 分钟", "已启用节日 2 个", "目标 2 个", "2027-01-01", "已发送",
    ))
    policy.targets[0].holiday_keys = ["team_day"]
    save_holiday_policy(db, policy)
    assert "已删除" in await command(bot, 19, "/holiday custom rm team_day")
    assert load_holiday_policy(db).targets[0].holiday_keys == []
    assert "已移除" in await command(bot, 20, f"/holiday del private {USER}")
    assert "已移除" in await command(bot, 21, f"/holiday remove group {GROUP}")
    assert "已停用" in await command(bot, 22, "/holiday disable")
    assert not load_holiday_policy(db).enabled


async def test_admin_rejects_group_non_admin_and_invalid_arguments(bot, workspace):
    db, _ = workspace
    assert "管理员私聊" in await command(bot, 1, "/holiday enable", sender=int(USER))
    assert "请私聊" in await command(bot, 2, "/节日 enable", group=int(GROUP))
    assert not load_holiday_policy(db).enabled
    assert "参数无效" in await command(bot, 3, "/holiday add group 1234")
    assert "参数无效" in await command(bot, 4, f"/holiday add group {GROUP} 25:00")
    assert "未找到" in await command(bot, 5, "/holiday preview missing")
    assert "未找到" in await command(bot, 6, f"/holiday rm private {USER}")
    assert "/holiday custom" in await command(bot, 7, '/holiday custom add "unclosed')
    assert "日期须为 MM-DD" in await command(bot, 8, "/holiday custom add new 纪念日 solar 2-01")
    assert "参数无效" in await command(bot, 9, "/holiday custom add new 纪念日 solar 02-30")
    assert "未找到" in await command(bot, 10, "/holiday custom del unknown")
    assert not db.list_holiday_dispatches()


async def test_admin_send_failure_is_audited(bot, workspace, monkeypatch):
    db, _ = workspace
    service, _ = bot
    monkeypatch.setattr(service._messenger, "send_plain_text", AsyncMock(
        side_effect=OneBotActionError("OneBot 发送失败。"),
    ))
    assert "发送失败" in await command(bot, 1, f"/holiday send group {GROUP} 元旦")
    assert db.list_holiday_dispatches()[0]["status"] == "failed"


@pytest.fixture
def api(workspace, monkeypatch):
    db, settings = workspace
    action = AsyncMock()
    monkeypatch.setattr(dashboard, "request_onebot_action", action)
    monkeypatch.setattr(dashboard, "holiday_today", lambda policy: date(2027, 1, 1))
    app = dashboard.create_dashboard_app(settings, db, start_alert_monitor=False)
    with TestClient(app, headers=HEADERS) as client:
        yield client, action


def test_dashboard_get_put_and_reset(api, workspace):
    client, _ = api
    db, settings = workspace
    payload = client.get(HOLIDAY_URL).json()
    assert set(payload) == {
        "available", "disabled_reason", "policy", "catalog", "upcoming", "styles",
        "recent_dispatches",
    }
    assert payload["available"] and payload["disabled_reason"] is None
    assert payload["policy"] == OneBotHolidayPolicy().model_dump()
    assert len(payload["catalog"]) == 16
    assert payload["catalog"][0] == {
        "key": "new_year", "name": "元旦", "calendar": "solar", "date_spec": "公历 1 月 1 日",
        "default_enabled": True, "next_date": NEW_YEAR_DATE, "days_until": 0,
    }
    assert payload["upcoming"][0] == {
        "key": "new_year", "name": "元旦", "date": NEW_YEAR_DATE, "days_until": 0,
        "is_custom": False, "enabled": True,
    }
    assert [style["id"] for style in payload["styles"]] == ["lively", "warm", "brief"]
    assert payload["recent_dispatches"] == []

    body = {
        "enabled": True, "use_llm": False, "enabled_holidays": ["new_year", "new_year"],
        "targets": [{"kind": "group", "target_id": f"onebot:group:{GROUP}"}],
        "custom_holidays": [{"id": "team_day", "name": "团队日", "month": 1, "day": 2}],
    }
    response = client.put(HOLIDAY_URL, json=body)
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] and data["summary"]
    assert data["policy"]["enabled_holidays"] == ["new_year"]
    assert data["policy"]["targets"][0]["target_id"] == GROUP
    assert data["upcoming"][1] == {
        "key": "team_day", "name": "团队日", "date": "2027-01-02", "days_until": 1,
        "is_custom": True, "enabled": True,
    }
    assert load_holiday_policy(db).enabled
    assert client.put(HOLIDAY_URL, json={"reset": False}).status_code == 422
    assert client.put(HOLIDAY_URL, json={"reset": 1}).status_code == 422
    assert client.put(HOLIDAY_URL, json={"timezone": "x/invalid"}).status_code == 422
    reset = client.put(HOLIDAY_URL, json={"reset": True})
    assert reset.status_code == 200 and reset.json()["policy"] == OneBotHolidayPolicy().model_dump()
    assert db.get_app_setting(HOLIDAY_POLICY_KEY) is None
    audit = ActionAuditLog(settings.data_dir).read_recent_audit()
    assert [row["action_id"] for row in audit] == ["update_onebot_holidays"] * 2
    assert [row["details"]["reset"] for row in audit] == [True, False]


def test_dashboard_preview(api, workspace):
    client, action = api
    db, _ = workspace
    save_new_year_policy(db, custom_holidays=[
        CustomHoliday(id="team_day", name="团队日", month=1, day=2),
    ])
    body = {"holiday_key": "team_day", "target_kind": "private", "style": "brief", "use_llm": False}
    response = client.post(f"{HOLIDAY_URL}/preview", json=body)
    assert response.status_code == 200
    data = response.json()
    assert data == {
        "ok": True, "holiday_key": "team_day", "holiday_name": "团队日",
        "message": data["message"], "source": "fallback",
    }
    assert "团队日" in data["message"]
    assert client.post(
        f"{HOLIDAY_URL}/preview", json={**body, "holiday_key": "missing"},
    ).status_code == 404
    assert client.post(
        f"{HOLIDAY_URL}/preview", json={**body, "style": "missing"},
    ).status_code == 422
    action.assert_not_awaited()
    assert not db.list_holiday_dispatches()


def test_dashboard_test_send(api, workspace):
    client, action = api
    db, settings = workspace
    save_new_year_policy(db, enabled=False)
    request = {
        "holiday_key": "new_year", "kind": "group", "target_id": GROUP,
        "message": "  元旦快乐！  ",
    }
    response = client.post(f"{HOLIDAY_URL}/test-send", json=request)
    assert response.status_code == 200
    data = response.json()
    assert data == {
        "ok": True, "summary": data["summary"], "message": "元旦快乐！", "source": "custom",
    }
    action.assert_awaited_once_with(settings, "send_group_msg", {
        "group_id": int(GROUP), "message": [{"type": "text", "data": {"text": "元旦快乐！"}}],
    })
    response = client.post(f"{HOLIDAY_URL}/test-send", json={
        **request, "kind": "private", "target_id": USER, "message": None,
    })
    assert response.status_code == 200 and response.json()["source"] == "fallback"
    action.assert_awaited_with(settings, "send_private_msg", {
        "user_id": int(USER),
        "message": [{"type": "text", "data": {"text": response.json()["message"]}}],
    })
    assert client.post(
        f"{HOLIDAY_URL}/test-send", json={**request, "holiday_key": "missing"},
    ).status_code == 404
    for invalid in ({"target_id": "012345"}, {"target_id": f"onebot:group:{GROUP}"},
                    {"message": "   "}, {"message": "节" * 501}):
        assert client.post(
            f"{HOLIDAY_URL}/test-send", json={**request, **invalid},
        ).status_code == 422
    action.side_effect = OneBotActionError("request failed Bearer hidden-test-token")
    failed = client.post(f"{HOLIDAY_URL}/test-send", json={**request, "target_id": "78901"})
    assert failed.status_code == 502 and "hidden-test-token" not in failed.text
    rows = client.get(HOLIDAY_URL).json()["recent_dispatches"]
    assert [(row["target_id"], row["status"]) for row in rows] == [
        ("78901", "failed"), (USER, "sent"), (GROUP, "sent"),
    ]
    assert rows[2]["holiday_date"] == NEW_YEAR_DATE and rows[2]["message_preview"] == "元旦快乐！"
    audit = ActionAuditLog(settings.data_dir).read_recent_audit()
    assert [row["action_id"] for row in audit] == ["test_send_onebot_holiday"] * 3
    assert [row["status"] for row in audit] == ["failed", "completed", "completed"]


@pytest.mark.parametrize("write_enabled", [True, False])
def test_dashboard_auth_and_write_capability(workspace, write_enabled):
    db, settings = workspace
    settings = settings.model_copy(update={"dashboard_enable_actions": write_enabled})
    app = dashboard.create_dashboard_app(settings, db, start_alert_monitor=False)
    with TestClient(app) as client:
        assert client.get(HOLIDAY_URL).status_code == 401
        available = client.get(HOLIDAY_URL, headers=HEADERS).json()
        assert available["available"] == write_enabled
        assert bool(available["disabled_reason"]) != write_enabled
        requests = [
            ("PUT", HOLIDAY_URL, {"reset": True}),
            ("POST", f"{HOLIDAY_URL}/preview", {
                "holiday_key": "new_year", "target_kind": "group", "style": "lively",
            }),
            ("POST", f"{HOLIDAY_URL}/test-send", {
                "holiday_key": "new_year", "kind": "group", "target_id": GROUP,
            }),
        ]
        for method, url, body in requests:
            assert client.request(method, url, json=body).status_code == 401
            if not write_enabled:
                assert client.request(method, url, json=body, headers=HEADERS).status_code == 403


def test_dashboard_holidays_migrate_dispatch_table_on_first_write(api, workspace):
    client, _ = api
    db, _ = workspace
    with db.connect() as connection:
        connection.execute("DROP TABLE onebot_holiday_dispatches")
        connection.execute("DROP TABLE onebot_holiday_dispatch_claims")
    assert client.get(HOLIDAY_URL).json()["recent_dispatches"] == []
    response = client.post(f"{HOLIDAY_URL}/test-send", json={
        "holiday_key": "new_year", "kind": "group", "target_id": GROUP, "message": "元旦快乐",
    })
    assert response.status_code == 200
    assert db.list_holiday_dispatches()[0]["status"] == "sent"
