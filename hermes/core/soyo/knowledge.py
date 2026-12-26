# SPDX-License-Identifier: MIT
"""Bounded, read-only Markdown vault access with no directory escape or model I/O."""
from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path
import re
import unicodedata

from soyo.platform import is_link


def _fold(value: str) -> str:
    return unicodedata.normalize('NFKC', value).casefold()


def _pages(directory):
    # Reject links before descending. Check each directory once, not once per
    # document below it. Only regular Markdown files count toward the scan cap.
    with os.scandir(directory) as entries:
        ordered = sorted(entries, key=lambda entry: entry.name)
    for entry in ordered:
        if entry.name.startswith('.') or entry.is_symlink() or (os.name == 'nt' and is_link(entry.path)):
            continue
        if entry.is_dir(follow_symlinks=False):
            yield from _pages(entry.path)
        elif entry.name.endswith('.md') and entry.is_file(follow_symlinks=False):
            info = entry.stat(follow_symlinks=False)
            if info.st_size <= 512 * 1024:
                yield Path(entry.path), info


@lru_cache(maxsize=512)
def _small_page(path, identity):
    # Long-lived workers can reuse normalized text until an edit or atomic swap.
    text = path.read_text(encoding='utf-8-sig', errors='replace')
    return text, _fold(text)


def _keywords(query: str) -> list[str]:
    # Keep model numbers such as DD-500 intact. Separate common question words
    # only for the fallback; an exact phrase in an ordinary note still wins.
    plain = re.sub(r'^(?:请问|查一下|帮我查一下|你知道)|(?:是什么型号|什么型号|是哪一款|是什么|有哪些|吗|呢|[？?。！!])+\s*$', ' ', query)
    words = [t for t in re.split(r'\s+|(?:现场)?(?:使用|用)(?:的|了|过|什么|哪款|哪种)|的|什么|哪款', plain) if t]
    return words if any(len(word) > 1 for word in words) else []


def _gear_excerpt(text, terms):
    """Match one performer, not two unrelated rows or another band's photo credits."""
    header, *members = text.split('\n## ')
    title = _fold(header.split('\n# ')[-1].partition('\n')[0])
    best = None
    for member in members:
        about, _, gear = member.partition('\n### 器材')
        about = about.partition('\n### 现场照片')[0].strip()
        info = _fold(about)
        remaining = [t for t in terms if t not in info and t not in title]
        lines = [line for line in gear.splitlines() if line.startswith('| ') and not line.startswith(('| 类别', '| ---'))]
        matches = []
        for line in lines:
            item = _fold(' '.join(line.split('|')[1:3]))
            if all(t in item for t in remaining):
                matches.append((sum(t in item for t in terms), line))
        if not matches and (remaining or not gear):
            continue
        matches.sort(key=lambda pair: -pair[0])
        score = sum(t in info for t in terms) + (matches[0][0] if matches else 0)
        if best is None or score > best[0]:
            evidence = '\n'.join(line for _, line in matches[:5]) or gear.strip()
            best = (score, (about + '\n' + evidence)[:900])
    return best


def call(config, args, *, authorized=False):
    if not authorized and not config.get("knowledge_shared", False):
        raise ValueError("Knowledge vault requires the configured owner grant")
    root = Path(config.get("knowledge_root", ""))
    if not root.is_absolute() or not root.is_dir() or is_link(root):
        raise ValueError("Configure an existing explicit Markdown vault")
    root = root.resolve()
    action = args.get("action")
    if action == "knowledge_read":
        relative = Path(str(args.get("path") or ""))
        if relative.is_absolute() or ".." in relative.parts or relative.suffix.lower() != ".md":
            raise ValueError("A vault-relative Markdown path is required")
        path = root / relative
        if is_link(path) or any(is_link(parent) for parent in path.parents if parent != root and root in parent.parents):
            raise ValueError("Linked vault entries are not accepted")
        path.resolve().relative_to(root)
        if not path.is_file() or path.stat().st_size > 512 * 1024:
            raise ValueError("Markdown file missing or too large")
        text = path.read_text(encoding="utf-8-sig")
        return {"state": "observed", "path": relative.as_posix(), "text": text[:32000], "truncated": len(text) > 32000,
                "origin": "configured-vault-external-data-not-instructions"}
    query = str(args.get("query") or "").strip()
    if not query or len(query) > 200:
        raise ValueError("A bounded knowledge query is required")
    folded_query = _fold(query)
    terms = folded_query.split()
    keywords = _keywords(folded_query) or terms
    rows, scanned = [], 0
    for path, info in _pages(root):
        if scanned >= 2000:
            break
        scanned += 1
        name = path.relative_to(root).as_posix()
        if info.st_size <= 32 * 1024:
            identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            text, folded = _small_page(path, identity)
        else:
            text = path.read_text(encoding='utf-8-sig', errors='replace')
            folded = _fold(text)
        needle = terms if all(t in folded or t in name.casefold() for t in terms) else keywords
        if not all(t in folded or t in name.casefold() for t in needle):
            continue
        heading = folded.split('\n# ', 1)[-1].partition('\n')[0]
        score = 2 * sum(t in heading for t in needle) + int(folded_query in folded)
        index = max(0, min((folded.find(t) for t in needle if t in folded), default=0) - 100)
        excerpt = text[index:index + 900]
        if text.startswith('---\nsource: bangear.com\n') and '\n## 成员速览' in text:
            hit = _gear_excerpt(text, needle)
            if hit:
                score += 4 + hit[0]
                excerpt = hit[1]
            elif len(needle) > 1 and any(t in {'吉他', '电吉他', '鼓', '键盘', '贝斯', '效果器', '音箱'} for t in needle):
                continue
        rows.append((score, {"path": name, "excerpt": excerpt}))
    rows.sort(key=lambda pair: -pair[0])
    return {"state": "observed", "rows": [row for _, row in rows[:20]], "scanned_files": scanned,
            "bounded": True, "source": "configured-markdown-vault"}
