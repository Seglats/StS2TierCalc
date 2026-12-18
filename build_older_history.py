#!/usr/bin/env python3
"""
codexTiers server: enchantment and combo counts from older game versions (WIP).

Enchantments and combos are thin in the current patch, but most of what they say carries over
between patches: "Replay on Powers costing 1" holds across card reworks, and two cards that work
together keep doing so unless one of them changed. This reads older run dumps ONCE and saves small
per-version totals that build_combos.py adds every day, weighted down the older the version is
(recency decay), leaving out cards/relics/enchantments that changed since:

    python3 build_older_history.py              # every release from FIRST_VERSION not read daily
    python3 build_older_history.py --keep-dumps # keep the downloaded dumps in .cache

Writes server/history/older/<version>.json.gz (committed):

    {"version", "catalog", "player_runs",
     "enchants": {"ENCHANTMENT.X|CARD.Y": [runs, wins, expected wins]},
     "tables": {"IRONCLAD|solo": {"runs", "wins", "items": {id: [n, w, e]}, "pairs": {"A|B": [n, w, e]}}}}

Older versions count less (recency decay, see build_combos.OLDER_DECAY), so they are stored compactly
("format": 2): each table lists its item ids once and refers to them by index, numbers have one
decimal, and a pair is kept only if it can still matter at its version's weight: seen in at least
PAIR_MIN_RUNS runs and count x weight >= 1 run (a combo needs MIN_PAIR_RUNS = 30 weighted runs over all
versions together). The oldest versions shrink the most.

    python3 build_older_history.py --compact      # rewrite files saved in the older, full format

Counted like the daily build: A8+ runs at their bracket weight plus A0-A7 at PAIR_BRACKETS weight,
each compared with runs of its own character, party and difficulty that reached the same floor;
cards picked already enchanted (Silken Tress's Glam rewards) count as enchanted. All characters
together (the guide is). The daily build uses a version's file only while that version is not one
of the dumps it reads itself, so nothing is counted twice; versions already saved are skipped.
"""

from __future__ import annotations

import argparse
import gzip
import json
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import build_history
from build_combos import (CACHE, HERE, OLDER_DECAY, VERSION_WEIGHTS, CharacterStats, ReachTable, ReadStats,
                          candidate_sources, catalog_version_for, download_file, http_get, load_catalog, read_runs,
                          version_key)

FIRST_VERSION = "v0.107.1"
OUT_DIR = HERE / "history" / "older"
PAIR_MIN_RUNS = 10.0
RAW_PAIR_MIN_RUNS = 3.0  # what summarize keeps before compact() prunes by weight


def wanted_versions(manifest: dict) -> list[tuple[str, dict]]:
    daily = {v for v, _, _ in candidate_sources(manifest, None)}
    releases = [(v, x) for v, x in manifest["versions"].items()
                if "-" not in v and x.get("runs", 0) > 0 and version_key(v) >= version_key(FIRST_VERSION)]
    return sorted([(v, x) for v, x in releases if v not in daily], key=lambda vx: version_key(vx[0]), reverse=True)


def summarize(version: str, path: str, catalog_version: str | None) -> dict:
    """Enchantment totals of one dump (runs in a separate process)."""
    catalog = load_catalog(catalog_version) if catalog_version else None
    if catalog is None:
        return {"version": version, "catalog": None, "player_runs": 0, "enchants": {}, "tables": {}}
    known, owner = set(catalog.owner), catalog.owner
    reach_rows: dict[tuple, list] = defaultdict(list)
    enchanted: list[tuple[tuple, bool, float, tuple]] = []
    kept = []
    for r in read_runs(Path(path), None, ReadStats()):
        if r.char not in catalog.characters or not r.items <= known:  # modded
            continue
        key = (r.char, r.party, r.bracket)
        reach_rows[key].append((r.weight, r.win, r.reached))
        kept.append(r)
        if r.enchants:
            enchanted.append((key, r.win, r.weight, r.enchants))
    runs = len(kept)
    reach = {k: ReachTable(v) for k, v in reach_rows.items()}
    # Combo counts, exactly as the daily build's pair_stats (own character's items, both brackets).
    stats: dict[tuple[str, str], CharacterStats] = defaultdict(CharacterStats)
    while kept:
        r = kept.pop()
        rt = reach[(r.char, r.party, r.bracket)]
        mine = sorted(i for i in r.items if owner.get(i, "") in ("", r.char))
        stats[(r.char, r.party)].add(mine, r.win, r.weight, {i: rt.at(r.floors.get(i, 1)) for i in mine})
    tables = {}
    for (char, party), s in sorted(stats.items()):
        tables[f"{char}|{party}"] = {
            "runs": round(s.runs, 2), "wins": round(s.wins, 2),
            "items": {i: [round(x, 2) for x in v] for i, v in sorted(s.items.items())},
            "pairs": {f"{a}|{b}": [round(x, 2) for x in v] for (a, b), v in sorted(s.pairs.items()) if v[0] >= RAW_PAIR_MIN_RUNS},
        }
    stats.clear()
    total: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
    for key, win, weight, enchants in enchanted:
        firsts: dict[str, int] = {}
        for k, floor in enchants:  # a card enchanted twice the same way counts once per run
            firsts[k] = min(floor, firsts.get(k, floor))
        for k, floor in firsts.items():
            if k.partition("|")[2] in known:
                s = total[k]
                s[0] += weight; s[1] += weight if win else 0.0; s[2] += weight * reach[key].at(floor)
    return {"version": version, "catalog": catalog_version, "player_runs": runs,
            "enchants": {k: [round(x, 2) for x in v] for k, v in sorted(total.items())}, "tables": tables}


def version_weights(manifest: dict) -> dict[str, float]:
    """Each older version's weight in the daily build: newest first, decaying (as build_combos)."""
    w, out = VERSION_WEIGHTS[-1], {}
    for v, _ in wanted_versions(manifest):
        w *= OLDER_DECAY
        out[v] = w
    return out


def compact(result: dict, weight: float) -> dict:
    """Format 2: ids once per table, one decimal, pairs that can still matter at `weight`."""
    if result.get("format") == 2:
        return result
    r1 = lambda v: [round(x, 1) for x in v]  # noqa: E731
    min_runs = max(PAIR_MIN_RUNS, 1.0 / weight)
    tables = {}
    for key, t in result["tables"].items():
        ids = sorted(t["items"])
        index = {i: n for n, i in enumerate(ids)}
        pairs = []
        for ab, v in t["pairs"].items():
            a, _, b = ab.partition("|")
            if v[0] >= min_runs and a in index and b in index:
                pairs.append([index[a], index[b], *r1(v)])
        tables[key] = {"runs": round(t["runs"], 1), "wins": round(t["wins"], 1), "ids": ids,
                       "items": [r1(t["items"][i]) for i in ids], "pairs": sorted(pairs)}
    return {"format": 2, "version": result["version"], "catalog": result["catalog"],
            "player_runs": result["player_runs"], "weight_when_saved": round(weight, 4),
            "pair_min_runs": round(min_runs, 1),
            "enchants": {k: r1(v) for k, v in result["enchants"].items()}, "tables": tables}


def write(result: dict) -> Path:
    out = OUT_DIR / f"{result['version']}.json.gz"
    with gzip.open(out, "wt", encoding="utf-8", compresslevel=9) as f:
        json.dump(result, f, separators=(",", ":"))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--keep-dumps", action="store_true", help="keep downloaded dumps in .cache")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--compact", action="store_true", help="rewrite saved files in the compact format")
    args = ap.parse_args()
    t0 = time.time()
    manifest = json.loads(http_get("/api/exports/runs/manifest"))
    weights = version_weights(manifest)
    if args.compact:
        for p in sorted(OUT_DIR.glob("*.json.gz")):
            with gzip.open(p, "rt", encoding="utf-8") as f:
                h = json.load(f)
            before = p.stat().st_size
            out = write(compact(h, weights.get(h["version"], VERSION_WEIGHTS[-1] * OLDER_DECAY)))
            print(f"  {h['version']}: {before / 1e6:.1f} MB -> {out.stat().st_size / 1e6:.1f} MB")
        return 0
    todo = [(v, x) for v, x in wanted_versions(manifest) if not (OUT_DIR / f"{v}.json.gz").exists()]
    if not todo:
        print("older-version history is up to date (history/older)")
        return 0
    history = build_history.update(quiet=True)
    catalogs = list(history["versions"])
    print(f"reading {len(todo)} versions: {', '.join(v for v, _ in todo)} "
          f"({sum(x.get('bytes', 0) for _, x in todo) / 1e9:.1f} GB)")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    # Download one at a time (polite to the site), read in parallel as files arrive.
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        jobs = []
        for v, x in todo:
            path = download_file(x["url"], CACHE / f"runs-{v}.jsonl.gz", x.get("sha256"))
            jobs.append((v, path, pool.submit(summarize, v, str(path), catalog_version_for(v, catalogs))))
            print(f"  {v}: downloaded ({time.time() - t0:.0f}s)")
        for v, path, job in jobs:
            result = job.result()
            result = compact(result, weights.get(v, VERSION_WEIGHTS[-1] * OLDER_DECAY))
            out = write(result)
            n = sum(e[0] for e in result["enchants"].values())
            pairs = sum(len(t["pairs"]) for t in result["tables"].values())
            print(f"  {v}: {result['player_runs']:,} player-runs, {n:,.0f} enchanted cards, {pairs:,} pairs, "
                  f"{out.stat().st_size / 1e6:.1f} MB (catalog {result['catalog']}, {time.time() - t0:.0f}s)")
            if not args.keep_dumps:
                path.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
