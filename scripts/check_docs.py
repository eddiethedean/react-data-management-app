"""Validate rendered local Markdown paths and heading anchors."""

from __future__ import annotations

import sys
import unicodedata
from html.parser import HTMLParser
from os import walk
from pathlib import Path
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token

ROOT = Path(__file__).resolve().parent.parent
MARKDOWN = MarkdownIt("commonmark").enable("table")


class _HtmlTargets(HTMLParser):
    """Collect actual HTML attributes, not examples or comments."""

    def __init__(self) -> None:
        super().__init__()
        self.anchors: set[str] = set()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if anchor := values.get("id"):
            self.anchors.add(anchor)
        if tag == "a":
            if name := values.get("name"):
                self.anchors.add(name)
            if href := values.get("href"):
                self.links.append(href)
        if tag == "img" and (src := values.get("src")):
            self.links.append(src)


def _markdown_files() -> list[Path]:
    files: list[Path] = []
    excluded_dirs = {".git", ".venv", "node_modules"}
    build_dirs = {ROOT / "build", ROOT / "dist"}
    for directory, subdirectories, filenames in walk(ROOT):
        parent = Path(directory)
        subdirectories[:] = [
            name
            for name in subdirectories
            if name not in excluded_dirs and parent / name not in build_dirs
        ]
        files.extend(parent / name for name in filenames if name.endswith(".md"))
    return sorted(files)


def _heading_text(tokens: list[Token]) -> str:
    parts: list[str] = []
    for token in tokens:
        if token.type in {"text", "code_inline"}:
            parts.append(token.content)
        elif token.type in {"softbreak", "hardbreak"}:
            parts.append(" ")
        elif token.children:
            parts.append(_heading_text(token.children))
    return "".join(parts)


def _slug(title: str) -> str:
    return "".join(
        "-" if char.isspace() else char
        for char in title.strip().lower()
        if char in "-_" or char.isspace() or unicodedata.category(char)[0] in "LMN"
    )


def _document_targets(text: str) -> tuple[set[str], list[str]]:
    """Parse real headings, reference/inline links, images, and explicit HTML anchors."""
    headings: set[str] = set()
    anchors: set[str] = set()
    links: list[str] = []
    heading_open = False

    def collect(tokens: list[Token]) -> None:
        for token in tokens:
            target = (
                token.attrGet("href")
                if token.type == "link_open"
                else token.attrGet("src")
                if token.type == "image"
                else None
            )
            if isinstance(target, str):
                links.append(target)
            if token.type in {"html_block", "html_inline"}:
                html = _HtmlTargets()
                html.feed(token.content)
                html.close()
                anchors.update(html.anchors)
                links.extend(html.links)
            if token.children:
                collect(token.children)

    for token in MARKDOWN.parse(text):
        if token.type == "heading_open":
            heading_open = True
        elif token.type == "heading_close":
            heading_open = False
        elif heading_open and token.type == "inline":
            slug = _slug(_heading_text(token.children or []))
            candidate = slug
            index = 1
            while candidate in headings:
                candidate = f"{slug}-{index}"
                index += 1
            headings.add(candidate)
        collect([token])
    return headings | anchors, links


def find_broken_links() -> tuple[list[str], int, int]:
    """Return broken-link messages, Markdown-file count, and local-link count."""
    broken: list[str] = []
    markdown_files = _markdown_files()
    local_links = 0
    root = ROOT.resolve()
    documents: dict[Path, tuple[set[str], list[str]]] = {}

    def parsed_document(path: Path) -> tuple[set[str], list[str]]:
        if path not in documents:
            documents[path] = _document_targets(path.read_text(encoding="utf-8"))
        return documents[path]

    for source in markdown_files:
        for destination in parsed_document(source.resolve())[1]:
            parsed = urlsplit(destination)
            if parsed.scheme or parsed.netloc:
                continue

            local_links += 1
            target = (
                (source.parent / unquote(parsed.path)).resolve()
                if parsed.path
                else source.resolve()
            )
            try:
                target.relative_to(root)
            except ValueError:
                broken.append(f"{source.relative_to(ROOT)}: link escapes repository: {destination}")
                continue

            if not target.exists():
                broken.append(f"{source.relative_to(ROOT)}: missing target: {destination}")
            elif target.suffix.lower() == ".md" and parsed.fragment:
                if unquote(parsed.fragment) not in parsed_document(target)[0]:
                    broken.append(f"{source.relative_to(ROOT)}: missing section: {destination}")

    return broken, len(markdown_files), local_links


def main() -> int:
    broken, markdown_count, local_link_count = find_broken_links()
    if broken:
        print(f"docs-check: {len(broken)} broken local link(s)")
        for message in broken:
            print(f"  - {message}")
        return 1

    print(
        f"docs-check: {markdown_count} Markdown files and {local_link_count} local links checked; "
        "all paths and Markdown anchors exist"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
