"""Exercise the offline module gate on isolated console fixtures."""

from pathlib import Path

import pytest

from scripts import check_dashboard


@pytest.fixture
def console(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(check_dashboard, "__file__", str(tmp_path / "scripts/check_dashboard.py"))
    root = tmp_path / "src/oasis_agent/server/static"
    root.mkdir(parents=True)
    (root / "index.html").write_text('<script type="module" src="/static/main.js"></script>')
    return root


@pytest.mark.parametrize(
    ("script", "error"),
    [
        ('import {missing as value} from "./lib.js"', "missing"),
        ('// import "./lib.js"', "unreachable.*lib.js"),
        ('import "./lib.js"; import "./absent.js"', "missing or external.*absent.js"),
        ('import "./lib.js"; import "https://example.invalid/x.js"', "missing or external"),
    ],
)
def test_gate_rejects_broken_module_graph(console: Path, script: str, error: str) -> None:
    (console / "main.js").write_text(script)
    (console / "lib.js").write_text("export const value = 1")
    with pytest.raises(SystemExit, match=error):
        check_dashboard.main()


def test_gate_links_reexports_and_cycles_without_evaluation(console: Path) -> None:
    (console / "main.js").write_text('import {value} from "./reexport.js"; import "./setup.js"')
    (console / "reexport.js").write_text('export {original as value} from "./lib.js"')
    (console / "lib.js").write_text('import "./main.js"; export const original = 1')
    (console / "setup.js").write_text('throw new Error("browser-only script ran")')
    assert check_dashboard.main() == 0
