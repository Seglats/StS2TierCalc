#!/usr/bin/env python3
"""
codexTiers server step (WIP): enemy info for the mod's in-combat "enemy info" panel.

Reads the Slay the Spire 2 enemy pages of the Slay the Spire Wiki (https://slaythespire.wiki.gg,
content CC BY-SA 4.0, credited in the mod) through the MediaWiki API: one request to list the pages
that use {{Enemy Infobox}}, then the page sources 50 at a time. Pages are cached in
server/.cache/wiki for WIKI_MAX_AGE, so a normal build makes no requests at all.

Each enemy gets: HP (normal and Ascension), its moves (intent and effect), the wiki's description of
its pattern, the page's Notes, and the turn-by-turn damage schedule where the page has one. Only
facts about how the enemy behaves: "Useful Cards", "Trivia", dialogue and so on are left out.

Values that change with Ascension are written as {asc:9|11|13} ("11, or 13 from Ascension 9"),
which the mod resolves for the run's Ascension.

    python3 server/build_enemies.py              # writes server/out/enemies.json.gz
    python3 server/build_enemies.py --refresh    # ignore the cached pages
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import build_combos

API = "https://slaythespire.wiki.gg/api.php"
PAGE_URL = "https://slaythespire.wiki.gg/wiki/"
PREFIX = "Slay the Spire 2:"
USER_AGENT = "codexTiers-server (WIP)"
HERE = Path(__file__).resolve().parent
CACHE = HERE / ".cache" / "wiki"
OUT = HERE / "out" / "enemies.json.gz"
WIKI_MAX_AGE = 2 * 24 * 3600   # same rhythm as the rest of the data

# Page-level sections that describe behaviour; everything else (Useful Cards, Trivia, ...) is left out.
PAGE_SECTIONS = ("Notes",)


# ---------------------------------------------------------------- fetching

def api(params: dict) -> dict:
    q = urllib.parse.urlencode({**params, "format": "json", "formatversion": "2"})
    req = urllib.request.Request(f"{API}?{q}", headers={"User-Agent": USER_AGENT})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.load(resp)
        except Exception as e:  # noqa: BLE001
            if attempt == 3:
                raise
            print(f"  wiki request failed ({e}); retrying", file=sys.stderr)
            time.sleep(2 ** (attempt + 1))
    raise AssertionError("unreachable")


def fetch_pages(refresh: bool) -> dict[str, str]:
    """title -> wikitext of every StS2 page that uses {{Enemy Infobox}} (cached)."""
    cache = CACHE / "pages.json"
    if not refresh and cache.exists() and time.time() - cache.stat().st_mtime < WIKI_MAX_AGE:
        return json.loads(cache.read_text(encoding="utf-8"))
    titles, cont = [], {}
    while True:
        d = api({"action": "query", "list": "embeddedin", "eititle": "Template:Enemy Infobox", "eilimit": "500", **cont})
        titles += [p["title"] for p in d["query"]["embeddedin"] if p["title"].startswith(PREFIX)]
        if "continue" not in d:
            break
        cont = d["continue"]
    pages = {}
    for i in range(0, len(titles), 50):
        d = api({"action": "query", "prop": "revisions", "rvprop": "content", "rvslots": "main",
                 "titles": "|".join(titles[i:i + 50])})
        for p in d["query"]["pages"]:
            if p.get("revisions"):
                pages[p["title"]] = p["revisions"][0]["slots"]["main"]["content"]
        time.sleep(1)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(pages), encoding="utf-8")
    print(f"  fetched {len(pages)} wiki pages")
    return pages


# ---------------------------------------------------------------- wikitext

def templates(text: str, name: str) -> list[tuple[int, int, str]]:
    """(start, end, inner text) of each {{name ...}} in text, nesting-aware."""
    out, i = [], 0
    pat = re.compile(r"\{\{\s*" + re.escape(name) + r"\s*(?=[|}\n])")
    while (m := pat.search(text, i)):
        depth, j = 0, m.start()
        while j < len(text):
            if text.startswith("{{", j):
                depth, j = depth + 1, j + 2
            elif text.startswith("}}", j):
                depth, j = depth - 1, j + 2
                if depth == 0:
                    break
            else:
                j += 1
        out.append((m.start(), j, text[m.end():j - 2]))
        i = j
    return out


def params(inner: str) -> dict[str, str]:
    """Named and positional parameters of a template body (top-level '|' only)."""
    parts, depth, cur = [], 0, ""
    i = 0
    while i < len(inner):
        if inner.startswith("{{", i) or inner.startswith("[[", i):
            depth += 1; cur += inner[i:i + 2]; i += 2; continue
        if inner.startswith("}}", i) or inner.startswith("]]", i):
            depth -= 1; cur += inner[i:i + 2]; i += 2; continue
        if inner[i] == "|" and depth == 0:
            parts.append(cur); cur = ""; i += 1; continue
        cur += inner[i]; i += 1
    parts.append(cur)
    out, n = {}, 0
    for p in parts[1:] if parts and not parts[0].strip() else parts:
        k, eq, v = p.partition("=")
        if eq and re.fullmatch(r"\s*[\w ]+\s*", k) and "{{" not in k:
            out[k.strip()] = v.strip()
        else:
            n += 1
            out[str(n)] = p.strip()
    return out


ASC = r"\{\{\s*Asc2?\s*\|\s*(\d+)\s*\|([^{}|]*)(?:\|[^{}]*)?\}\}"


def render(text: str) -> str:
    """Wikitext -> plain text with {asc:N|normal|ascension} tokens."""
    t = text
    t = re.sub(r"<!--.*?-->", "", t, flags=re.S)
    # (11;{{Asc2|9|13}})  and  7 ({{Asc2|9|8}})
    t = re.sub(r"\(\s*([^;()]*?)\s*;\s*" + ASC + r"\s*\)", lambda m: f"{{asc:{m[2]}|{m[1]}|{m[3].strip()}}}", t)
    t = re.sub(r"(\S+)\s*\(\s*" + ASC + r"\s*\)", lambda m: f"{{asc:{m[2]}|{m[1]}|{m[3].strip()}}}", t)
    t = re.sub(r"\{\{\s*Asc2?\s*\|\s*(\d+)\s*\|\s*Ascension\s*\}\}", r"Ascension \1", t)
    t = re.sub(r"\{\{\s*Asc2?\s*\|\s*(\d+)\s*\}\}", r"A\1", t)
    # other templates: innermost first, shown as their last non-empty positional parameter
    drop = {"Clear", "Bestiary", "Beta content", "Beta Only", "TOC limit", "Frame"}
    for _ in range(10):
        new = re.sub(r"\{\{([^{}]*)\}\}", lambda m: _template_text(m[1], drop), t)
        if new == t:
            break
        t = new
    t = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", t)          # [[a|b]] -> b
    t = re.sub(r"\[https?://\S+\s+([^\]]*)\]", r"\1", t)               # [url text] -> text
    t = t.replace("'''", "").replace("''", "")
    t = re.sub(r"<br\s*/?>", "\n", t)
    t = re.sub(r"</?[a-zA-Z][^>]*>", "", t)
    lines, n = [], 0
    for line in t.splitlines():
        s = line.strip()
        if s.startswith("#"):
            n += 1; s = f"{n}. " + s.lstrip("#").strip()
        else:
            n = 0
            if s.startswith("*"):
                s = "• " + s.lstrip("*").strip()
        lines.append(s)
    t = "\n".join(lines)
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    t = re.sub(r"\s+\.", ".", t)
    return t


def _template_text(body: str, drop: set[str]) -> str:
    name, _, rest = body.partition("|")
    if name.strip() in drop:
        return ""
    if not rest:
        return name.strip() if name.strip() not in drop else ""
    p = params("|" + rest)
    positional = [v for k, v in sorted(((k, v) for k, v in p.items() if k.isdigit()), key=lambda kv: int(kv[0])) if v]
    return positional[-1] if positional else ""


# ---------------------------------------------------------------- pages -> enemies

def heading_spans(text: str) -> list[tuple[int, int, str]]:
    return [(m.start(), len(m[1]), m[2].strip()) for m in re.finditer(r"^(=+)\s*(.*?)\s*=+\s*$", text, flags=re.M)]


def section(text: str, title: str) -> str | None:
    """Body of the first section with this title (until a heading of the same or higher level)."""
    hs = heading_spans(text)
    for i, (pos, level, name) in enumerate(hs):
        if name == title:
            start = text.index("\n", pos) + 1 if "\n" in text[pos:] else len(text)
            end = next((p for p, l, _ in hs[i + 1:] if l <= level), len(text))
            return text[start:end]
    return None


def damage_schedule(text: str) -> list[str]:
    """'Damage Schedule' wikitable -> lines like 'Turn 1: {asc:9|11|13}'.

    Layout: a header row '! Turn !! default !! {{Asc2|9}} + !!', then per turn '! scope="row" | 1'
    followed by '| normal || ascension' and '| other (block etc.)' lines."""
    body = section(text, "Damage Schedule")
    if not body or "{|" not in body:
        return []
    threshold, lines = None, []
    for row in body.split("|-")[1:]:
        row = row.split("|}")[0].strip()
        if not row:
            continue
        rows = row.splitlines()
        if "!!" in rows[0]:  # header
            m = re.search(r"Asc2?\s*\|\s*(\d+)", rows[0])
            threshold = m[1] if m else None
            continue
        turn = render(rows[0].lstrip("!").split("|")[-1])
        cells = [render(c) for line in rows[1:] if line.startswith("|") for c in line[1:].split("||")]
        cells += [""] * (3 - len(cells))
        normal, asc, extra = cells[0], cells[1], ", ".join(c for c in cells[2:] if c)
        parts = []
        if normal or asc:
            parts.append(f"{{asc:{threshold}|{normal}|{asc}}}" if threshold and asc and asc != normal else normal or asc)
        if extra:
            parts.append(extra)
        lines.append(f"Turn {turn}: " + ", ".join(parts))
    return lines


def parse_page(title: str, text: str, by_name: dict[str, str]) -> dict[str, dict]:
    codes = re.findall(r"CODEname\s*=\s*([A-Z0-9_]+)", text)
    boxes = templates(text, "Enemy Infobox")
    notes = section(text, "Notes")
    schedule = damage_schedule(text) if len(boxes) == 1 else []
    out = {}
    for i, (start, end, inner) in enumerate(boxes):
        info = params(inner)
        name = render(info.get("Name", "")) or title.removeprefix(PREFIX)
        monster = by_name.get(name.lower())
        if monster is None and len(codes) == len(boxes):
            monster = codes[i]
        if monster is None and len(boxes) == 1 and codes:
            monster = codes[0]
        if monster is None:
            continue
        # this enemy's part of the page: up to the next infobox or the next top-level section
        next_box = boxes[i + 1][0] if i + 1 < len(boxes) else len(text)
        block_end = min([next_box] + [p for p, l, n in heading_spans(text) if p > end and l == 2 and n != "Pattern"])
        block = text[end:block_end]
        moves = []
        for _, _, row in templates(block, "Intents Table/row"):
            r = params(row)
            moves.append({"name": render(r.get("Name", "")), "intent": re.sub(r"(?<=[A-Za-z])\d+", "", render(r.get("Intent", ""))),  # Attack3 -> Attack (icon size)
                          "effect": render(r.get("Effect", ""))})
        tables_end = templates(block, "Intents Table/end")
        pattern = ""
        if tables_end:
            after = block[tables_end[-1][1]:]
            nxt = re.search(r"^=+", after, flags=re.M)
            pattern = render(after[:nxt.start()] if nxt else after)
        hp, asc_hp = render(info.get("HP", "")), render(info.get("AscHP", ""))
        anchor = info.get("Link", "")
        out[monster] = {
            "name": name, "hp": hp, "asc_hp": asc_hp, "moves": moves, "pattern": pattern,
            "notes": render(notes) if notes else "", "schedule": schedule,
            "page": PAGE_URL + urllib.parse.quote((anchor or title).replace(" ", "_"), safe=":#_"),
        }
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", default="v0.115.0", help="game version whose monster catalog maps names to ids")
    ap.add_argument("--refresh", action="store_true", help="re-download the wiki pages")
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args()

    pages = fetch_pages(args.refresh)
    monsters = build_combos.fetch_catalog(args.version, "monsters")
    by_name = {m["name"].lower(): m["id"] for m in monsters if m.get("name")}
    enemies: dict[str, dict] = {}
    for title, text in sorted(pages.items()):
        enemies.update(parse_page(title, text, by_name))
    missing = sorted({m["id"] for m in monsters} - set(enemies))
    result = {
        "schema": 1, "status": "wip",
        "source": "Slay the Spire Wiki (slaythespire.wiki.gg)", "license": "CC BY-SA 4.0",
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime((CACHE / "pages.json").stat().st_mtime)),
        "enemies": enemies,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(args.out, "wt", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
    print(f"wrote {args.out} ({len(enemies)} enemies from {len(pages)} wiki pages; "
          f"{len(missing)} game monsters without a page: {', '.join(missing)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
