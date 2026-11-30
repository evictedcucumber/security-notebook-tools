import re
import tomllib
from pathlib import Path

from security_notebook_tools import __version__

ROOT = Path(__file__).resolve().parent.parent


def _findall(pattern: str, path: Path) -> list[str]:
    return re.findall(pattern, path.read_text(encoding="utf-8"), re.MULTILINE)


def test_pyproject_version():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["project"]["version"] == __version__


def test_uv_lock_version():
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    (package,) = [p for p in lock["package"] if p["name"] == "security-notebook-tools"]
    assert package["version"] == __version__


def test_install_pins():
    paths = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
    pins = {p.name: _findall(r"@v(\d+\.\d+\.\d+)", p) for p in paths}
    assert any(pins.values())
    for name, found in pins.items():
        assert set(found) <= {__version__}, name


def test_api_doc_version_examples():
    found = _findall(r"__version__.*?\"(\d+\.\d+\.\d+)\"", ROOT / "docs" / "api.md")
    assert found
    assert set(found) == {__version__}


def test_claude_md_version_line():
    assert _findall(r"^Version (\d+\.\d+\.\d+)\.", ROOT / "CLAUDE.md") == [__version__]
