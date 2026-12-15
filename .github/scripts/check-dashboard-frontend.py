"""Check the standalone dashboard's offline and safe DOM conventions."""

import argparse
import re
import subprocess
from html.parser import HTMLParser
from pathlib import Path

UNSAFE_JS = re.compile(
    r"\b(?:innerHTML|outerHTML|insertAdjacentHTML)\b"
    r"|\bdocument\s*(?:\.\s*write(?:ln)?\b|\[\s*['\"]write(?:ln)?['\"]\s*\])"
    r"|\beval\s*\(|\bnew\s+Function\b"
)
EXTERNAL_URL = re.compile(r"^(?:https?:)?//", re.IGNORECASE)
EXTERNAL_CSS = re.compile(
    r"""(?:\burl\s*\(\s*['"]?|@import\s*['"]?)(?:https?:)?//""", re.IGNORECASE,
)


class DashboardHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.current_script = None

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if name.startswith("on") and len(name) > 2:
                raise ValueError(f"Inline event attribute: {name}")
            if (tag, name) in {("script", "src"), ("link", "rel")}:
                raise ValueError(f"Forbidden resource attribute: {tag} {name}")
            if (
                name in {"src", "href", "xlink:href"} and value
                and EXTERNAL_URL.match(re.sub(r"[\x00-\x20]", "", value))
            ):
                raise ValueError(f"External resource attribute: {name}")
            if name == "style" and value and EXTERNAL_CSS.search(value):
                raise ValueError("External CSS resource")
        if tag == "script":
            self.current_script = []

    def handle_data(self, data):
        if self.current_script is not None:
            self.current_script.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.current_script is not None:
            self.scripts.append("".join(self.current_script))
            self.current_script = None


def check_dashboard(markup, *, node=None):
    if "\x00" in markup:
        raise ValueError("NUL byte found in dashboard markup")
    if UNSAFE_JS.search(markup):
        raise ValueError("Unsafe JavaScript DOM or evaluation API")
    if EXTERNAL_CSS.search(markup):
        raise ValueError("External CSS resource")
    parser = DashboardHTML()
    parser.feed(markup)
    parser.close()
    if not parser.scripts or parser.current_script is not None:
        raise ValueError("Expected at least one complete inline script")
    if node is not None:
        for number, script in enumerate(parser.scripts, start=1):
            syntax = subprocess.run([node, "--check"], input=script, text=True, capture_output=True)
            if syntax.returncode:
                raise ValueError(f"Inline script {number} failed node --check\n{syntax.stderr}")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("html", type=Path)
    path = cli.parse_args().html
    try:
        check_dashboard(path.read_text(encoding="utf-8"), node="node")
    except (OSError, ValueError) as exc:
        cli.exit(1, f"{path}: {exc}\n")
