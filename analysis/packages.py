"""Card/relic packages ("multi combos"), analysis only: NOT used for tiers or hover tips.

Groups cards and relics by mechanic from their text: sources (Lose X HP, Channel, Forge, ...) and
payoffs (Whenever you lose HP, Evoke, Sovereign Blade, ...). For each group it measures how much
more holding 1, 2 or 3+ sources helps when the run also holds a payoff, compared with the same
sources without one (a difference-in-differences, which cancels the "big late decks win more" bias).

Kept as a reference: big results for a class's core mechanic (Regent Stars, Fool Melody, Defect
orbs) mostly mean "the class's main build works", not a combo worth pointing out.

    python3 server/analysis/packages.py IRONCLAD     # needs the cached runs from build_combos.py
"""
import sys, json, gzip, math, re
from pathlib import Path
from collections import defaultdict
SERVER = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVER))
import os; os.chdir(SERVER)
import build_combos as b

CHAR = sys.argv[1] if len(sys.argv) > 1 else 'IRONCLAD'
cat = {}
for e in ('cards', 'relics'):
    for x in json.load(open(f'.cache/catalog/v0.115.0-{e}.json')):
        cat[e[:-1].upper() + '.' + x['id']] = x
clean = lambda s: re.sub(r'\[/?[a-z:0-9]+\]', '', s or '').replace('\n', ' ')

def hits(x):
    d = clean(x.get('description'))
    return (x.get('hit_count') or 1) > 1 or ' X times' in d or 'twice' in d or 'additional time' in d

kw = lambda x, k: k in (x.get('keywords_key') or [])
R = lambda pat: (lambda x, d: re.search(pat, d))
GROUPS = {  # name -> (source test, payoff test); payoff is checked first
    'self-damage': (R(r'(?<!you )\b[Ll]ose \d+ HP'), R(r'(Whenever|If|each time|time) you (lose|lost) HP')),
    'exhaust': (lambda x, d: re.search(r'\bExhaust (\d|your|all|a random|it)|and Exhaust it|, Exhaust it', d) or kw(x, 'Exhaust'),
                R(r'is Exhausted|Exhausted a card|Exhaust Pile|cards? Exhausted')),
    'strength + multi-hit': (lambda x, d: re.search(r'[Gg]ain \d+ Strength', d) and 'this turn' not in d,
                             lambda x, d: x.get('type_key') == 'Attack' and hits(x)),
    'block': (lambda x, d: (x.get('block') or 0) >= 8 or 'Plating' in d,
              R(r'equal to your Block|Whenever you gain Block|Block is not removed|gain Block from a card')),
    'vulnerable': (R(r'[Aa]pply \d+ Vulnerable|Double the enemy'),
                   R(r'(for each|If the enemy is|you apply) Vulnerable|Vulnerable enemies')),
    'strike': (lambda x, d: 'Strike' in (x.get('tags') or []) and x.get('rarity_key') != 'Basic',
               R(r'containing “Strike”|Strikes')),
    'sly / discard': (R(r'[Dd]iscard (\d|your Hand|a card|any|all|up to|X)(?! Pile)'),
                      lambda x, d: kw(x, 'Sly') or re.search(r'\bSly\b|(is|are|you) [Dd]iscard(ed)?\b(?! Pile)|Whenever you discard', d)),
    'draw': (R(r'[Dd]raw \d+ cards?|[Dd]raw a card|[Dd]raw cards until'), R(r'Whenever you draw|cards? drawn|draw a card containing')),
    'thin deck (removal + draw)': (R(r'[Rr]emove \d+ cards? from your Deck|remove a card from your Deck'),
                                   R(r'[Dd]raw \d+ cards?|[Dd]raw a card|[Dd]raw cards until')),
    'poison': (R(r'[Aa]pply \d+ Poison'), R(r'(for each|has|with|of) Poison|Poison (on|damage)|Poisoned|triggers? Poison')),
    'shiv': (R(r'Add \d+ Shivs?|Shivs? into|a Shiv'), R(r'Whenever you play a Shiv|Shivs (deal|gain|cost)|for each Shiv')),
    # Defect
    'orbs (Channel -> Evoke)': (R(r'Channel'), R(r'Evoke|for each (unique|Channeled) Orb|unique Orb|passive ability|Orb Slot')),
    'Focus + orbs': (lambda x, d: re.search(r'Gain \d+ Focus', d) and 'this turn' not in d, R(r'Channel')),
    'Lightning': (R(r'Channel (\d+|X) Lightning|Channel Lightning|Channel 1 Lightning'), R(r'Evoke Lightning|Trigger all Lightning|Lightning already|Whenever you play a Power, Channel')),
    'Frost': (R(r'Channel (\d+ )?Frost'), R(r'if you have Frost|your Frost')),
    'Status': (R(r'(Add|Shuffle) .*(Dazed|Wound|Slimed|Burn|Void)'), R(r'Whenever you create a Status')),
    # Necrobinder
    'Osty (Summon -> Osty)': (R(r'Summon \d+'), R(r"Osty (deals|heals|loses|dies|has)|Osty's|If Osty|Whenever Osty|Osty Attacks")),
    'Doom': (R(r'[Aa]pply (\d+|Doom)'), R(r"enemy's Doom|applied Doom|Whenever you apply Doom|Doom already|as much Doom")),
    'Souls': (R(r'Souls? into|into Soul|Add \d+ Souls?'), R(r'play a Soul|Soul in your|create a Soul|Souls? in your Exhaust')),
    'Ethereal': (lambda x, d: kw(x, 'Ethereal') or re.search(r'(gains|Add) Ethereal', d), R(r'Ethereal card')),
    # Regent
    'Forge -> Sovereign Blade': (R(r'Forge \d+'), R(r'Sovereign Blade (now|deals|gains)|Whenever you Forge')),
    'Stars': (lambda x, d: re.search(r'[Gg]ain \{[A-Za-z]*:?starIcons|[Gg]ain \{singleStarIcon|[Gg]ain \d+ \{', x.get('description_raw') or ''),
              lambda x, d: bool(x.get('star_cost')) or re.search(r'spend|gained this turn', x.get('description_raw') or '')),
    # Fool
    'Arrows (Aim -> Shoot)': (R(r'Gain \d+ Aim|gain \d+ Aim|Aim X'), R(r'Shoot an Arrow')),
    'Impale': (R(r'Shoot an Arrow'), R(r'Impaled|Whenever you Impale|Dislodge')),
    'Melody': (lambda x, d: re.match(r'(Cho|Ki|Wah)\b', x.get('name') or ''), R(r'Melod')),
    'Sadness': (R(r'(Add|add) \d+ Sadness|Sadness (into|to) your Hand|into Sadness'), R(r'create a Sadness|Sadness you have created|Sadness in your Hand|ALL Sadness')),
}
owner_ok = lambda k, x: (x.get('color') or x.get('pool') or '').upper() in (CHAR, 'COLORLESS', 'SHARED', '', 'EVENT')
members = {}
for g, (src, pay) in GROUPS.items():
    s, p = set(), set()
    for k, x in cat.items():
        if not owner_ok(k, x) or x.get('rarity_key') in ('Basic', 'Curse', 'Starter'): continue
        d = clean(x.get('description'))
        if pay(x, d): p.add(k)
        elif src(x, d): s.add(k)
    if g.startswith('thin'): s, p = s, {k for k in p}  # draw cards are the payoff here
    members[g] = (s, p)

table = json.load(gzip.open('out/combos.json.gz'))['characters'][CHAR]
clamp = lambda p: min(max(p, 1e-4), 1 - 1e-4)
lg = lambda p: math.log(p / (1 - p)); sg = lambda z: 1 / (1 + math.exp(-z))

VW = {'v0.115.0': 1.0, 'v0.114.0': 0.5, 'v0.113.1': 0.4, 'v0.113.0': 0.3}
runs = []
for v, w in VW.items():
    rs, _ = b.load_runs(Path(f'.cache/runs-{v}.jsonl.gz'), None)
    runs += [(r, w * r.weight) for r in rs if r.char == CHAR and not r.pairs_only]
rows = defaultdict(list)
for r, w in runs: rows[(r.party, r.bracket)].append((w, r.win, r.reached))
reach = {k: b.ReachTable(v) for k, v in rows.items()}

for party in ('solo', 'multi'):
    print(f'\n=== {CHAR} {party}  (interaction = how much more sources help when you also hold a payoff)')
    for g, (src, pay) in members.items():
        cell = defaultdict(lambda: [0.0, 0.0, 0.0])  # (has payoff, sources 0..3) -> n, w, expected w
        for r, w in runs:
            if r.party != party: continue
            ns = min(len(r.items & src), 3); hp = 1 if r.items & pay else 0
            e = reach[(party, r.bracket)].at(1)
            c = cell[(hp, ns)]; c[0] += w; c[1] += w * r.win; c[2] += w * e
        lift = lambda c: (c[1] - c[2]) / c[0] * 100 if c[0] else float('nan')
        base = lift(cell[(1, 0)]) - lift(cell[(0, 0)])
        out = []
        for k in (1, 2, 3):
            inter = (lift(cell[(1, k)]) - lift(cell[(1, 0)])) - (lift(cell[(0, k)]) - lift(cell[(0, 0)]))
            out.append(f'{k}{"+" if k == 3 else ""} src: {inter:+5.1f}pp (n={cell[(1, k)][0]:.0f})')
        if cell[(1, 0)][0] + sum(cell[(1, k)][0] for k in (1,2,3)) < 100: continue
        print(f'  {g:12} payoff alone {base:+5.1f}pp (n={cell[(1, 0)][0]:.0f}) | ' + '  '.join(out))

for g, (s_, p_) in members.items():
    if not s_ or not p_: continue
    nm = lambda ks: ', '.join(sorted(cat[k]['name'] for k in ks))
    print(f'  {g}: {len(s_)} sources, {len(p_)} payoffs\n    payoffs: {nm(p_)[:400]}\n    sources: {nm(s_)[:400]}')
