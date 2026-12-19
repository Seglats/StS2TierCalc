#!/usr/bin/env python3
"""
codexTiers server step (WIP): what strong players pick, for the mod's "strong players" bias and tip.

Spire Codex groups A10 runs by how good the player is: wr30 / wr50 / wr75 are A10 runs from players
whose lifetime win rate is above 30% / 50% / 75% (5+ claimed runs). Their run export has no player
ids, so build_combos.py can't make these groups itself; this script reads Spire Codex's own tables
(/api/runs/metrics/{cards,relics}) instead: how often each card/relic was taken when offered, solo,
per character, for each group and for all A10 players (the reference).

Win rates in those groups are too thin to grade with (a few hundred runs per character, nearly every
card lands in C), but pick rates need far fewer runs: a card strong players take much more often
than A10 players overall is one they rate. The mod turns that into a small capped shift of the tier,
weighting wr75 most (4x, wr50 3x, wr30 2x) (see client TierCalculator, "strong players").

The same tables also give each group's runs and wins with each item, for "high risk, high reward"
(the `risk` section): items that do worse than average for players under 30% lifetime win rate
(all A10 runs minus the 30%+ group) but better than average for players above 50%. Each lift is the
item's win rate against its group's, in log-odds, shrunk with RISK_SHRINK virtual average runs.
These are raw win rates (not compared with runs that got as far), but both groups have that bias, so
the difference mostly cancels it. ~400 items are tested per character, so the bar is strict
(RISK_Z): an item is flagged only when the gap is clear. The log lists the closest candidates.

One small request per character, group and item kind (about 60 in all, a second apart).

    python3 server/build_picks.py        # writes server/out/picks.json.gz (--out PATH to write elsewhere)
"""

from __future__ import annotations

import gzip
import json
import math
import sys
import time
import urllib.parse
from pathlib import Path

from build_combos import http_get

HERE = Path(__file__).resolve().parent
OUT = HERE / "out" / "picks.json.gz"

# Reference group first; then the skill groups with how much each counts in the mod.
REFERENCE = "a10"
GROUPS = {
    "wr30": {"label": "30%+", "weight": 2},
    "wr50": {"label": "50%+", "weight": 3},
    "wr75": {"label": "75%+", "weight": 4},
}
CHARACTERS = ["IRONCLAD", "SILENT", "DEFECT", "NECROBINDER", "REGENT", "FOOL"]
KINDS = {"cards": "CARD.", "relics": "RELIC."}
PAUSE = 1.0  # seconds between requests

# High risk, high reward (see the module docstring)
RISK_LOW, RISK_HIGH = "a10-wr30", "wr50"  # players under 30%, players above 50%
RISK_SHRINK = 10.0       # virtual runs at the group's own win rate
RISK_MIN_LOW, RISK_MIN_HIGH = 100, 30  # runs with the item in each group
RISK_Z = 3.5             # standard errors the gap needs (about one chance hit in 4,000 tests)


def fetch(kind: str, group: str, character: str | None) -> tuple[dict[str, list[int]], int, str | None, dict]:
    """item id -> [times offered, times picked] (upgraded offers counted with the card); runs; data date;
    and {"runs", "wins", "items": {id: [runs with it, wins]}} for the risk test."""
    query = {"bracket": f"solo:{group}"}
    if character:
        query["character"] = character
    data = json.loads(http_get(f"/api/runs/metrics/{kind}?{urllib.parse.urlencode(query)}"))
    items: dict[str, list[int]] = {}
    held: dict[str, list[int]] = {}
    for row in data.get("rows") or []:
        if not row.get("id"):
            continue
        h = held.setdefault(KINDS[kind] + row["id"], [0, 0])
        h[0] += row.get("picks") or 0
        h[1] += row.get("wins") or 0
        offered, picked = row.get("offered") or 0, row.get("picked") or 0
        if offered <= 0:
            continue
        acc = items.setdefault(KINDS[kind] + row["id"], [0, 0])
        acc[0] += offered
        acc[1] += picked
    runs = data.get("character_runs") if character else data.get("total_runs")
    wins = data.get("character_wins") if character else data.get("total_wins")
    return items, int(runs or 0), data.get("data_through"), {"runs": int(runs or 0), "wins": int(wins or 0), "items": held}


def logit(p: float) -> float:
    return math.log(p / (1 - p))


def risk(results: dict[str, dict]) -> tuple[dict[str, list], list[tuple]]:
    """Flagged items -> [lift under 30%, lift above 50%, z, runs under 30%, runs above 50%], and every
    tested item (z, id, ...) for the log. `results`: group -> fetch()'s win data, both kinds merged."""
    a10, w30, high = results["a10"], results["wr30"], results[RISK_HIGH]
    low_runs, low_wins = a10["runs"] - w30["runs"], a10["wins"] - w30["wins"]
    if low_runs <= 0 or high["runs"] <= 0 or not 0 < low_wins < low_runs or not 0 < high["wins"] < high["runs"]:
        return {}, []
    bl, bh = low_wins / low_runs, high["wins"] / high["runs"]
    flagged, tested, all_tested = {}, [], {}
    for item, (n, w) in a10["items"].items():
        n30, w30_ = w30["items"].get(item, (0, 0))
        nl, wl = n - n30, w - w30_
        nh, wh = high["items"].get(item, (0, 0))
        if nl < RISK_MIN_LOW or nh < RISK_MIN_HIGH or wl < 0:
            continue
        lift_low = logit((wl + RISK_SHRINK * bl) / (nl + RISK_SHRINK)) - logit(bl)
        lift_high = logit((wh + RISK_SHRINK * bh) / (nh + RISK_SHRINK)) - logit(bh)
        pl, ph = (wl + 0.5) / (nl + 1), (wh + 0.5) / (nh + 1)
        z = (lift_high - lift_low) / math.sqrt(1 / (nl * pl * (1 - pl)) + 1 / (nh * ph * (1 - ph)))
        row = [round(lift_low, 3), round(lift_high, 3), round(z, 2), nl, nh]
        all_tested[item] = row
        if lift_low < 0 < lift_high:
            tested.append((z, item, *row))
            if z >= RISK_Z:
                flagged[item] = row
    tested.sort(reverse=True)
    return flagged, tested, all_tested


def pooled_risk(per_character: dict[str, dict[str, list]]) -> tuple[dict[str, list], list[tuple]]:
    """All characters: each item's per-character results combined, each weighted by its certainty
    (inverse variance). Testing on the all-characters table itself compares a Silent card with every
    character's win rate, and the character mix differs between the skill groups."""
    acc: dict[str, list[float]] = {}
    for rows in per_character.values():
        for item, (ll, lh, z, nl, nh) in rows.items():
            if z == 0:
                continue
            se = (lh - ll) / z
            wt = 1 / (se * se)
            a = acc.setdefault(item, [0.0] * 5)
            a[0] += wt; a[1] += wt * ll; a[2] += wt * lh; a[3] += nl; a[4] += nh
    flagged, tested = {}, []
    for item, (wt, sll, slh, nl, nh) in acc.items():
        ll, lh = sll / wt, slh / wt
        z = (lh - ll) * math.sqrt(wt)
        row = [round(ll, 3), round(lh, 3), round(z, 2), int(nl), int(nh)]
        if ll < 0 < lh:
            tested.append((z, item, *row))
            if z >= RISK_Z:
                flagged[item] = row
    tested.sort(reverse=True)
    return flagged, tested


def main() -> int:
    global OUT
    if len(sys.argv) == 3 and sys.argv[1] == "--out":
        OUT = Path(sys.argv[2])
    tables: dict[str, dict[str, dict[str, list[int]]]] = {}
    runs: dict[str, dict[str, int]] = {}
    wins: dict[str, dict[str, dict]] = {}  # character -> group -> win data for the risk test
    data_through = None
    for group in [REFERENCE, *GROUPS]:
        tables[group], runs[group] = {}, {}
        for character in [None, *CHARACTERS]:
            name = character or "ALL"
            merged: dict[str, list[int]] = {}
            won = {"runs": 0, "wins": 0, "items": {}}
            for kind in KINDS:
                items, n, through, w = fetch(kind, group, character)
                merged.update(items)
                runs[group][name] = n
                won["runs"], won["wins"] = w["runs"], w["wins"]  # per character, the same for both kinds
                won["items"].update(w["items"])
                data_through = data_through or through
                time.sleep(PAUSE)
            tables[group][name] = merged
            wins.setdefault(name, {})[group] = won
            print(f"  {group:5} {name:12} {runs[group][name]:6,} runs, {len(merged):3} items offered")
    risky: dict[str, dict[str, list]] = {}
    print(f"high risk, high reward (worse under 30%, better above 50%; flagged at z >= {RISK_Z}):")
    per_character = {}

    def report(name: str, flagged: dict, tested: list) -> None:
        if flagged:
            risky[name] = flagged
        near = ", ".join(f"{t[1].split('.', 1)[1]} z {t[0]:.1f}" for t in tested[:4])
        print(f"  {name:12} {len(flagged)} flagged of {len(tested)} worse/better items; closest: {near or '-'}")

    for name in CHARACTERS:
        groups = wins.get(name, {})
        if not all(g in groups for g in ("a10", "wr30", RISK_HIGH)):
            continue
        flagged, tested, per_character[name] = risk(groups)
        report(name, flagged, tested)
    report("ALL", *pooled_risk(per_character))
    if not tables[REFERENCE].get("ALL"):
        print("no reference data; not writing", OUT, file=sys.stderr)
        return 1
    OUT.parent.mkdir(exist_ok=True)
    out = {
        "source": "spire-codex.com /api/runs/metrics (solo runs)",
        "data_through": data_through,
        "reference": REFERENCE,
        "groups": GROUPS,
        "runs": runs,
        "tables": tables,
        "risk": risky,
        "risk_settings": {"low": RISK_LOW, "high": RISK_HIGH, "z": RISK_Z, "shrink": RISK_SHRINK},
    }
    with gzip.open(OUT, "wt", encoding="utf-8") as f:
        json.dump(out, f, separators=(",", ":"))
    print(f"wrote {OUT} ({OUT.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
