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

One small request per character, group and item kind (about 60 in all, a second apart).

    python3 server/build_picks.py        # writes server/out/picks.json.gz
"""

from __future__ import annotations

import gzip
import json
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


def fetch(kind: str, group: str, character: str | None) -> tuple[dict[str, list[int]], int, str | None]:
    """item id -> [times offered, times picked] (upgraded offers counted with the card)."""
    query = {"bracket": f"solo:{group}"}
    if character:
        query["character"] = character
    data = json.loads(http_get(f"/api/runs/metrics/{kind}?{urllib.parse.urlencode(query)}"))
    items: dict[str, list[int]] = {}
    for row in data.get("rows") or []:
        offered, picked = row.get("offered") or 0, row.get("picked") or 0
        if offered <= 0 or not row.get("id"):
            continue
        acc = items.setdefault(KINDS[kind] + row["id"], [0, 0])
        acc[0] += offered
        acc[1] += picked
    runs = data.get("character_runs") if character else data.get("total_runs")
    return items, int(runs or 0), data.get("data_through")


def main() -> int:
    tables: dict[str, dict[str, dict[str, list[int]]]] = {}
    runs: dict[str, dict[str, int]] = {}
    data_through = None
    for group in [REFERENCE, *GROUPS]:
        tables[group], runs[group] = {}, {}
        for character in [None, *CHARACTERS]:
            name = character or "ALL"
            merged: dict[str, list[int]] = {}
            for kind in KINDS:
                items, n, through = fetch(kind, group, character)
                merged.update(items)
                runs[group][name] = n
                data_through = data_through or through
                time.sleep(PAUSE)
            tables[group][name] = merged
            print(f"  {group:5} {name:12} {runs[group][name]:6,} runs, {len(merged):3} items offered")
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
    }
    with gzip.open(OUT, "wt", encoding="utf-8") as f:
        json.dump(out, f, separators=(",", ":"))
    print(f"wrote {OUT} ({OUT.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
