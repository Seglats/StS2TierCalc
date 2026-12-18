#!/usr/bin/env python3
"""
codexTiers server: card and relic history (WIP).

Keeps our own record of how every card and relic plays in each game version, so we can tell
which ones changed between two versions without downloading and comparing catalogs each time.

    python3 server/build_history.py            # add new versions, refresh the newest one
    python3 server/build_history.py --rebuild  # start over from every version on the site

Writes (both are committed to the repo):

    server/history/items.json   for each card/relic, its values and the version they apply from
    server/history/CHANGES.md   readable list of changes per version

What is recorded (values, not field names, because Spire Codex sometimes changes how it stores a
card without the card changing):

    cards   cost, X-cost, star cost, type, target, keywords, buffs/debuffs applied with amounts,
            and every number in the shown text, base and upgraded (damage, block, hits, draw, ...)
    relics  rarity, pool, the names of the values its text uses ({StrengthPower}, {Energy}, ...)
            and every number in its shown text

Wording changes with no value change are listed in CHANGES.md under "check by hand" but do not
count as a change (Compost "enemy dies" -> "anyone dies" in v0.115.0 is one).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

SITE = "https://spire-codex.com"
USER_AGENT = "codexTiers-server (WIP)"
HERE = Path(__file__).resolve().parent
CACHE = HERE / ".cache" / "catalog"
HISTORY = HERE / "history"
ITEMS_FILE = HISTORY / "items.json"
CHANGES_FILE = HISTORY / "CHANGES.md"
SCHEMA = 1

NUMBER = re.compile(r"\d+(?:\.\d+)?")
MARKUP = re.compile(r"\[/?[^\]]*\]")


# ---------------------------------------------------------------- downloading

def http_get(path: str) -> bytes:
    req = urllib.request.Request(SITE + path, headers={"User-Agent": USER_AGENT})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read()
        except Exception as e:  # noqa: BLE001
            if attempt == 3:
                raise
            time.sleep(2 ** (attempt + 1))
            print(f"  GET {path} failed ({e}); retrying", file=sys.stderr)
    raise AssertionError("unreachable")


def fetch_catalog(version: str, entity: str, refresh: bool = False) -> list[dict]:
    """One catalog endpoint for one version, cached in .cache/catalog."""
    path = CACHE / f"{version}-{entity}.json"
    if refresh or not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(http_get(f"/api/{entity}?version={version}"))
        time.sleep(0.3)  # be polite: one request at a time, spaced out
    return json.loads(path.read_text(encoding="utf-8"))


def version_key(v: str) -> tuple:
    core, _, pre = v.lstrip("vV").partition("-")
    nums = tuple(int(p) if p.isdigit() else 0 for p in (core.split(".") + ["0", "0", "0"])[:3])
    return (*nums, "~" if not pre else pre)  # a release sorts after its own pre-releases


# ---------------------------------------------------------------- what we record

def card_values(c: dict) -> dict:
    return {
        "cost": c.get("cost"),
        "x_cost": bool(c.get("is_x_cost")),
        "star_cost": c.get("star_cost"),
        "x_star_cost": bool(c.get("is_x_star_cost")),
        "type": c.get("type"),
        "target": c.get("target"),
        "keywords": sorted(c.get("keywords_key") or []),
        "powers": sorted([p.get("power_key") or p.get("power") or "", p.get("amount")]
                         for p in c.get("powers_applied") or []),
        "numbers": NUMBER.findall(c.get("description") or ""),
        "upgraded_numbers": NUMBER.findall(c.get("upgrade_description") or ""),
    }


def relic_values(r: dict) -> dict:
    return {
        "rarity": r.get("rarity_key"),
        "pool": r.get("pool"),
        "values_used": sorted(set(re.findall(r"\{(\w+)", r.get("description_raw") or ""))),
        "numbers": NUMBER.findall(r.get("description") or ""),
    }


def plain_text(x: dict) -> str:
    """Shown text without markup or quote marks, to spot wording-only changes."""
    t = MARKUP.sub("", (x.get("description") or "") + " / " + (x.get("upgrade_description") or ""))
    return re.sub(r"\s+", " ", re.sub(r"[“”\"']", "", t)).strip().lower()


def snapshot(version: str, refresh: bool) -> dict[str, tuple[dict, str, str]]:
    """item id -> (values, plain text, display name) for one version."""
    out = {}
    for entity, prefix, values in (("cards", "CARD.", card_values), ("relics", "RELIC.", relic_values)):
        for x in fetch_catalog(version, entity, refresh):
            out[prefix + x["id"]] = (values(x), plain_text(x), x.get("name") or x["id"])
    return out


# ---------------------------------------------------------------- history

def load_history() -> dict:
    if ITEMS_FILE.exists():
        return json.loads(ITEMS_FILE.read_text(encoding="utf-8"))
    return {"schema": SCHEMA, "versions": [], "items": {}, "wording": {}}


def add_version(history: dict, version: str, snap: dict[str, tuple[dict, str, str]],
                previous: dict[str, tuple[dict, str, str]] | None) -> None:
    """Records values that differ from each item's latest entry; notes wording-only changes."""
    items = history["items"]
    wording = []
    for item, (values, text, name) in snap.items():
        entries = items.setdefault(item, [])
        if not entries or entries[-1]["values"] != values:
            entries.append({"from": version, "values": values})
        elif previous and item in previous and previous[item][1] != text:
            wording.append(item)
    for item, entries in items.items():  # removed in this version
        if item not in snap and entries and entries[-1].get("values") is not None:
            entries.append({"from": version, "values": None})
    history["names"] = {**history.get("names", {}), **{i: n for i, (_, _, n) in snap.items()}}
    history["wording"][version] = sorted(wording)
    history["versions"].append(version)


def drop_version(history: dict, version: str) -> None:
    """Removes one version's entries (used to re-record a version that may have changed)."""
    for item in list(history["items"]):
        history["items"][item] = [e for e in history["items"][item] if e["from"] != version]
        if not history["items"][item]:
            del history["items"][item]
    history["wording"].pop(version, None)
    history["versions"] = [v for v in history["versions"] if v != version]


def values_at(entries: list[dict], version: str) -> dict | None:
    """An item's values in a version (None if it didn't exist)."""
    current = None
    for e in entries:
        if version_key(e["from"]) <= version_key(version):
            current = e["values"]
    return current


def changed_between(history: dict, old: str, new: str) -> set[str]:
    """Items that exist in both versions but play differently. Used by build_combos.py."""
    changed = set()
    for item, entries in history["items"].items():
        a, b = values_at(entries, old), values_at(entries, new)
        if a is not None and b is not None and a != b:
            changed.add(item)
    return changed


# ---------------------------------------------------------------- nerf / buff / rework
#
# How a card changed between two versions, read from its structured values:
#
#   nerf               only worse: cost up, a value down, a bad keyword added, a part removed
#   buff               only better: the opposite
#   rework             both worse and better (Sow: cost 1 -> 2 but damage 8 -> 12)
#   changed_behavior   type or target changed, or a part removed AND a new part added
#                      (Tune lost its draw and gained the Tune power): old data never applies
#   changed            values changed but the direction can't be told (relics have no named values)
#
# "Better" depends on the value's name: most are better when higher (damage, block, amounts),
# names in WORSE_WHEN_HIGHER are better when lower.

WORSE_WHEN_HIGHER = ("loss", "cost", "lose", "selfdamage")
# Keywords that make a card worse when added / better when removed, and the reverse.
BAD_KEYWORDS = {"Exhaust", "Ethereal", "Unplayable"}
GOOD_KEYWORDS = {"Retain", "Innate", "Sly"}
# Values Spire Codex adds for its own calculations; a rename of these is not a new part.
HELPER_VALUES = {"calculatedblock", "calculateddamage", "calculatedhits"}


def _norm(name: str) -> str:
    """'StrengthPower', 'Strength', 'strength' -> 'strength'; 'hit_count'/'HitCount' -> 'hitcount'."""
    n = name.replace("_", "").lower()
    return n[:-5] if n.endswith("power") and len(n) > 5 else n


def _card_parts(c: dict) -> dict[str, float]:
    """Named values of a card: its vars, the powers it applies and its stat fields."""
    parts: dict[str, float] = {}
    for k, v in (c.get("vars") or {}).items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            parts[_norm(k)] = v
    for p in c.get("powers_applied") or []:
        if isinstance(p.get("amount"), (int, float)):
            parts[_norm(p.get("power_key") or p.get("power") or "")] = p["amount"]
    for field, name in (("damage", "damage"), ("block", "block"), ("hit_count", "hitcount"),
                        ("cards_draw", "cards"), ("energy_gain", "energy"), ("hp_loss", "hploss")):
        if isinstance(c.get(field), (int, float)):
            parts.setdefault(name, c[field])
    return {k: v for k, v in parts.items() if k not in HELPER_VALUES}


def _upgrade_parts(c: dict) -> dict[str, float]:
    out = {}
    for k, v in (c.get("upgrade") or {}).items():
        try:
            out[_norm(k)] = float(str(v).lstrip("+"))
        except ValueError:
            out[_norm(k)] = 1.0  # flags such as remove_exhaust
    return out


def _direction(name: str, old: float, new: float) -> int:
    """+1 if the change is better for the player, -1 if worse."""
    sign = -1 if any(w in name for w in WORSE_WHEN_HIGHER) else 1
    return sign if new > old else -sign


def classify_card(old: dict, new: dict) -> tuple[str, list[str]]:
    better, worse, notes = 0, 0, []
    behavior = False

    for field in ("type", "target"):
        if old.get(field) != new.get(field):
            behavior = True
            notes.append(f"{field} {old.get(field)} → {new.get(field)}")
    if bool(old.get("is_x_cost")) != bool(new.get("is_x_cost")):
        behavior = True
        notes.append("X cost changed")

    for field in ("cost", "star_cost"):
        a, b = old.get(field), new.get(field)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and a != b:
            notes.append(f"{field} {a} → {b}")
            better, worse = (better + 1, worse) if b < a else (better, worse + 1)

    ka, kb = set(old.get("keywords_key") or []), set(new.get("keywords_key") or [])
    for kw in sorted(ka ^ kb):
        added = kw in kb
        notes.append(f"{'+' if added else '-'}{kw}")
        if kw in BAD_KEYWORDS:
            better, worse = (better, worse + 1) if added else (better + 1, worse)
        elif kw in GOOD_KEYWORDS:
            better, worse = (better + 1, worse) if added else (better, worse + 1)
        else:
            behavior = True

    pa, pb = _card_parts(old), _card_parts(new)
    removed, added = set(pa) - set(pb), set(pb) - set(pa)
    # A value that only got a new name (same number) is not a new part.
    for r in list(removed):
        same = next((x for x in added if pb[x] == pa[r]), None)
        if same:
            removed.discard(r)
            added.discard(same)
    if removed and added:
        behavior = True
    for r in sorted(removed):
        worse += 1
        notes.append(f"removed {r}")
    for a in sorted(added):
        better += 1
        notes.append(f"added {a}")
    for k in sorted(set(pa) & set(pb)):
        if pa[k] != pb[k]:
            notes.append(f"{k} {pa[k]:g} → {pb[k]:g}")
            if _direction(k, pa[k], pb[k]) > 0:
                better += 1
            else:
                worse += 1

    ua, ub = _upgrade_parts(old), _upgrade_parts(new)
    for k in sorted(set(ua) | set(ub)):
        if k == "cost":
            # upgrade "cost" is the cost the upgrade sets (Yah!: cost 0), not an amount added
            if ("cost" in ua) != ("cost" in ub):
                notes.append(f"upgrade {'now' if 'cost' in ub else 'no longer'} lowers the cost")
                better, worse = (better + 1, worse) if "cost" in ub else (better, worse + 1)
            elif ua["cost"] != ub["cost"]:
                notes.append(f"upgraded cost {ua['cost']:g} → {ub['cost']:g}")
                better, worse = (better + 1, worse) if ub["cost"] < ua["cost"] else (better, worse + 1)
            continue
        if k == "removeexhaust" and "Exhaust" not in kb and k in ua and k not in ub:
            continue  # base card lost Exhaust, so the upgrade has nothing to remove: not a nerf
        a, b = ua.get(k, 0.0), ub.get(k, 0.0)
        if a != b:
            notes.append(f"upgrade {k} {a:+g} → {b:+g}")
            if _direction(k, a, b) > 0:
                better += 1
            else:
                worse += 1

    if behavior:
        return "changed_behavior", notes
    if better and worse:
        return "rework", notes
    if worse:
        return "nerf", notes
    if better:
        return "buff", notes
    return "changed", notes  # only the shown numbers moved; direction unknown


def classify_relic(old: dict, new: dict) -> tuple[str, list[str]]:
    va, vb = relic_values(old), relic_values(new)
    notes = [f"{k} {va[k]} → {vb[k]}" for k in va if va[k] != vb[k]]
    used_a, used_b = set(va["values_used"]), set(vb["values_used"])
    if (used_a - used_b) and (used_b - used_a):
        return "changed_behavior", notes
    return "changed", notes  # relics have no named values to judge better or worse


def classify_changes(old_version: str, new_version: str, history: dict) -> dict[str, dict]:
    """{item: {"kind": ..., "details": [...]}} for every item that changed between the versions."""
    out = {}
    changed = changed_between(history, old_version, new_version)
    for entity, prefix, classify in (("cards", "CARD.", classify_card), ("relics", "RELIC.", classify_relic)):
        old = {x["id"]: x for x in fetch_catalog(old_version, entity)}
        for x in fetch_catalog(new_version, entity):
            item = prefix + x["id"]
            if item in changed and x["id"] in old:
                kind, details = classify(old[x["id"]], x)
                out[item] = {"kind": kind, "details": details}
    return out


# ---------------------------------------------------------------- CHANGES.md

def describe(old: dict | None, new: dict | None) -> str:
    if old is None:
        return "added"
    if new is None:
        return "removed"
    parts = []
    for k in new:
        if old.get(k) != new.get(k):
            fmt = lambda v: ", ".join(map(str, v)) if isinstance(v, list) else str(v)  # noqa: E731
            parts.append(f"{k} {fmt(old.get(k)) or '-'} → {fmt(new.get(k)) or '-'}")
    return "; ".join(parts)


def write_changes(history: dict) -> None:
    names = history.get("names", {})
    lines = ["# Card and relic changes per version",
             "",
             "Generated by `build_history.py` from the Spire Codex catalog. **Do not edit by hand.**",
             "",
             "Counted as a change: cost, type, target, keywords, buffs/debuffs, or any number in the",
             "shown text. *Check by hand* lists wording-only changes, which are not counted.",
             ""]
    versions = history["versions"]
    for i in range(len(versions) - 1, 0, -1):
        old, new = versions[i - 1], versions[i]
        rows = []
        kinds = classify_changes(old, new, history)
        for item, entries in sorted(history["items"].items()):
            if any(e["from"] == new for e in entries):
                a, b = values_at(entries, old), values_at(entries, new)
                kind = kinds.get(item, {}).get("kind", "added" if a is None else "removed" if b is None else "")
                rows.append(f"| {names.get(item, item)} | `{item}` | {kind} | {describe(a, b)} |")
        lines += [f"## {new} (compared with {old})", ""]
        if rows:
            lines += ["| name | id | kind | change |", "|---|---|---|---|", *rows, ""]
        else:
            lines += ["No value changes.", ""]
        if history["wording"].get(new):
            lines += ["Check by hand (wording changed, values the same): "
                      + ", ".join(f"{names.get(i, i)} (`{i}`)" for i in history["wording"][new]), ""]
    first = versions[0] if versions else "-"
    lines += [f"## {first}", "", "First recorded version.", ""]
    CHANGES_FILE.write_text("\n".join(lines), encoding="utf-8")


# ---------------------------------------------------------------- main

def update(rebuild: bool = False, quiet: bool = False) -> dict:
    """Brings the history up to date with the site and returns it."""
    site_versions = sorted((v["version"] for v in json.loads(http_get("/api/versions"))), key=version_key)
    history = {"schema": SCHEMA, "versions": [], "items": {}, "wording": {}} if rebuild else load_history()

    # The newest version may be a beta that still changes: always record it again.
    newest = site_versions[-1]
    if newest in history["versions"]:
        drop_version(history, newest)

    todo = [v for v in site_versions if v not in history["versions"]]
    previous = None
    if history["versions"]:
        previous = snapshot(history["versions"][-1], refresh=False)
    for v in todo:
        if history["versions"] and version_key(v) < version_key(history["versions"][-1]):
            if not quiet:
                print(f"  skipping {v}: older than the recorded {history['versions'][-1]} (use --rebuild)")
            continue
        snap = snapshot(v, refresh=(v == newest))
        add_version(history, v, snap, previous)
        if not quiet:
            n = sum(1 for e in history["items"].values() if any(x["from"] == v for x in e))
            print(f"  {v}: {len(snap)} cards/relics, {n} new or changed")
        previous = snap

    HISTORY.mkdir(parents=True, exist_ok=True)
    ITEMS_FILE.write_text(json.dumps(history, indent=1, sort_keys=True), encoding="utf-8")
    write_changes(history)
    return history


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rebuild", action="store_true", help="forget the recorded history and start over")
    args = ap.parse_args()
    history = update(rebuild=args.rebuild)
    print(f"history: {len(history['versions'])} versions, {len(history['items'])} cards/relics -> {ITEMS_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
