#!/usr/bin/env python3
"""轻量检查 Markdown 文件中的本地相对链接是否存在。

用法：
  check-links.py <file.md | dir> [...]
"""

import os
import re
import sys
from pathlib import Path
from urllib.parse import unquote

FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
INLINE_CODE_RE = re.compile(r"`[^`]*`")
# 匹配 [text](target) 和 ![alt](target)，允许尖括号包裹 <path>
LINK_RE = re.compile(r"!?\[[^\]]*\]\(\s*(<[^>]+>|[^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\s*\)")
SKIP_PREFIXES = ("http://", "https://", "mailto:", "tel:", "data:", "file://", "obsidian://")


def iter_md_files(paths: list[str]) -> list[Path]:
    result: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_file():
            result.append(p)
        elif p.is_dir():
            result.extend(sorted(f for f in p.rglob("*.md") if f.is_file()))
        else:
            print(f"check-links: path not found: {raw}", file=sys.stderr)
            sys.exit(2)
    return result


def normalize_target(raw: str) -> str | None:
    target = raw.strip()
    if target.startswith("<") and target.endswith(">"):
        target = target[1:-1].strip()
    if not target or target.startswith("#"):
        return None
    lower = target.lower()
    if lower.startswith(SKIP_PREFIXES):
        return None
    # 剥离 query 与 anchor
    target = target.split("#", 1)[0].split("?", 1)[0]
    if not target:
        return None
    return unquote(target)


def check_file(path: Path) -> tuple[int, list[tuple[int, str]]]:
    checked = 0
    broken: list[tuple[int, str]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    base = path.parent

    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return 0, [(0, f"<read error: {exc}>")]

    for lineno, line in enumerate(text.splitlines(), 1):
        fm = FENCE_RE.match(line)
        if fm:
            marker = fm.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
            continue
        if in_fence:
            continue

        cleaned = INLINE_CODE_RE.sub("", line)
        for m in LINK_RE.finditer(cleaned):
            raw_target = m.group(1)
            target = normalize_target(raw_target)
            if target is None:
                continue
            checked += 1
            resolved = Path(target) if os.path.isabs(target) else (base / target)
            if not resolved.exists():
                broken.append((lineno, raw_target))

    return checked, broken


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print("usage: check-links.py <file.md | dir> [...]", file=sys.stderr)
        return 0 if argv else 2

    files = iter_md_files(argv)
    total_links = 0
    total_broken = 0

    for f in files:
        checked, broken = check_file(f)
        total_links += checked
        for lineno, target in broken:
            total_broken += 1
            print(f"{f}:{lineno}: broken link -> {target}")

    print(f"checked {len(files)} file(s), {total_links} local link(s), {total_broken} broken")
    return 1 if total_broken else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
