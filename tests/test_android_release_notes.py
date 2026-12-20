import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github/scripts/android-release-notes.py"


def release_notes(version, *, cwd=ROOT, changelog=None, max_chars=None):
    command = [sys.executable, str(SCRIPT), "--version", version]
    if changelog is not None:
        command.extend(["--changelog", str(changelog)])
    if max_chars is not None:
        command.extend(["--max-chars", str(max_chars)])
    return subprocess.check_output(command, cwd=cwd, encoding="utf-8").rstrip("\n")


@pytest.fixture
def changelog(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    path.write_text(
        "# Android 更新日志\n\n"
        "## v0.1.100\n\n- 其他版本\n\n"
        "## v0.1.10\n\n- 新增更新日志\n- 优化更新提示\n\n"
        "### 详细说明\n补充内容\n\n"
        "## 0.1.9\n\n- 修复问题\n\n"
        "## v0.1.1\n\n- 旧版本\n",
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize("version", ["0.1.10", "v0.1.10"])
def test_exact_section_and_version_prefix(changelog, version):
    assert release_notes(version, changelog=changelog) == (
        "- 新增更新日志\n- 优化更新提示\n\n### 详细说明\n补充内容"
    )


@pytest.mark.parametrize("version", ["0.1.9", "v0.1.9"])
def test_unprefixed_heading(changelog, version):
    assert release_notes(version, changelog=changelog) == "- 修复问题"


def test_last_section(changelog):
    assert release_notes("0.1.1", changelog=changelog) == "- 旧版本"


def git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "--quiet")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.invalid")
    git(tmp_path, "commit", "--allow-empty", "-m", "初始版本")
    return tmp_path


def test_fallback_uses_subjects_since_previous_version_tag(repo, changelog):
    git(repo, "tag", "v0.1.9")
    git(repo, "commit", "--allow-empty", "-m", "优化更新提示", "-m", "提交正文")
    git(repo, "commit", "--allow-empty", "-m", "新增更新日志")
    git(repo, "tag", "v0.1.11")
    git(repo, "tag", "android-latest")
    assert release_notes("v0.1.11", cwd=repo, changelog=changelog) == (
        "- 新增更新日志\n- 优化更新提示"
    )


def test_fallback_without_version_tags_uses_latest_subject_and_body(repo, changelog):
    git(repo, "commit", "--allow-empty", "-m", "更新提示", "-m", "- 新增日志\n\n* 修复显示")
    git(repo, "tag", "android-latest")
    assert release_notes("0.2.0", cwd=repo, changelog=changelog) == (
        "- 更新提示\n- 新增日志\n- 修复显示"
    )


def test_empty_section_and_missing_changelog_fall_back(repo):
    changelog = repo / "CHANGELOG.md"
    changelog.write_text("## v0.1.10\n\n## v0.1.9\n- 旧版本\n", encoding="utf-8")
    assert release_notes("0.1.10", cwd=repo, changelog=changelog) == "- 初始版本"
    assert release_notes("0.1.10", cwd=repo) == "- 初始版本"


def test_fallback_when_git_history_is_empty(tmp_path):
    git(tmp_path, "init", "--quiet")
    assert release_notes("0.1.10", cwd=tmp_path) == "- 暂无更新日志"


def test_truncation_prefers_complete_bullets(changelog):
    assert release_notes("0.1.10", changelog=changelog, max_chars=12) == "- 新增更新日志"


@pytest.mark.parametrize("limit", [1, 2, 5, 8, 10])
def test_truncation_of_long_line(changelog, limit):
    notes = release_notes("0.1.10", changelog=changelog, max_chars=limit)
    assert 0 < len(notes) <= limit
    assert "\ufffd" not in notes
    if limit < len("- 新增更新日志"):
        assert notes.endswith("…")


def test_fallback_is_also_capped(repo):
    assert release_notes("0.1.10", cwd=repo, max_chars=4) == "- 初…"


def test_invalid_cap_is_rejected(changelog):
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--version", "0.1.10", "--max-chars", "0",
         "--changelog", str(changelog)],
        capture_output=True, text=True,
    )
    assert result.returncode == 2
    assert "--max-chars must be positive" in result.stderr


def test_real_changelog():
    changelog = ROOT / "mobile/android/CHANGELOG.md"
    versions = re.findall(r"^## v(\S+)$", changelog.read_text(encoding="utf-8"), re.M)
    assert versions[-1] == "0.1.5" and "0.1.11" in versions
    patches = [int(v.split(".")[2]) for v in versions]
    assert patches == list(range(patches[0], 4, -1))
    for version in versions:
        notes = release_notes(version)
        items = notes.splitlines()
        assert 1 <= len(items) <= 3
        assert all(item.startswith("- ") and re.search(r"[\u4e00-\u9fff]", item) for item in items)
        assert len(notes) <= 4000
        assert not re.search(r"https?://|\b\d{5,}\b|@", notes)
