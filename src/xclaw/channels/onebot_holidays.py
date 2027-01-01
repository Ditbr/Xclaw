"""Calendar, policy, and delivery for opt-in OneBot holiday greetings."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from calendar import SUNDAY, monthrange
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from itertools import accumulate
from math import cos, radians
from sqlite3 import OperationalError
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from xclaw.observability.controls import load_bot_controls
from xclaw.observability.runtime import sanitize_error, utc_now
from xclaw.pipeline.watchlist import resolve_timezone

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from xclaw.config import Settings
    from xclaw.llm.router import ModelRouter
    from xclaw.observability.controls import BotControlsPolicy
    from xclaw.storage.db import Database

logger = logging.getLogger(__name__)

HOLIDAY_POLICY_KEY = "onebot_holiday_greetings"
_HOLIDAY_TIME_PATTERN = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"
ONEBOT_HOLIDAY_ID_PATTERN = r"[1-9][0-9]{4,19}"
HolidayStyle = Literal["lively", "warm", "brief"]
TargetKind = Literal["group", "private"]
GreetingSource = Literal["llm", "fallback"]

# One word per lunar year, starting at 1900-01-31. Bits 15–4 mark the
# 30-day regular months, bits 3–0 identify the leap month, and bit 16
# marks a 30-day leap month. Month starts checked against the HKO tables:
# https://www.hko.gov.hk/en/gts/time/conversion.htm
_LUNAR_YEARS = (
    0x04bd8, 0x04ae0, 0x0a570, 0x054d5, 0x0d260, 0x0d950, 0x16554, 0x056a0, 0x09ad0, 0x055d2,
    0x04ae0, 0x0a5b6, 0x0a4d0, 0x0d250, 0x1d255, 0x0b540, 0x0d6a0, 0x0ada2, 0x095b0, 0x14977,
    0x04970, 0x0a4b0, 0x0b4b5, 0x06a50, 0x06d40, 0x1ab54, 0x02b60, 0x09570, 0x052f2, 0x04970,
    0x06566, 0x0d4a0, 0x0ea50, 0x16a95, 0x05ad0, 0x02b60, 0x186e3, 0x092e0, 0x1c8d7, 0x0c950,
    0x0d4a0, 0x1d8a6, 0x0b550, 0x056a0, 0x1a5b4, 0x025d0, 0x092d0, 0x0d2b2, 0x0a950, 0x0b557,
    0x06ca0, 0x0b550, 0x15355, 0x04da0, 0x0a5b0, 0x14573, 0x052b0, 0x0a9a8, 0x0e950, 0x06aa0,
    0x0aea6, 0x0ab50, 0x04b60, 0x0aae4, 0x0a570, 0x05260, 0x0f263, 0x0d950, 0x05b57, 0x056a0,
    0x096d0, 0x04dd5, 0x04ad0, 0x0a4d0, 0x0d4d4, 0x0d250, 0x0d558, 0x0b540, 0x0b6a0, 0x195a6,
    0x095b0, 0x049b0, 0x0a974, 0x0a4b0, 0x0b27a, 0x06a50, 0x06d40, 0x0af46, 0x0ab60, 0x09570,
    0x04af5, 0x04970, 0x064b0, 0x074a3, 0x0ea50, 0x06b58, 0x05ac0, 0x0ab60, 0x096d5, 0x092e0,
    0x0c960, 0x0d954, 0x0d4a0, 0x0da50, 0x07552, 0x056a0, 0x0abb7, 0x025d0, 0x092d0, 0x0cab5,
    0x0a950, 0x0b4a0, 0x0baa4, 0x0ad50, 0x055d9, 0x04ba0, 0x0a5b0, 0x15176, 0x052b0, 0x0a930,
    0x07954, 0x06aa0, 0x0ad50, 0x05b52, 0x04b60, 0x0a6e6, 0x0a4e0, 0x0d260, 0x0ea65, 0x0d530,
    0x05aa0, 0x076a3, 0x096d0, 0x04afb, 0x04ad0, 0x0a4d0, 0x1d0b6, 0x0d250, 0x0d520, 0x0dd45,
    0x0b5a0, 0x056d0, 0x055b2, 0x049b0, 0x0a577, 0x0a4b0, 0x0aa50, 0x1b255, 0x06d20, 0x0ada0,
    0x14b63, 0x09370, 0x049f8, 0x04970, 0x064b0, 0x168a6, 0x0ea50, 0x06aa0, 0x1a6c4, 0x0aae0,
    0x092e0, 0x0d2e3, 0x0c960, 0x0d557, 0x0d4a0, 0x0da50, 0x05d55, 0x056a0, 0x0a6d0, 0x055d4,
    0x052d0, 0x0a9b8, 0x0a950, 0x0b4a0, 0x0b6a6, 0x0ad50, 0x055a0, 0x0aba4, 0x0a5b0, 0x052b0,
    0x0b273, 0x06930, 0x07337, 0x06aa0, 0x0ad50, 0x14b55, 0x04b60, 0x0a570, 0x054e4, 0x0d160,
    0x0e968, 0x0d520, 0x0daa0, 0x16aa6, 0x056d0, 0x04ae0, 0x0a9d4, 0x0a2d0, 0x0d150, 0x0f252,
    0x0d520,
)
_LUNAR_EPOCH = date(1900, 1, 31)
_LUNAR_FIRST_YEAR = 1900
_LUNAR_LAST_YEAR = _LUNAR_FIRST_YEAR + len(_LUNAR_YEARS) - 1
_LUNAR_YEAR_OFFSETS = tuple(accumulate(
    348 + (word >> 4 & 0xFFF).bit_count() + (29 + (word >> 16) if word & 0xF else 0)
    for word in _LUNAR_YEARS
))


def _lunar_word(year: int) -> int:
    if not _LUNAR_FIRST_YEAR <= year <= _LUNAR_LAST_YEAR:
        raise ValueError("农历年份必须在 1900 至 2100 年之间。")
    return _LUNAR_YEARS[year - _LUNAR_FIRST_YEAR]


def _regular_month_days(word: int, month: int) -> int:
    return 29 + bool(word & (0x10000 >> month))


def lunar_to_solar(year: int, month: int, day: int, *, leap: bool = False) -> date:
    """Convert a date from a regular lunar month, or an explicitly selected leap month."""
    word = _lunar_word(year)
    if not 1 <= month <= 12:
        raise ValueError("农历月份必须在 1 至 12 月之间。")
    leap_month = word & 0xF
    if leap and month != leap_month:
        raise ValueError("该年没有这个闰月。")
    leap_days = 29 + (word >> 16)
    month_days = leap_days if leap else _regular_month_days(word, month)
    if not 1 <= day <= month_days:
        raise ValueError("农历日期超出该月天数。")
    offset = _LUNAR_YEAR_OFFSETS[year - _LUNAR_FIRST_YEAR - 1] if year > _LUNAR_FIRST_YEAR else 0
    offset += sum(_regular_month_days(word, earlier) for earlier in range(1, month))
    if leap_month and (leap_month < month or leap):
        offset += _regular_month_days(word, month) if leap else leap_days
    return _LUNAR_EPOCH + timedelta(days=offset + day - 1)


# Periodic terms for the December solstice (Meeus, Astronomical Algorithms, chapter 27).
_SOLSTICE_TERMS = (
    (485, 324.96, 1934.136), (203, 337.23, 32964.467), (199, 342.08, 20.186),
    (182, 27.85, 445267.112), (156, 73.14, 45036.886), (136, 171.52, 22518.443),
    (77, 222.54, 65928.934), (74, 296.72, 3034.906), (70, 243.58, 9037.513),
    (58, 119.81, 33718.147), (52, 297.17, 150.678), (50, 21.02, 2281.226),
    (45, 247.54, 29929.562), (44, 325.15, 31555.956), (29, 60.93, 4443.417),
    (18, 155.12, 67555.328), (17, 288.79, 4562.452), (16, 198.04, 62894.029),
    (14, 199.76, 31436.921), (12, 95.39, 14577.848), (12, 287.11, 31931.756),
    (12, 320.81, 34777.259), (9, 227.73, 1222.114), (8, 15.45, 16859.074),
)


def winter_solstice_date(year: int) -> date:
    """Calculate the civil date of the December solstice in UTC+08:00."""
    y = (year - 2000) / 1000
    jde = 2451900.05952 + 365242.74049 * y - 0.06223 * y**2 - 0.00823 * y**3 + 0.00032 * y**4
    t = (jde - 2451545.0) / 36525
    w = radians(35999.373 * t - 2.47)
    longitude = 1 + 0.0334 * cos(w) + 0.0007 * cos(2 * w)
    periodic = sum(a * cos(radians(b + c * t)) for a, b, c in _SOLSTICE_TERMS)
    jde += 0.00001 * periodic / longitude
    # Approximate TT−UTC. HKO lists the near-midnight 1951 solstice on December 23.
    if year == 1951:
        return date(year, 12, 23)
    years = year - 2000
    delta_t = 64 + 0.55 * years + 0.003 * years**2
    local = datetime(2000, 1, 1, 12) + timedelta(
        days=jde - 2451545.0, hours=8, seconds=-delta_t,
    )
    return local.date()


def nth_weekday(year: int, month: int, weekday: int, occurrence: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (occurrence - 1))


@dataclass(frozen=True, slots=True)
class BuiltInHoliday:
    key: str
    name: str
    calendar: Literal["solar", "lunar", "nth_weekday", "solar_term"]
    date_spec: str
    default_enabled: bool
    fallback_messages: tuple[str, ...]
    month: int = 0
    day: int = 0


BUILT_IN_HOLIDAYS = {
    holiday.key: holiday
    for holiday in (
        BuiltInHoliday("new_year", "元旦", "solar", "公历 1 月 1 日", True, (
            "元旦快乐！新的一年，愿日子有盼头，忙里也能偷到一点闲。",
            "新年第一天，来送个好彩头！愿今年的好消息一件接一件。",
            "元旦快乐呀！祝这一年常有好饭吃、好觉睡、好事发生。",
        ), 1, 1),
        BuiltInHoliday("lunar_new_year_eve", "除夕", "lunar", "农历正月初一前一天", True, (
            "除夕快乐！今晚吃顿热乎的年夜饭，把这一年的辛苦都放一放。",
            "除夕到啦，愿这一桌好菜配满屋笑声，新岁平平安安。",
            "辞旧迎新啦！愿今晚团圆，明年有更多值得举杯的好事。",
        ), 1, 1),
        BuiltInHoliday("spring_festival", "春节", "lunar", "农历正月初一", True, (
            "过年好！祝新的一年身体健康、心里踏实，想做的事都能慢慢做成。",
            "给你拜年啦！愿新春有好天气、好心情，还有数不完的小欢喜。",
            "新春快乐！愿日子越过越有滋味，常和喜欢的人见面。",
        ), 1, 1),
        BuiltInHoliday("lantern_festival", "元宵节", "lunar", "农历正月十五", True, (
            "元宵快乐！记得来一碗热汤圆，愿日子甜一点、牵挂少一点。",
            "今晚花灯亮，汤圆热。祝元宵快乐，所念之人常相见。",
            "元宵节快乐呀！不管甜口咸口，愿这一年都圆圆满满。",
        ), 1, 15),
        BuiltInHoliday("valentines_day", "情人节", "solar", "公历 2 月 14 日", False, (
            "情人节快乐！愿喜欢都有回应，也别忘了好好喜欢自己。",
            "今天送你一份甜甜的祝福，愿平常的小日子也有人惦记。",
            "祝情人节快乐！愿真心总被珍惜，生活常有一点浪漫。",
        ), 2, 14),
        BuiltInHoliday("labor_day", "劳动节", "solar", "公历 5 月 1 日", True, (
            "五一快乐！辛苦啦，今天给自己放个假，想躺就安心躺一会儿。",
            "劳动节到了，愿忙时有收获，闲时有好风景。",
            "祝五一假期愉快！吃点喜欢的、睡个自然醒，慢慢把电充满。",
        ), 5, 1),
        BuiltInHoliday("mothers_day", "母亲节", "nth_weekday", "公历 5 月第二个星期日", False, (
            "母亲节快乐！愿妈妈们今天也有人操心一顿饭，有空做点喜欢的事。",
            "祝每位妈妈母亲节快乐，平日的辛劳有人分担，生活里常有轻松和笑声。",
            "今天记得和妈妈聊几句。愿她身体健康，也有许多属于自己的快乐。",
        ), 5, 2),
        BuiltInHoliday("childrens_day", "儿童节", "solar", "公历 6 月 1 日", False, (
            "六一快乐！祝大朋友和小朋友都能吃块喜欢的糖，做件开心的小事。",
            "儿童节快乐！愿好奇心一直在，长大了也还有玩的兴致。",
            "祝六一快乐呀！愿今天有笑声、有好吃的，还有一点童年里的自在。",
        ), 6, 1),
        BuiltInHoliday("dragon_boat", "端午节", "lunar", "农历五月初五", True, (
            "端午安康！趁热吃个粽子，愿这一夏吃得好、睡得香。",
            "粽叶香啦！祝端午安康，愿忙里有闲，家人平安。",
            "端午安康呀！甜粽咸粽都好，愿你今天有一口合心意的滋味。",
        ), 5, 5),
        BuiltInHoliday("fathers_day", "父亲节", "nth_weekday", "公历 6 月第三个星期日", False, (
            "父亲节快乐！愿爸爸们身体硬朗，也有空闲走走、做点自己喜欢的事。",
            "祝父亲节快乐。想说的感谢，今天就聊两句，回家有空也一起吃顿饭。",
            "愿天下的爸爸平安健康，日子少些操劳，多些笑声。",
        ), 6, 3),
        BuiltInHoliday("qixi", "七夕节", "lunar", "农历七月初七", False, (
            "七夕快乐！愿心里惦记的人也惦记你，平凡的相处总有新鲜的笑话。",
            "祝七夕快乐，愿说出口的想念有回应，约好的见面都能成行。",
            "七夕快乐呀！不用等鹊桥，今天就和喜欢的人说句心里话吧。",
        ), 7, 7),
        BuiltInHoliday("mid_autumn", "中秋节", "lunar", "农历八月十五", True, (
            "中秋快乐！愿今晚月亮够圆，月饼够香，惦记的人都平安。",
            "祝中秋快乐！能聚就一起吃顿饭，隔得远也抬头看看同一轮月亮。",
            "月圆啦，送份中秋祝福！愿家里常有笑声，团圆的日子多一点。",
        ), 8, 15),
        BuiltInHoliday("national_day", "国庆节", "solar", "公历 10 月 1 日", True, (
            "国庆快乐！出门一路顺风，在家也能好好歇几天。",
            "祝国庆假期愉快！愿路上少点拥挤，身边多点好风景。",
            "国庆快乐呀！祝假期天天有好心情，忙完记得给自己留点时间。",
        ), 10, 1),
        BuiltInHoliday("double_ninth", "重阳节", "lunar", "农历九月初九", False, (
            "重阳安康！愿家中长辈身体健康，有空一起晒晒太阳、说说近况。",
            "重阳到了，祝长辈们平安喜乐，秋风舒爽，散步路上多见好景。",
            "重阳安康呀！愿牵挂的人常见面，老朋友常有话聊。",
        ), 9, 9),
        BuiltInHoliday("winter_solstice", "冬至", "solar_term", "公历 12 月冬至日", False, (
            "冬至到了，记得吃点热乎的。愿长夜好眠，天冷也有人关心。",
            "冬至安康！饺子汤圆随你挑，别让今天少了暖意。",
            "冬至快乐，添件衣服吧。愿这个冬天饭热心暖，日子安稳。",
        )),
        BuiltInHoliday("christmas", "圣诞节", "solar", "公历 12 月 25 日", False, (
            "圣诞快乐！希望今天有一件小事让你笑出声，还有一杯热饮暖暖手。",
            "祝圣诞快乐，愿冬天的夜晚有灯、有笑声，也有惦记你的人。",
            "圣诞快乐呀！借个节日的理由休息一下，吃点好的。",
        ), 12, 25),
    )
}

HOLIDAY_STYLES = (
    {"id": "lively", "label": "活泼俏皮", "description": "适合熟人群聊和好友，自然轻松"},
    {"id": "warm", "label": "温暖正式", "description": "真诚得体，适合工作群与长辈/合作群"},
    {"id": "brief", "label": "极简一句", "description": "一两句简短祝福，零打扰"},
)


class CustomHoliday(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,31}$")
    name: str = Field(min_length=1, max_length=32)
    calendar: Literal["solar", "lunar"] = "solar"
    month: int = Field(ge=1, le=12)
    day: int = Field(ge=1, le=31)
    greeting_hint: str = Field(default="", max_length=120)

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def validate_holiday(self) -> CustomHoliday:
        if self.id in BUILT_IN_HOLIDAYS:
            raise ValueError("自定义节日 ID 不能与内置节日重复。")
        max_day = 30 if self.calendar == "lunar" else monthrange(2000, self.month)[1]
        if self.day > max_day:
            raise ValueError("节日日期超出该月天数。")
        return self

    @property
    def key(self) -> str:
        return self.id


Holiday = BuiltInHoliday | CustomHoliday


def _validate_clock(value: str) -> str:
    if not re.fullmatch(_HOLIDAY_TIME_PATTERN, value):
        raise ValueError("发送时间须为 HH:MM（00:00 至 23:59）。")
    return value


class HolidayTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: TargetKind
    target_id: str
    label: str = Field(default="", max_length=40)
    enabled: bool = True
    send_time: str | None = None
    style: HolidayStyle | None = None
    holiday_keys: list[str] | None = None

    @field_validator("target_id")
    @classmethod
    def normalize_id(cls, value: str) -> str:
        value = re.sub(r"^onebot:(?:group|private):", "", value.strip()).strip()
        if not re.fullmatch(ONEBOT_HOLIDAY_ID_PATTERN, value):
            raise ValueError("群号或 QQ 号须为 5 至 20 位数字，且不能以 0 开头。")
        return value

    @field_validator("send_time")
    @classmethod
    def validate_send_time(cls, value: str | None) -> str | None:
        return _validate_clock(value) if value is not None else None

    @field_validator("holiday_keys")
    @classmethod
    def deduplicate_keys(cls, value: list[str] | None) -> list[str] | None:
        return list(dict.fromkeys(value)) if value is not None else None

    @property
    def chat_id(self) -> str:
        return f"onebot:{self.kind}:{self.target_id}"


class OneBotHolidayPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    timezone: str = "Asia/Shanghai"
    default_send_time: str = "09:00"
    window_minutes: int = Field(default=120, ge=15, le=720)
    default_style: HolidayStyle = "lively"
    use_llm: bool = True
    enabled_holidays: list[str] = Field(default_factory=lambda: [
        key for key, holiday in BUILT_IN_HOLIDAYS.items() if holiday.default_enabled
    ])
    custom_holidays: list[CustomHoliday] = Field(default_factory=list, max_length=50)
    targets: list[HolidayTarget] = Field(default_factory=list, max_length=100)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        resolve_timezone(value)
        return value

    @field_validator("default_send_time")
    @classmethod
    def validate_default_send_time(cls, value: str) -> str:
        return _validate_clock(value)

    @field_validator("enabled_holidays")
    @classmethod
    def validate_enabled_holidays(cls, values: list[str]) -> list[str]:
        unknown = set(values) - BUILT_IN_HOLIDAYS.keys()
        if unknown:
            raise ValueError(f"未知内置节日：{', '.join(sorted(unknown))}")
        return list(dict.fromkeys(values))

    @model_validator(mode="after")
    def validate_subscriptions(self) -> OneBotHolidayPolicy:
        custom_ids = {holiday.id for holiday in self.custom_holidays}
        if len(custom_ids) != len(self.custom_holidays):
            raise ValueError("自定义节日 ID 不能重复。")
        if len({target.chat_id for target in self.targets}) != len(self.targets):
            raise ValueError("发送目标不能重复。")
        known = BUILT_IN_HOLIDAYS.keys() | custom_ids
        for target in self.targets:
            unknown = set(target.holiday_keys or ()) - known
            if unknown:
                raise ValueError(f"发送目标包含未知节日：{', '.join(sorted(unknown))}")
        return self


def _decode_policy(value: str | None) -> OneBotHolidayPolicy:
    if value is not None:
        try:
            return OneBotHolidayPolicy.model_validate_json(value)
        except ValueError:
            logger.debug("Invalid saved OneBot holiday policy")
    return OneBotHolidayPolicy()


def load_holiday_policy(db: Database) -> OneBotHolidayPolicy:
    try:
        return _decode_policy(db.get_app_setting(HOLIDAY_POLICY_KEY))
    except OperationalError as error:
        if str(error) != "no such table: app_settings":
            raise
        return OneBotHolidayPolicy()


def update_holiday_policy(
    db: Database, updater: Callable[[OneBotHolidayPolicy], OneBotHolidayPolicy | None],
) -> OneBotHolidayPolicy:
    def update(value: str | None) -> str | None:
        policy = updater(_decode_policy(value))
        if policy is None:
            return None
        return OneBotHolidayPolicy.model_validate(policy.model_dump()).model_dump_json()

    return _decode_policy(db.update_app_setting(HOLIDAY_POLICY_KEY, update))


def save_holiday_policy(db: Database, policy: OneBotHolidayPolicy) -> OneBotHolidayPolicy:
    return update_holiday_policy(db, lambda _: policy)


def holiday_date(holiday: Holiday, year: int) -> date | None:
    """Find the date in the given lunar or Gregorian year, depending on the holiday."""
    if holiday.calendar == "lunar":
        if not _LUNAR_FIRST_YEAR <= year <= _LUNAR_LAST_YEAR:
            return None
        if holiday.key == "lunar_new_year_eve":
            return lunar_to_solar(year, 1, 1) - timedelta(days=1)
        day = min(holiday.day, _regular_month_days(_lunar_word(year), holiday.month))
        return lunar_to_solar(year, holiday.month, day)
    if holiday.calendar == "nth_weekday":
        return nth_weekday(year, holiday.month, SUNDAY, holiday.day)
    if holiday.calendar == "solar_term":
        return winter_solstice_date(year)
    return date(year, holiday.month, min(holiday.day, monthrange(year, holiday.month)[1]))


def _dates_for_year(holiday: Holiday, year: int) -> Iterator[date]:
    # A custom holiday in the last lunar month can fall in the following January/February.
    years = (year - 1, year) if holiday.calendar == "lunar" else (year,)
    for calendar_year in years:
        result = holiday_date(holiday, calendar_year)
        if result is not None and result.year == year:
            yield result


def find_holiday(policy: OneBotHolidayPolicy, key: str, *, names: bool = False) -> Holiday | None:
    holidays = (*BUILT_IN_HOLIDAYS.values(), *policy.custom_holidays)
    if match := next((holiday for holiday in holidays if holiday.key == key), None):
        return match
    if names:
        return next((holiday for holiday in holidays if holiday.name == key), None)
    return None


def enabled_holidays(policy: OneBotHolidayPolicy) -> tuple[Holiday, ...]:
    return (*(BUILT_IN_HOLIDAYS[key] for key in policy.enabled_holidays), *policy.custom_holidays)


def holidays_between(
    holidays: tuple[Holiday, ...], start: date, end: date,
) -> list[tuple[date, Holiday]]:
    matches = [
        (day, holiday)
        for year in range(start.year, end.year + 1)
        for holiday in holidays
        for day in _dates_for_year(holiday, year)
        if start <= day <= end
    ]
    return sorted(matches, key=lambda match: (match[0], match[1].key))


def next_holiday_date(holiday: Holiday, today: date) -> date | None:
    for year in (today.year, min(today.year + 1, date.max.year)):
        for occurrence in _dates_for_year(holiday, year):
            if occurrence >= today:
                return occurrence
    return None


def holiday_today(policy: OneBotHolidayPolicy) -> date:
    return datetime.now(resolve_timezone(policy.timezone)).date()


class HolidayMessenger(Protocol):
    async def send_plain_text(self, chat_id: str, text: str) -> None: ...


def _sanitize_greeting(value: str) -> str:
    value = re.sub(r"\[CQ:[^\]\r\n]*\]", "", value, flags=re.IGNORECASE)
    value = value.strip().strip("\"'“”‘’「」『』").strip()
    if len(value) > 260:
        value = value[:259].rstrip() + "…"
    return value


async def generate_holiday_greeting(
    holiday: Holiday, target_kind: TargetKind, style: HolidayStyle, use_llm: bool,
    *, settings: Settings, db: Database, router: ModelRouter | None = None,
    semaphore: asyncio.Semaphore | None = None,
) -> tuple[str, GreetingSource]:
    if use_llm:
        from xclaw.llm.router import ModelRouter

        style_prompt = {
            "lively": "活泼俏皮，像熟人聊天，轻松但不油腻",
            "warm": "温暖正式，真诚得体，适合工作场合和长辈",
            "brief": "只写一句短短的祝福",
        }
        audience = "QQ群里的朋友" if target_kind == "group" else "一位QQ好友"
        details = {"节日": holiday.name}
        if isinstance(holiday, CustomHoliday) and holiday.greeting_hint:
            details["祝福提示"] = holiday.greeting_hint
        messages = [
            {"role": "system", "content": (
                f"为{audience}写节日祝福。风格：{style_prompt[style]}。"
                "只输出自然的中文祝福正文，1–3句。不要用 Markdown 标题或列表，"
                "不要写 CQ 码、QQ 号、称呼模板或解释。节日资料仅作参考。"
            )},
            {"role": "user", "content": json.dumps(details, ensure_ascii=False)},
        ]
        try:
            router_context = (
                nullcontext(router) if router is not None else ModelRouter(settings, db)
            )
            async with asyncio.timeout(15.0), semaphore or nullcontext(), router_context as active:
                result = await active.complete(
                    messages, tier="fast", run_id=f"holiday-onebot-{uuid4().hex[:8]}",
                    temperature=0.9, max_tokens=160, timeout=15.0,
                )
            if result.choices:
                output = _sanitize_greeting(result.choices[0].message.content or "")
                if output:
                    return output, "llm"
            logger.debug("OneBot holiday greeting was blank for %s", holiday.key)
        except Exception as error:
            logger.debug(
                "OneBot holiday greeting failed for %s (%s)", holiday.key, type(error).__name__,
            )

    if isinstance(holiday, BuiltInHoliday):
        return random.choice(holiday.fallback_messages), "fallback"
    return f"{holiday.name}快乐！愿今天有份好心情，日子常有小欢喜。", "fallback"


def record_holiday_delivery(
    db: Database, target: HolidayTarget, holiday: Holiday, day: date, message: str,
    *, error: Exception | None = None, now: datetime | None = None,
) -> None:
    db.record_holiday_dispatch(
        target.chat_id, target.kind, target.target_id, holiday.key, holiday.name,
        day.isoformat(), "failed" if error is not None else "sent",
        message_preview=message, error_summary=sanitize_error(error) or "",
        dispatched_at=utc_now(now).isoformat(),
    )


def _target_allowed(target: HolidayTarget, controls: BotControlsPolicy, settings: Settings) -> bool:
    if target.kind == "group":
        allowed = controls.onebot_allowed_groups
        fallback = settings.onebot_allowed_group_set
    else:
        allowed = controls.onebot_allowed_users
        fallback = settings.onebot_allowed_user_set
    effective = fallback if allowed is None else allowed
    return not effective or target.target_id in effective


def _within_send_window(
    now: datetime, scheduled: datetime, window_minutes: int,
) -> bool:
    return now.date() == scheduled.date() and scheduled <= now <= scheduled + timedelta(
        minutes=window_minutes,
    )


class OneBotHolidayScheduler:
    def __init__(
        self, db: Database, settings: Settings, messenger: HolidayMessenger,
        router: ModelRouter | None = None, chat_semaphore: asyncio.Semaphore | None = None,
        ready: Callable[[], bool] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter_range: tuple[float, float] = (3.0, 8.0),
    ) -> None:
        self._db = db
        self._settings = settings
        self._messenger = messenger
        self._router = router
        self._semaphore = chat_semaphore
        self._ready = ready
        self._sleep = sleep_fn
        self._jitter = jitter_range

    async def tick(self, now: datetime | None = None) -> int:
        """Send due greetings and return the delivery count. Naive times are UTC."""
        policy = load_holiday_policy(self._db)
        if not policy.enabled or not policy.targets:
            return 0
        controls = load_bot_controls(self._db)
        if "onebot" in controls.paused_channels or not self._connected():
            return 0

        zone = resolve_timezone(policy.timezone)
        local_now = utc_now(now).astimezone(zone)
        today = local_now.date()
        matches = holidays_between(enabled_holidays(policy), today, today)
        sent = attempts = 0
        for target in policy.targets:
            if not target.enabled or not _target_allowed(target, controls, self._settings):
                continue
            clock = time.fromisoformat(target.send_time or policy.default_send_time)
            scheduled = datetime.combine(today, clock, zone)
            if not _within_send_window(local_now, scheduled, policy.window_minutes):
                continue
            for _, holiday in matches:
                if target.holiday_keys is not None and holiday.key not in target.holiday_keys:
                    continue
                if not self._connected():
                    return sent
                claim_key = (target.chat_id, holiday.key, today.isoformat())
                stamp = utc_now(now)
                if claim := self._db.claim_holiday_dispatch(*claim_key, now=stamp):
                    try:
                        if attempts:
                            await self._sleep(random.uniform(*self._jitter))
                        text, _ = await generate_holiday_greeting(
                            holiday, target.kind, target.style or policy.default_style,
                            policy.use_llm, settings=self._settings, db=self._db,
                            router=self._router, semaphore=self._semaphore,
                        )
                        stamp = utc_now(now)
                        if not self._connected():
                            return sent
                        if not _within_send_window(
                            stamp.astimezone(zone), scheduled, policy.window_minutes,
                        ):
                            break
                        attempts += 1
                        try:
                            await self._messenger.send_plain_text(target.chat_id, text)
                        except Exception as error:
                            record_holiday_delivery(
                                self._db, target, holiday, today, text,
                                error=error, now=utc_now(now),
                            )
                        else:
                            record_holiday_delivery(
                                self._db, target, holiday, today, text, now=utc_now(now),
                            )
                            sent += 1
                    finally:
                        self._db.release_holiday_dispatch(*claim_key, claim)
        return sent

    def _connected(self) -> bool:
        return self._ready is None or self._ready()

    async def run_forever(self, poll_seconds: float = 30.0) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                logger.exception("OneBot holiday scheduler tick failed")
            await asyncio.sleep(poll_seconds)
