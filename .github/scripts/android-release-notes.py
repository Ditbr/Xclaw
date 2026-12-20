#!/usr/bin/env python3
"""Extract Android release notes from the versioned changelog or git history."""

import argparse
import subprocess
from pathlib import Path


def extract_section(changelog: Path, version: str) -> str:
    version = version.removeprefix("v")
    try:
        lines = changelog.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return ""

    headings = {f"## v{version}", f"## {version}"}
    section = []
    found = False
    for line in lines:
        if line.startswith("## "):
            if found:
                break
            found = line.rstrip() in headings
        elif found:
            section.append(line)
    return "\n".join(section).strip()


def git_output(*args: str) -> str:
    try:
        return subprocess.check_output(
            ["git", *args], text=True, encoding="utf-8", stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def git_notes(version: str) -> str:
    previous_tag = git_output(
        "describe", "--tags", "--match", "v*", "--exclude", f"v{version.removeprefix('v')}",
        "--abbrev=0", "HEAD",
    )
    history = git_output("log", "--format=%s", f"{previous_tag}..HEAD") if previous_tag else ""
    if not history:
        history = git_output("log", "-1", "--format=%s%n%b")
    lines = (line.strip() for line in history.splitlines())
    return "\n".join(f"- {line.removeprefix('- ').removeprefix('* ')}" for line in lines if line)


def cap_notes(notes: str, max_chars: int) -> str:
    if len(notes) <= max_chars:
        return notes
    # Keep complete changelog lines wherever possible, including whole bullets.
    newline = notes.rfind("\n", 0, max_chars + 1)
    if newline > 0:
        return notes[:newline].rstrip()
    return notes[:max_chars - 1].rstrip() + "…"


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--version", required=True)
    cli.add_argument("--changelog", type=Path, default=Path("mobile/android/CHANGELOG.md"))
    cli.add_argument("--max-chars", type=int, default=4000)
    args = cli.parse_args()
    if args.max_chars < 1:
        cli.error("--max-chars must be positive")

    notes = (
        extract_section(args.changelog, args.version)
        or git_notes(args.version)
        or "- 暂无更新日志"
    )
    print(cap_notes(notes, args.max_chars), end="")


if __name__ == "__main__":
    main()
