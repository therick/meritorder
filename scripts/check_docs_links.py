"""Check the links between the docs: every relative link points at a file that exists, and every #anchor at a heading.

    uv run python scripts/check_docs_links.py            # all docs; exit 1 on a broken link
    uv run python scripts/check_docs_links.py docs/guides/gpus.md README.md

Checks the Markdown files under docs/ and the top-level README, ROADMAP, CHANGELOG, CONTRIBUTING and SECURITY.
Anchors are GitHub's heading slugs (lowercase, punctuation dropped, spaces to dashes, -1/-2 for repeats), plus any
explicit <a id="..."> or <a name="...">. Links inside fenced code are skipped. External links (http, mailto) are not
fetched. Also checks that every image a doc embeds exists.
"""

from __future__ import annotations

import re
import sys
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOP = ["README.md", "ROADMAP.md", "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md"]

FENCE = re.compile(r"^(```|~~~)[^\n]*\n.*?^\1[ \t]*$", re.M | re.S)
INLINE_CODE = re.compile(r"`[^`\n]*`")
LINK = re.compile(r"!?\[(?:[^\[\]]|\[[^\]]*\])*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
HTML_SRC = re.compile(r"""<(?:img|a)\b[^>]*?\b(?:src|href)=["']([^"']+)["']""", re.I)
HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$", re.M)
EXPLICIT = re.compile(r"""<a\s+[^>]*(?:id|name)=["']([^"']+)["']""", re.I)


def doc_files() -> list[Path]:
    files = sorted((ROOT / "docs").rglob("*.md"))
    files += [ROOT / f for f in TOP if (ROOT / f).exists()]
    return [f for f in files if "node_modules" not in f.parts]


def slug(text: str) -> str:
    text = re.sub(r"<[^>]+>", "", text)                      # html tags
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)         # images
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)     # links keep their text
    text = text.replace("`", "").lower().strip()
    text = re.sub(r"[^\w\- ]", "", text)                     # GitHub keeps letters, digits, _, - and spaces
    return text.replace(" ", "-")


@cache
def anchors(path: Path) -> frozenset[str]:
    text = FENCE.sub("", path.read_text(encoding="utf-8"))
    seen: dict[str, int] = {}
    out = set(EXPLICIT.findall(text))
    for _, title in HEADING.findall(text):
        s = slug(title)
        n = seen.get(s, 0)
        out.add(s if n == 0 else f"{s}-{n}")
        seen[s] = n + 1
    return frozenset(out)


def check(path: Path) -> list[str]:
    raw = path.read_text(encoding="utf-8")
    body = INLINE_CODE.sub("", FENCE.sub(lambda m: "\n" * m.group(0).count("\n"), raw))
    errors = []
    for m in list(LINK.finditer(body)) + list(HTML_SRC.finditer(body)):
        target = m.group(1)
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I):  # http:, https:, mailto:
            continue
        line = body.count("\n", 0, m.start()) + 1
        where = f"{path.relative_to(ROOT)}:{line}"
        file_part, _, anchor = target.partition("#")
        dest = path if not file_part else (path.parent / file_part).resolve()
        if file_part and not dest.exists():
            errors.append(f"{where}: no such file: {target}")
            continue
        if anchor and dest.suffix == ".md" and anchor not in anchors(dest):
            errors.append(f"{where}: no heading #{anchor} in {dest.relative_to(ROOT)}")
    return errors


def main(argv: list[str]) -> int:
    files = [(ROOT / a).resolve() for a in argv] if argv else doc_files()
    errors = [e for f in files for e in check(f)]
    for e in errors:
        print(e)
    print(f"{len(files)} files, {len(errors)} broken link(s)", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
