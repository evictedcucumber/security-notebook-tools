import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCS = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
LINK = re.compile(r"\]\(([^)\s]+)\)")
DOC_PATH = re.compile(r"\bdocs/[\w.-]+\.md\b")


def _slug(heading: str) -> str:
    text = re.sub(r"[^\w\- ]", "", heading.strip().lower())
    return text.replace(" ", "-")


def _anchors(path: Path) -> set[str]:
    text = re.sub(r"```.*?```", "", path.read_text(encoding="utf-8"), flags=re.DOTALL)
    anchors: set[str] = set()
    for heading in re.findall(r"^#+ (.+)$", text, re.MULTILINE):
        slug = base = _slug(heading)
        n = 0
        while slug in anchors:  # GitHub suffixes repeated headings: x, x-1, x-2
            n += 1
            slug = f"{base}-{n}"
        anchors.add(slug)
    return anchors


def _relative_links(path: Path) -> list[str]:
    links = LINK.findall(path.read_text(encoding="utf-8"))
    return [link for link in links if not re.match(r"[a-z]+:", link)]


@pytest.mark.parametrize("doc", DOCS, ids=lambda p: p.name)
def test_relative_links_resolve(doc):
    for link in _relative_links(doc):
        file, _, anchor = link.partition("#")
        target = (doc.parent / file).resolve() if file else doc
        assert target.exists(), f"{doc.name}: {link}"
        if anchor and target.suffix == ".md":
            assert anchor in _anchors(target), f"{doc.name}: {link}"


def test_docstring_doc_paths_exist():
    for source in (ROOT / "src").rglob("*.py"):
        for path in DOC_PATH.findall(source.read_text(encoding="utf-8")):
            assert (ROOT / path).exists(), f"{source.name}: {path}"


def test_every_doc_is_linked_from_the_readme():
    linked = {(ROOT / link.partition("#")[0]).resolve() for link in _relative_links(DOCS[0])}
    for doc in DOCS[1:]:
        assert doc.resolve() in linked, doc.name
