"""Upgrade value per card (analysis): win-rate lift of runs whose copy ended upgraded minus runs
whose copy did not, each over its expected rate, compared with the average card's upgrade gain.

    python3 server/analysis/upgrades.py IRONCLAD solo
"""
import gzip, json, sys
from pathlib import Path

SERVER = Path(__file__).resolve().parent.parent
K = 100  # shrink each side toward no lift with this many virtual runs
char, party = (sys.argv[1:3] + ["IRONCLAD", "solo"][len(sys.argv[1:3]):])[:2]
d = json.load(gzip.open(SERVER / "out/combos.json.gz"))
t = d["characters"][char][party]
names = {"CARD." + x["id"]: (x["name"], x.get("rarity_key")) for x in
         json.load(open(sorted((SERVER / ".cache/catalog").glob("v0.115.0-cards.json"))[-1]))}
raw = lambda v: (v[1] - v[2]) / v[0]
rows = []
for k, up in t["upgraded"].items():
    base = t["not_upgraded"].get(k)
    if not base or k not in names or names[k][1] in ("Basic", "Curse", "Status", "Quest"):
        continue
    if up[0] < 20 or base[0] < 20:
        continue  # always or never upgraded: nothing to compare
    m = up[0] * base[0] / (up[0] + base[0])  # effective runs of a difference
    rows.append((raw(up) - raw(base), m, k, up[0], base[0]))
avg = sum(g * m for g, m, *_ in rows) / sum(m for _, m, *_ in rows)
rows = sorted((((g * m + avg * K) / (m + K) - avg) * 100, k, u, b) for g, m, k, u, b in rows)
print(f"{char} {party}: {len(rows)} cards, average upgrade gain {avg * 100:+.1f}pp")
for g in rows[::-1][:15] + [None] + rows[:15][::-1]:
    print("  ..." if g is None else f"  {g[0]:+5.1f}pp  upgraded {g[2]:5.0f} / not {g[3]:5.0f}  {names[g[1]][0]}")
