"""Settings parsing for local plugin paths."""

import pytest
from pydantic import ValidationError

from xclaw.config import Settings


@pytest.mark.parametrize(("raw", "expected"), [
    ("", []),
    ("  , , ", []),
    ("config/plugins/one.py, , config/plugins/two", [
        "config/plugins/one.py", "config/plugins/two",
    ]),
    (' ["config/plugins/one.py", "directory,with,commas"] ', [
        "config/plugins/one.py", "directory,with,commas",
    ]),
    ("[]", []),
])
def test_onebot_plugin_paths_environment(monkeypatch, raw, expected):
    monkeypatch.setenv("XCLAW_ONEBOT_PLUGIN_PATHS", raw)
    assert Settings(_env_file=None).onebot_plugin_paths == expected


def test_onebot_plugin_paths_default_and_explicit_values(monkeypatch):
    monkeypatch.delenv("XCLAW_ONEBOT_PLUGIN_PATHS", raising=False)
    first = Settings(_env_file=None)
    second = Settings(_env_file=None)
    assert first.onebot_plugin_paths == []
    first.onebot_plugin_paths.append("plugin.py")
    assert second.onebot_plugin_paths == []
    assert Settings(_env_file=None, onebot_plugin_paths=["plugin.py"]).onebot_plugin_paths == [
        "plugin.py",
    ]


@pytest.mark.parametrize("raw", ['["unterminated"', '[123]', '[null]'])
def test_onebot_plugin_paths_reject_invalid_json(monkeypatch, raw):
    monkeypatch.setenv("XCLAW_ONEBOT_PLUGIN_PATHS", raw)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_outbound_proxy_and_arxiv_fulltext_environment(monkeypatch):
    monkeypatch.setenv("XCLAW_OUTBOUND_PROXY_URL", "http://proxy.example.test")
    monkeypatch.setenv("XCLAW_ARXIV_FULLTEXT_TIMEOUT_SECONDS", "9.5")
    monkeypatch.setenv("XCLAW_ARXIV_FULLTEXT_FAILURE_THRESHOLD", "4")
    monkeypatch.setenv("XCLAW_ARXIV_FULLTEXT_COOLDOWN_SECONDS", "0")
    settings = Settings(_env_file=None)
    assert settings.outbound_proxy_url == "http://proxy.example.test"
    assert "outbound_proxy_url" not in repr(settings)
    assert settings.arxiv_fulltext_timeout_seconds == 9.5
    assert settings.arxiv_fulltext_failure_threshold == 4
    assert settings.arxiv_fulltext_cooldown_seconds == 0.0


@pytest.mark.parametrize(("field", "invalid"), [
    ("arxiv_fulltext_timeout_seconds", [0, 61, float("nan"), float("inf")]),
    ("arxiv_fulltext_failure_threshold", [0, 21]),
    ("arxiv_fulltext_cooldown_seconds", [-1, 3601, float("nan"), float("inf")]),
])
def test_arxiv_fulltext_resilience_setting_bounds(field, invalid):
    for value in invalid:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **{field: value})
