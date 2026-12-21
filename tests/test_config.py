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
