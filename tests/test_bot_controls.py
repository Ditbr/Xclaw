import pytest
from pydantic import ValidationError

from xclaw.observability.controls import BotControlsPolicy, GroupUserRule, PrivateUserRule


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
    assert rule.allow_help is None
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


@pytest.mark.parametrize(("channel", "user_id", "normalized"), [
    ("onebot", " onebot:private:12345 ", "12345"),
    ("qq", "qq:private:uid_123", "uid_123"),
    ("feishu", " ou_user ", "ou_user"),
])
def test_private_rule_normalization(channel, user_id, normalized):
    rule = PrivateUserRule(channel=channel, user_id=user_id, label=" 备注\n第二行 ")
    assert rule.key == (channel, normalized)
    assert rule.label == "备注 第二行"
    assert PrivateUserRule.model_validate_json(rule.model_dump_json()) == rule
    assert rule.muted is False
    assert rule.allow_media is rule.allow_web_tools is rule.allow_watchlist is None
    assert rule.allow_help is None
    assert rule.chat_rate_limit_per_hour is rule.media_daily_limit is None


@pytest.mark.parametrize("fields", [
    {"user_id": "1234"}, {"user_id": "01234"}, {"user_id": "１２３４５"},
    {"user_id": "123456789012345678901"}, {"channel": "other"},
    {"channel": "qq", "user_id": "a/b"}, {"channel": "feishu", "user_id": "a"},
    {"label": "a" * 41}, {"chat_rate_limit_per_hour": -1}, {"chat_rate_limit_per_hour": 501},
    {"media_daily_limit": -1}, {"media_daily_limit": 101}, {"group_id": "12345"},
])
def test_private_rule_validation(fields):
    with pytest.raises(ValidationError):
        PrivateUserRule.model_validate({"user_id": "12345", **fields})


def test_private_rule_capacity_and_lookup_precedence():
    rules = [PrivateUserRule(user_id=str(user)) for user in range(10000, 10201)]
    with pytest.raises(ValidationError, match="at most 200"):
        BotControlsPolicy(private_user_rules=rules)
    with pytest.raises(ValidationError, match="Duplicate private user rule"):
        BotControlsPolicy(private_user_rules=[
            rules[0], PrivateUserRule(user_id="onebot:private:10000"),
        ])
    onebot, qq, feishu = [
        PrivateUserRule(channel=channel, user_id="12345") for channel in ("onebot", "qq", "feishu")
    ]
    group = GroupUserRule(channel="feishu", group_id="oc_group", user_id="12345")
    policy = BotControlsPolicy(private_user_rules=[onebot, qq, feishu], group_user_rules=[group])
    assert policy.find_user_rule("onebot:private:12345", " 12345 ") == onebot
    assert policy.find_user_rule("qq:private:12345", "12345") == qq
    assert policy.find_user_rule("qq:c2c:12345", "12345") == qq
    assert policy.find_user_rule("oc_private", "12345") == feishu
    assert policy.find_user_rule("oc_group", "12345") == group
    for chat in ("onebot:group:12345", "qq:group:12345", ""):
        assert policy.find_user_rule(chat, "12345") is None
    assert policy.find_user_rule("onebot:private:12345", "") is None
    assert BotControlsPolicy.model_validate({"group_user_rules": []}).private_user_rules == []


@pytest.mark.parametrize(("chat_id", "channel", "group_id", "toggle"), [
    ("onebot:group:12345", "onebot", "12345", "qq_group_help_enabled"),
    ("qq:group:abc_group", "qq", "abc_group", "qq_group_help_enabled"),
    ("onebot:private:67890", "onebot", None, "qq_private_help_enabled"),
    ("qq:private:67890", "qq", None, "qq_private_help_enabled"),
    ("qq:c2c:67890", "qq", None, "qq_private_help_enabled"),
    ("oc_group", "feishu", "oc_group", None),
])
@pytest.mark.parametrize("allow_help", [None, True, False])
def test_help_policy_precedence(chat_id, channel, group_id, toggle, allow_help):
    user = "67890"
    default = BotControlsPolicy.model_validate({})
    assert default.qq_group_help_enabled and default.qq_private_help_enabled
    assert not default.controls_apply_to_admins and default.onebot_friend_auto_approve_keyword == ""
    assert default.is_help_allowed(chat_id, user)
    rule = (
        GroupUserRule(channel=channel, group_id=group_id, user_id=user, allow_help=allow_help)
        if group_id else PrivateUserRule(channel=channel, user_id=user, allow_help=allow_help)
    )
    for enabled in (True, False):
        policy = BotControlsPolicy.model_validate({
            **({toggle: enabled} if toggle else {
                "qq_group_help_enabled": False, "qq_private_help_enabled": False,
            }),
            "group_user_rules" if group_id else "private_user_rules": [rule],
        })
        policy = BotControlsPolicy.model_validate_json(policy.model_dump_json())
        expected = enabled if toggle else True
        assert policy.is_help_allowed(chat_id, "67891") is expected
        assert policy.is_help_allowed(chat_id, user) is (
            expected if allow_help is None else allow_help
        )
        assert policy.is_help_allowed(chat_id, user, is_admin=True)
        enforced = policy.model_copy(update={"controls_apply_to_admins": True})
        assert enforced.is_help_allowed(chat_id, user, is_admin=True) is (
            expected if allow_help is None else allow_help
        )
