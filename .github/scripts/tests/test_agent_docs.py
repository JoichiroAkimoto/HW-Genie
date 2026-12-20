"""AGENTS.md とスキルメタデータのドリフト防止テスト。

スキル一覧は AGENTS.md に複製せず、各 `SKILL.md` の frontmatter を正とする。
このテストは (1) 全スキルの name/description が discover 可能であること、
(2) AGENTS.md の相対リンクが実在すること、(3) README.md 内および README.md↔docs の Markdown アンカーリンクが
実在すること、を CI で保証する。
"""

from __future__ import annotations

import html
import re
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
AGENTS = ROOT / "AGENTS.md"
SKILLS_DIR = ROOT / ".agents" / "skills"


def _read_frontmatter(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8")
    match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", text, re.DOTALL)
    assert match is not None, f"{path} has no YAML frontmatter"
    data: dict[str, str] = {}
    for line in match.group(1).splitlines():
        key, sep, value = line.partition(":")
        if sep:
            data[key.strip()] = value.strip()
    return data


def test_skill_frontmatter_is_discoverable():
    skill_files = sorted(SKILLS_DIR.glob("*/SKILL.md"))
    assert skill_files, "no skills found"

    skill_dirs = {path for path in SKILLS_DIR.iterdir() if path.is_dir()}
    assert skill_dirs == {path.parent for path in skill_files}, (
        "every skill directory must contain SKILL.md"
    )

    names: list[str] = []
    for path in skill_files:
        meta = _read_frontmatter(path)
        assert meta.get("name") == path.parent.name, (
            f"{path}: frontmatter name must match the directory name"
        )
        description = meta.get("description", "")
        assert description, f"{path}: description is required"
        assert len(description) >= 20, f"{path}: description is too short"
        names.append(meta["name"])

    assert len(names) == len(set(names)), "skill names must be unique"


def test_agents_relative_links_resolve():
    text = AGENTS.read_text(encoding="utf-8")
    missing: list[str] = []
    for link in re.findall(r"\]\(([^)]+)\)", text):
        if "://" in link or link.startswith("mailto:"):
            continue
        target = link.split("#", 1)[0]
        if target and not (ROOT / target).exists():
            missing.append(link)
    assert not missing, f"broken AGENTS.md links: {missing}"


def test_agents_stays_a_routing_index():
    """AGENTS.md は入口とハードルールに保つ（詳細は README / SKILL / docs へ）。"""
    text = AGENTS.read_text(encoding="utf-8")
    assert len(text.splitlines()) <= 120, "AGENTS.md is growing; move details to docs/skills"
    assert len(text) <= 12_000, "AGENTS.md is growing; move details to docs/skills"


def _strip_inline_code(text: str) -> str:
    return re.sub(r"(`+)(.*?)\1", "", text, flags=re.DOTALL)


def _strip_inline_markdown(text: str) -> str:
    code_spans: list[str] = []

    def stash(match: re.Match[str]) -> str:
        code_spans.append(match.group(2))
        return f"\x00{len(code_spans) - 1}\x00"

    text = re.sub(r"(`+)(.*?)\1", stash, text, flags=re.DOTALL)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"<(https?://[^>\s]+|mailto:[^>\s]+)>", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    for pattern in (
        r"\*\*(.+?)\*\*",
        r"(?<!\w)__(.+?)__(?!\w)",
        r"~~(.+?)~~",
        r"\*(.+?)\*",
        r"(?<!\w)_(.+?)_(?!\w)",
    ):
        text = re.sub(pattern, r"\1", text)

    def restore(match: re.Match[str]) -> str:
        return code_spans[int(match.group(1))]

    return re.sub(r"\x00(\d+)\x00", restore, text)


def _github_heading_slug(text: str) -> str:
    lowered = _strip_inline_markdown(text).strip().lower()
    chars: list[str] = []
    for ch in lowered:
        if ch.isspace():
            chars.append("-")
        elif ch in ("-", "_") or unicodedata.category(ch)[0] in ("L", "N", "M"):
            chars.append(ch)
    return "".join(chars)


def _strip_code_fences(text: str) -> str:
    lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in text.splitlines():
        stripped = line.lstrip()
        if fence_char is None:
            match = re.match(r"(`{3,}|~{3,})", stripped)
            if match:
                fence_char = match.group(1)[0]
                fence_len = len(match.group(1))
                continue
            lines.append(line)
        else:
            match = re.match(r"(`{3,}|~{3,})\s*$", stripped)
            if (
                match
                and match.group(1)[0] == fence_char
                and len(match.group(1)) >= fence_len
            ):
                fence_char = None
                fence_len = 0
    return "\n".join(lines)


def _strip_code_for_links(text: str) -> str:
    return _strip_inline_code(_strip_code_fences(text))


def _collect_markdown_anchors(path: Path) -> set[str]:
    text = _strip_code_fences(path.read_text(encoding="utf-8"))
    id_text = _strip_inline_code(text)
    explicit_ids = set(
        re.findall(r"(?<![\w-])id\s*=\s*[\"']([^\"']+)[\"']", id_text)
    )
    heading_slugs: set[str] = set()
    for line in text.splitlines():
        match = re.match(r"^#{1,6}\s+(.+?)\s*$", line)
        if not match:
            continue
        base = _github_heading_slug(match.group(1))
        slug = base
        index = 1
        while slug in heading_slugs:
            slug = f"{base}-{index}"
            index += 1
        heading_slugs.add(slug)
    return explicit_ids | heading_slugs


def test_github_heading_slug_normalizes_inline_markdown():
    text = "# <code>Code</code> &amp; **Bold** _Italic_ [Link](https://example.com) `x`"
    heading = text.removeprefix("# ")
    assert _github_heading_slug(heading) == "code--bold-italic-link-x"
    assert _github_heading_slug("`foo_bar_baz`") == "foo_bar_baz"
    assert _github_heading_slug("``foo_bar_baz``") == "foo_bar_baz"
    assert _github_heading_slug("foo_bar_baz") == "foo_bar_baz"
    assert _github_heading_slug("team_getBanners") == "team_getbanners"
    assert _github_heading_slug("<https://example.com>") == "httpsexamplecom"


def test_collect_markdown_anchors_deduplicates_rendered_headings(tmp_path):
    path = tmp_path / "doc.md"
    path.write_text(
        "# foo\n# foo-1\n# foo\n"
        "<a id='explicit'></a>\n"
        "<a id='foo'></a>\n"
        "`<a id=\"inline-id\"></a>`\n"
        "``<a id=\"double-id\"></a>``\n"
        "```\n# ignored-heading\n<a id=\"ignored-id\"></a>\n~~~\n```\n"
        "~~~\n# ignored-tilde\n~~~\n"
        '<span data-id="not-an-anchor"></span>\n',
        encoding="utf-8",
    )
    anchors = _collect_markdown_anchors(path)
    assert anchors == {"foo", "foo-1", "foo-2", "explicit"}
    assert "foo-1-1" not in anchors
    assert "ignored-heading" not in anchors
    assert "ignored-id" not in anchors
    assert "ignored-tilde" not in anchors
    assert "inline-id" not in anchors
    assert "double-id" not in anchors
    assert "not-an-anchor" not in anchors


def _markdown_anchor_links(text: str) -> list[tuple[str, str]]:
    """インライン Markdown リンク `](path#anchor)` のみを対象にする。

    参照リンク形式（`[x][ref]` + `[ref]: ...`）と生 HTML の `<a href>` は
    この簡易チェッカーの対象外。
    """
    links: list[tuple[str, str]] = []
    for target, anchor in re.findall(
        r"\]\(([^)#\s]+)#([^)\s]+)\)", _strip_code_for_links(text)
    ):
        if "://" in target or target.startswith(("/", "mailto:")):
            continue
        links.append((target, anchor))
    return links


def test_markdown_anchor_links_extracts_relative_markdown_links():
    text = "[x](#top) [y](docs/a.md#sec) [z](https://example.com/a.md#no)"
    assert _markdown_anchor_links(text) == [("docs/a.md", "sec")]
    unsupported = "[ref][r] <a href=\"docs/a.md#sec\">x</a>\n[r]: docs/a.md#sec"
    assert _markdown_anchor_links(unsupported) == []


def test_markdown_anchor_links_ignore_code_examples(tmp_path):
    path = tmp_path / "doc.md"
    path.write_text(
        "```\n[bad](#missing)\nREADME.md#missing\n<a id=\"fake\"></a>\n~~~\n```\n"
        "~~~\n[bad](#missing)\n~~~\n"
        "`[inline](#missing)`\n``README.md#missing``\n"
        "[external](https://github.com/org/repo/README.md#missing)\n",
        encoding="utf-8",
    )
    text = _strip_code_for_links(path.read_text(encoding="utf-8"))
    assert re.findall(r"\]\(#([^)]+)\)", text) == []
    assert _markdown_anchor_links(path.read_text(encoding="utf-8")) == []
    assert _collect_markdown_anchors(path) == set()


def test_markdown_anchor_links_resolve():
    """README 内・README↔docs の Markdown アンカーリンクが実在する。"""
    readme_path = ROOT / "README.md"
    readme = readme_path.read_text(encoding="utf-8")
    readme_links = _strip_code_for_links(readme)
    anchors_cache: dict[Path, set[str]] = {}

    def anchors_of(path: Path) -> set[str]:
        if path not in anchors_cache:
            anchors_cache[path] = _collect_markdown_anchors(path)
        return anchors_cache[path]

    missing: list[str] = []
    readme_anchors = anchors_of(readme_path)
    for anchor in re.findall(r"\]\(#([^)]+)\)", readme_links):
        if anchor not in readme_anchors:
            missing.append(f"README.md: {anchor}")
    readme_doc_links = _markdown_anchor_links(readme)
    assert ("docs/api/GUILD_API.md", "titan-arena-toe") in readme_doc_links
    for target, anchor in readme_doc_links:
        if not target.endswith(".md"):
            continue
        target_path = (ROOT / target).resolve()
        if not target_path.exists() or anchor not in anchors_of(target_path):
            missing.append(f"README.md -> {target}#{anchor}")
    doc_to_readme_links: list[tuple[str, str, str]] = []
    for doc in sorted((ROOT / "docs").rglob("*.md")):
        if "superpowers" in doc.relative_to(ROOT).parts:
            continue
        text = doc.read_text(encoding="utf-8")
        for target, anchor in _markdown_anchor_links(text):
            if (doc.parent / target).resolve() != readme_path.resolve():
                continue
            doc_to_readme_links.append((str(doc.relative_to(ROOT)), target, anchor))
            if anchor not in readme_anchors:
                missing.append(f"{doc.relative_to(ROOT)}: {anchor}")
    assert any(
        anchor == "戦闘ログコーパスbattle" for _, _, anchor in doc_to_readme_links
    )
    assert not missing, f"missing markdown anchors: {missing}"
