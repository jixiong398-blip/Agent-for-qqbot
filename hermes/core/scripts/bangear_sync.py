#!/usr/bin/env python3
"""
bangear.com → Markdown 知识库同步脚本

Bangear 是 BanG Dream! 声优现场器材图录（乐队 → 成员 → 现场照片 + 器材表）。
站点是静态 HTML，无 sitemap，入口页列出全部乐队。

用法：
    python3 bangear_sync.py --root <知识和缓存输出目录> [--mirror <另一个输出目录>] [--only slug,slug]

输出（每个 root 相同）：
    bands/<slug>.md        每个乐队一页：成员、角色/位置、现场照片出处、器材表
    index.md               乐队索引
    _sync.json             抓取时间与内容哈希，供下次比对
可在主目录提供 _aliases.json（原名到常用译名的映射），译名只用于辅助检索。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

BASE = "https://bangear.com"
UA = "SoyoLocalKnowledge/1.0 (personal, non-commercial knowledge note)"
DELAY = 0.6
TIMEOUT = 20.0
MAX_BYTES = 4 * 1024 * 1024

# 站点搜索表单里的占位文案，不是内容
NOISE = {"没有找到匹配记录", "成员索引", "查找器材", "成员与现场器材"}


def fetch(client: httpx.Client, url: str) -> str:
    last = None
    for attempt in range(3):
        try:
            response = client.get(url)
            response.raise_for_status()
            if len(response.content) > MAX_BYTES:
                raise ValueError("response_too_large")
            return response.text
        except (httpx.HTTPError, ValueError) as error:  # noqa: PERF203
            last = error
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"fetch failed: {url}: {type(last).__name__}")


def clean(text: str) -> str:
    text = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def cell_md(cell) -> str:
    """表格单元转 Markdown：纯文本，额外补上其中的链接，转义竖线。"""
    text = clean(cell.get_text(" ", strip=True)).replace("\u2197", "").strip()
    links = []
    for anchor in cell.find_all("a"):
        href = (anchor.get("href") or "").strip()
        label = clean(anchor.get_text(" ", strip=True)).replace("\u2197", "").strip()
        if href:
            links.append(f"[{label or '来源'}]({href})")
    if links:
        text = f"{text} {' '.join(dict.fromkeys(links))}".strip()
    return text.replace("|", "\\|")


def reference_md(cell) -> str:
    """参考列由若干条 observation 组成：场次/日期 + 出处链接（stagegear、推特、访谈）。"""
    observations = []
    for entry in cell.select("li.gear-observation"):
        period = entry.select_one(".observation-period")
        period_text = clean(period.get_text(" ", strip=True)) if period else ""
        links = []
        for anchor in entry.select(".source-link"):
            href = (anchor.get("href") or "").strip()
            label = clean(anchor.get_text(" ", strip=True)).replace("\u2197", "").strip()
            if href:
                links.append(f"[{label or '来源'}]({href})")
        parts = [part for part in (period_text, " ".join(dict.fromkeys(links))) if part]
        if parts:
            observations.append(" · ".join(parts))
    if observations:
        return "；".join(dict.fromkeys(observations)).replace("|", "\\|")
    return cell_md(cell)


def band_name(soup: BeautifulSoup, slug: str) -> str:
    for heading in soup.find_all("h1"):
        value = clean(heading.get_text(" ", strip=True))
        if value and value not in NOISE:
            return value
    title = soup.find("title")
    if title:
        value = re.sub(r"\s*·\s*Bangear\s*$", "", clean(title.get_text(" ", strip=True)))
        if value:
            return value
    return slug


def sections(soup: BeautifulSoup) -> list[tuple[str, str]]:
    """band-notes：乐队页面的整体说明（如果有）。"""
    notes = []
    for block in soup.select(".band-notes"):
        text = clean(block.get_text(" ", strip=True))
        if text:
            notes.append(("乐队说明", text))
    return notes


def parse_member(detail) -> dict:
    name = clean(detail.get("data-name") or "")
    if not name:
        heading = detail.find("h3")
        name = clean(heading.get_text(" ", strip=True)) if heading else ""
    roles = [clean(p.get_text(" ", strip=True)) for p in detail.select(".member-notes p")]
    roles = [r for r in roles if r]
    instrument_heading = detail.select_one("h4[id$='-instrument-title']")
    main_gear = clean(instrument_heading.get_text(" ", strip=True)) if instrument_heading else ""

    photos = []
    for figure in detail.select("figure.photo"):
        caption = figure.select_one("figcaption")
        if not caption:
            continue
        strong = caption.select_one("strong")
        date = caption.select_one("time")
        credits = caption.select_one(".photo-credits")
        links = []
        for anchor in caption.select(".source-link"):
            label = clean(anchor.get_text(" ", strip=True)).replace("\u2197", "").strip()
            href = (anchor.get("href") or "").strip()
            if href:
                links.append(f"[{label or '来源'}]({href})")
        photos.append({
            "caption": clean(strong.get_text(" ", strip=True)) if strong else "",
            "date": (date.get("datetime") or clean(date.get_text(" ", strip=True))) if date else "",
            "credits": clean(credits.get_text(" ", strip=True)) if credits else "",
            "links": links,
        })

    gear = []
    table = detail.find("table")
    if table:
        for row in table.find_all("tr"):
            cells = row.find_all(["td", "th"])
            if not cells or cells[0].name == "th":
                continue
            values = [cell_md(cell) for cell in cells]
            reference = reference_md(cells[2]) if len(cells) > 2 else ""
            if len(values) >= 2 and values[1]:
                gear.append({"category": values[0], "model": values[1], "reference": reference})
    return {"name": name, "roles": roles, "main_gear": main_gear, "photos": photos, "gear": gear}


def render(band: str, url: str, members: list[dict], notes: list[tuple[str, str]], aliases=None) -> str:
    gear_total = sum(len(m["gear"]) for m in members)
    lines = [
        "---",
        "source: bangear.com",
        f"url: {url}",
        f"band: {band}",
        f"synced_at: {datetime.now(timezone.utc).isoformat(timespec='seconds')}",
        f"members: {len(members)}",
        f"gear_entries: {gear_total}",
        "note: Bangear 是粉丝整理的现场器材图录；参考栏为 — 表示本站未列单项出处。",
        "---",
        "",
        f"# {band} · 现场器材",
        "",
        f"> 来源：[Bangear · {band}]({url})（BanG Dream! 声优现场器材图录）。"
        "以下按成员整理现场照片出处与器材清单，供查询型号、品牌和场次使用。",
        "",
    ]
    for title, text in notes:
        lines.extend([f"**{title}**：{text}", ""])

    lines.extend(["## 成员速览", "", "| 成员 | 角色 / 位置 | 展示型号 | 器材条目 |", "| --- | --- | --- | --- |"])
    for member in members:
        role = " / ".join(member["roles"]) or "—"
        gear = member["main_gear"] or "—"
        lines.append(f"| {member['name']} | {role} | {gear} | {len(member['gear'])} |")
    lines.append("")

    for member in members:
        lines.extend([f"## {member['name']}", ""])
        if member["roles"]:
            lines.extend(["**角色 / 位置**：" + " · ".join(member["roles"]), ""])
        names = [member['name'], *(part.strip() for role in member['roles'] for part in role.split('/'))]
        alt = [aliases[name] for name in names if aliases and name in aliases]
        if alt:
            lines.extend(["**检索别名**：" + " · ".join(alt), ""])
        if member['main_gear']:
            lines.extend(["**展示型号**：" + member['main_gear'], ""])
        if member["photos"]:
            lines.extend(["### 现场照片", ""])
            for photo in member["photos"]:
                bits = []
                if photo["date"]:
                    bits.append(photo["date"])
                if photo["credits"]:
                    bits.append(photo["credits"])
                if photo["links"]:
                    bits.append(" · ".join(photo["links"]))
                caption = photo["caption"] or member["name"]
                detail = " · ".join(bits)
                lines.append(f"- {caption}" + (f" — {detail}" if detail else ""))
            lines.append("")
        if member["gear"]:
            lines.extend(["### 器材", "", "| 类别 | 品牌与型号 | 参考 |", "| --- | --- | --- |"])
            for item in member["gear"]:
                lines.append(f"| {item['category']} | {item['model']} | {item['reference'] or '—'} |")
            lines.append("")
        else:
            lines.extend(["### 器材", "", "（本站尚未收录该成员的器材记录）", ""])
    return "\n".join(lines).rstrip() + "\n"


def discover(client: httpx.Client) -> list[str]:
    soup = BeautifulSoup(fetch(client, BASE + "/"), "html.parser")
    slugs = []
    for anchor in soup.select("a[href*='bands/']"):
        href = anchor.get("href") or ""
        match = re.match(r"^(?:\.\./)*(?:bands)/([^/#?]+)/?", href) or re.match(r"^/bands/([^/#?]+)/?", href)
        if match:
            slug = match.group(1).strip()
            if slug and slug not in slugs:
                slugs.append(slug)
    return slugs


def write(path: Path, text: str) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('linked output')
    if path.is_file() and path.read_text(encoding='utf-8') == text:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    with temporary.open('x', encoding='utf-8', newline='\n') as stream:
        stream.write(text)
    os.replace(temporary, path)


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync bangear.com band gear pages into a Markdown vault")
    parser.add_argument("--root", required=True, help="knowledge vault root (Markdown output)")
    parser.add_argument("--mirror", action="append", default=[], help="extra vault root to mirror into")
    parser.add_argument("--only", default="", help="comma separated band slugs")
    parser.add_argument("--delay", type=float, default=DELAY)
    args = parser.parse_args()

    targets = [Path(os.path.expanduser(args.root))] + [Path(os.path.expanduser(p)) for p in args.mirror]
    for target in targets:
        if not target.is_absolute() or target.is_symlink() or (target / 'bands').is_symlink():
            raise SystemExit("root must be absolute and not linked")
        target.mkdir(parents=True, exist_ok=True)

    alias_path = targets[0] / '_aliases.json'
    aliases = json.loads(alias_path.read_text(encoding='utf-8')) if alias_path.is_file() else {}
    if not isinstance(aliases, dict) or not all(isinstance(v, str) for v in aliases.values()):
        raise ValueError('invalid alias map')
    headers = {"User-Agent": UA, "Accept": "text/html"}
    synced, failed = [], []
    with httpx.Client(headers=headers, timeout=TIMEOUT, follow_redirects=True, trust_env=False) as client:
        slugs = list(dict.fromkeys(s.strip() for s in args.only.split(',') if s.strip())) if args.only else discover(client)
        if not slugs or not all(re.fullmatch(r'[a-z0-9-]{1,80}', s) for s in slugs):
            raise SystemExit("missing or invalid band slug")
        print(f"bands: {len(slugs)}", flush=True)
        for index, slug in enumerate(slugs, 1):
            url = f"{BASE}/bands/{slug}/"
            try:
                soup = BeautifulSoup(fetch(client, url), "html.parser")
                members = [parse_member(detail) for detail in soup.select("details.member")]
                if not members:
                    raise ValueError("no_members")
                band = band_name(soup, slug)
                text = render(band, url, members, sections(soup), aliases)
                # synced_at is the last content update, not the last check.
                previous = targets[0] / 'bands' / f'{slug}.md'
                if previous.is_file() and not previous.is_symlink():
                    old = previous.read_text(encoding='utf-8')
                    if re.sub(r'(?m)^synced_at: .*$', '', old, count=1) == re.sub(r'(?m)^synced_at: .*$', '', text, count=1):
                        text = old
                gear_total = sum(len(m["gear"]) for m in members)
                for target in targets:
                    write(target / "bands" / f"{slug}.md", text)
                synced.append({
                    "slug": slug, "band": band, "members": len(members), "gear_entries": gear_total,
                    "url": url, "sha256": hashlib.sha256(text.encode()).hexdigest(),
                })
                print(f"  ✓ {index:2d}/{len(slugs)} {slug:18s} {len(members)} 成员 / {gear_total} 器材", flush=True)
                if index < len(slugs):
                    time.sleep(max(0.0, args.delay))
            except Exception as error:
                failed.append({"slug": slug, "error": f"{type(error).__name__}: {error}"})
                print(f"  ✗ {index:2d}/{len(slugs)} {slug}: {type(error).__name__}", flush=True)

    # A partial refresh may touch only one band. Inventory each vault separately
    # so a new mirror never advertises pages present only in the original.
    generated = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for target in targets:
        inventory = {}
        manifest = target / '_sync.json'
        if manifest.is_file():
            for row in json.loads(manifest.read_text(encoding='utf-8'))['bands']:
                slug = row['slug']
                if re.fullmatch(r'[a-z0-9-]{1,80}', slug) and (target / 'bands' / f'{slug}.md').is_file():
                    inventory[slug] = row
        inventory.update((row['slug'], row) for row in synced)
        write_index(target, list(inventory.values()), failed, generated)
    if failed:
        print(f"failed: {len(failed)}", file=sys.stderr)
        return 1
    return 0


def write_index(target: Path, synced: list[dict], failed: list[dict], generated: str) -> None:
    total_gear = sum(row["gear_entries"] for row in synced)
    index_lines = [
        "---",
        "source: bangear.com",
        "url: https://bangear.com/",
        f"synced_at: {generated}",
        f"bands: {len(synced)}",
        f"gear_entries: {total_gear}",
        "note: Bangear 是粉丝整理的 BanG Dream! 声优现场器材图录，非官方资料。",
        "---",
        "",
        "# Bangear · 声优现场器材总索引",
        "",
        "BanG Dream! 各乐队声优的现场使用器材（吉他、贝斯、效果器、音箱、鼓、键盘与配件），"
        "按乐队和成员归档。参考栏保留已知场次和出处；— 表示本站未列出该项参考。",
        "",
        "| 乐队 | 成员 | 器材条目 | 资料页 |",
        "| --- | --- | --- | --- |",
    ]
    for row in sorted(synced, key=lambda r: (-r["gear_entries"], r["band"])):
        index_lines.append(f"| {row['band']} | {row['members']} | {row['gear_entries']} | [bands/{row['slug']}.md](bands/{row['slug']}.md) |")
    index_lines.append("")
    index_text = "\n".join(index_lines)
    manifest = json.dumps({"generated_at": generated, "source": BASE, "bands": synced, "failed": failed},
                          ensure_ascii=False, indent=2)
    write(target / "index.md", index_text)
    write(target / "_sync.json", manifest)
    print(f"→ {target}: {len(synced)} bands, {total_gear} gear entries")


if __name__ == "__main__":
    raise SystemExit(main())
