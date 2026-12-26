"""Parse and link the console's static ES module graph without executing it."""

import json
import re
import shutil
from html.parser import HTMLParser
from pathlib import Path

from oasis_agent import commands

LINKER = Path(__file__).resolve().with_suffix(".mjs")


class DashboardScripts(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.sources: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "script":
            return
        attributes = dict(attrs)
        source = attributes.get("src")
        if source is None:
            raise ValueError("inline scripts are forbidden by the console CSP")
        if (attributes.get("type") or "").lower() != "module" or not re.fullmatch(
            r"/static/[a-z-]+\.js", source
        ):
            raise ValueError("dashboard scripts must be local static modules")
        self.sources.append(source.removeprefix("/static/"))


def dashboard_sources() -> dict[str, str]:
    root = Path(__file__).resolve().parents[1] / "src/oasis_agent/server/static"
    html = (root / "index.html").read_text()
    parser = DashboardScripts()
    parser.feed(html)
    parser.close()
    if not parser.sources:
        raise ValueError("dashboard has no module entrypoint")
    sources = {path.name: path.read_text() for path in sorted(root.glob("*.js"))}
    if any(entry not in sources for entry in parser.sources):
        raise ValueError("dashboard entrypoint is missing")
    node = shutil.which("node")
    if node is None:
        raise SystemExit("frontend gate failed: Node.js is required")
    result = commands.run(
        [node, "--experimental-vm-modules", str(LINKER)],
        input=json.dumps({"entries": parser.sources, "sources": sources}),
        text=True,
        timeout=10,
        check=False,
    )
    if result.returncode:
        raise ValueError(result.stderr.strip())
    return sources


def dashboard_source() -> str:
    """Full source for architectural and behavior tests across module boundaries."""
    return "\n".join(dashboard_sources().values())


def main() -> int:
    try:
        sources = dashboard_sources()
    except ValueError as exc:
        raise SystemExit(f"frontend module gate failed:\n{exc}") from exc
    print(f"Frontend module gate passed: {len(sources)} local modules linked")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
