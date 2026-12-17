import pytest
from pydantic import ValidationError

from xclaw.observability.controls import BotControlsPolicy, GroupUserRule


@pytest.mark.parametrize(("fields", "key"), [
    ({"group_id": " onebot:group:12345 ", "user_id": " 67890 "}, ("onebot", "12345", "67890")),
    (
        {"channel": "qq", "group_id": " qq:group:gid_123 ", "user_id": " uid:123 "},
        ("qq", "gid_123", "uid:123"),
    ),
    (
        {"channel": "qq", "group_id": "qq:group:qq:group:gid_123", "user_id": "uid:123"},
        ("qq", "gid_123", "uid:123"),
    ),
    (
        {"channel": "feishu", "group_id": " oc_group ", "user_id": " ou_user "},
        ("feishu", "oc_group", "ou_user"),
    ),
])
def test_group_user_rule_normalizes_identity_and_label(fields, key):
    rule = GroupUserRule(**fields, label="  值班经理\r\n\n 周末班  ")
    assert rule.key == key
    assert GroupUserRule.model_validate_json(rule.model_dump_json()) == rule
    assert rule.label == "值班经理 周末班"
    assert rule.muted is False
    assert rule.allow_media is rule.allow_web_tools is rule.allow_watchlist is None
    assert rule.chat_rate_limit_per_hour is rule.media_daily_limit is None
    assert GroupUserRule(**fields, label=f"  {'x' * 40}  ").label == "x" * 40


@pytest.mark.parametrize(("fields", "field"), [
    ({"channel": "unknown"}, "channel"),
    ({"group_id": "01234"}, "group_id"),
    ({"group_id": "qq:group:12345"}, "group_id"),
    ({"user_id": "onebot:67890"}, "user_id"),
    ({"user_id": "１２３４５"}, "user_id"),
    ({"channel": "qq", "group_id": "qq:group:ab"}, "group_id"),
    ({"channel": "qq", "user_id": "abc/def"}, "user_id"),
    ({"channel": "feishu", "user_id": "x" * 129}, "user_id"),
    ({"channel": "feishu", "group_id": " "}, "group_id"),
    ({"label": "x" * 41}, "label"),
    ({"chat_rate_limit_per_hour": -1}, "chat_rate_limit_per_hour"),
    ({"chat_rate_limit_per_hour": 501}, "chat_rate_limit_per_hour"),
    ({"media_daily_limit": -1}, "media_daily_limit"),
    ({"media_daily_limit": 101}, "media_daily_limit"),
    ({"unexpected": True}, "unexpected"),
])
def test_group_user_rule_rejects_invalid_fields(fields, field):
    with pytest.raises(ValidationError) as error:
        GroupUserRule.model_validate({"group_id": "12345", "user_id": "67890", **fields})
    assert (field,) in [item["loc"] for item in error.value.errors()]


def test_group_user_rules_reject_normalized_duplicates_and_more_than_200_rules():
    first = GroupUserRule(group_id="12345", user_id="67890")
    duplicate = GroupUserRule(group_id=" onebot:group:12345 ", user_id=" 67890 ", muted=True)
    with pytest.raises(ValidationError, match="Duplicate group user rule"):
        BotControlsPolicy(group_user_rules=[first, duplicate])
    rules = [GroupUserRule(group_id="12345", user_id=str(user)) for user in range(10000, 10201)]
    assert len(BotControlsPolicy(group_user_rules=rules[:200]).group_user_rules) == 200
    with pytest.raises(ValidationError, match="at most 200"):
        BotControlsPolicy(group_user_rules=rules)


def test_find_group_user_rule_matches_groups_by_channel_and_sender():
    rules = [
        GroupUserRule(channel=channel, group_id="12345", user_id="67890")
        for channel in ("onebot", "qq", "feishu")
    ]
    policy = BotControlsPolicy(group_user_rules=rules)
    for chat, rule in zip(("onebot:group:12345", "qq:group:12345", "12345"), rules, strict=True):
        assert policy.find_group_user_rule(chat, " 67890 ") == rule
        assert policy.find_group_user_rule(chat, "67891") is None
        assert policy.find_group_user_rule(chat, " ") is None
    for chat in ("onebot:private:12345", "qq:c2c:12345", "onebot:12345", "qq:group:", "other", ""):
        assert policy.find_group_user_rule(chat, "67890") is None
