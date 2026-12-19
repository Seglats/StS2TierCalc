#!/usr/bin/env python3
"""
codexTiers server step (WIP).

Builds the data file the codexTiers mod downloads: per-character base stats for
every card and relic, plus "combo" scores for pairs that win more (or less)
together than you would expect from each one alone.

Runs the same way locally and in GitHub Actions:

    python3 server/build_combos.py                  # current game version, auto top-up
    python3 server/build_combos.py --dump FILE.gz   # use a local run dump instead of downloading
    python3 server/build_combos.py --max-runs 5000  # quick test

Data comes from the public Spire Codex run export (https://spire-codex.com).
Only the static per-version dump files are downloaded (CDN files, cheap for the
site), and they are cached in server/.cache and re-used until the site rebuilds them.

How a combo is scored
---------------------
For one character, with p0 the average win rate:

  p_a     win rate of runs that ended with A, shrunk toward p0 with K virtual runs
  expect  logit(p_a) + logit(p_b) - logit(p0)       what A+B "should" win if they don't interact
  p_ab    win rate of runs with both, shrunk toward sigmoid(expect)
  combo   logit(p_ab) - expect

combo > 0 means the pair wins more together than separately predicts. Working in
log-odds cancels most of the "long runs collect more stuff" bias, because both
single-item rates already carry it.

Pairs whose two items come from different characters are not scored here; the
runs that contain them are kept in compact form ("cross_runs") so the mod can
compute those on demand.
"""

from __future__ import annotations

import argparse
import bisect
import gzip
import hashlib
import json
import math
import os
import pickle
import re
import sys
from concurrent.futures import ProcessPoolExecutor
import time
import urllib.request

import build_history
import mechanics
import zlib
from collections import defaultdict
from typing import NamedTuple
from pathlib import Path

SITE = "https://spire-codex.com"
USER_AGENT = "codexTiers-server (github.com; WIP)"
SCHEMA = 7

HERE = Path(__file__).resolve().parent
CACHE = HERE / ".cache"
OUT = HERE / "out"

# Tuning (all WIP; see the module docstring)
# Versions read, newest first, and how much a run from each counts. All runs of each are used; older
# versions leave out every card/relic that has changed since (build_history.changed_between), so they
# only add data for items that still play the same. Pre-releases newer than the latest release are all
# read at the first weight (then the latest release is "previous"); older pre-releases are skipped.
VERSION_WEIGHTS = [1.0, 0.5, 0.4, 0.3]
SHRINK_ITEM = 50.0          # virtual average runs for single items
SHRINK_PAIR = 200.0         # virtual "no interaction" runs for pairs (strong: ~100k pairs are tested)
MIN_PAIR_RUNS = 30          # ignore pairs seen in fewer (weighted) runs
MIN_COMBO = 0.05            # ignore combos smaller than this (log-odds)
MIN_Z = 2.5                 # ignore combos within 2.5 standard errors of "no interaction"
# Pairs the card text links (a source + payoff of the same mechanic, see mechanics.py) are plausible
# before looking at the data, so they need less evidence; the win rate still decides the combo.
MIN_Z_LINKED = 1.5
TOP_PARTNERS = 50           # keep the strongest N partners per item
# Pairs where one item comes with the other (Archaic Tooth turns Bash into Break, Touch of Orobas
# turns Burning Blood into Black Blood, Claws makes Maul) measure that one choice, not a combo:
# skipped when the rarer item is in a run with the other this often.
ALWAYS_TOGETHER = 0.85
UBIQUITOUS = 0.80           # items in more than 80% of runs (starter cards) get no pairs
# Abandoned runs count as losses. A "reroll" is abandoned before the first combat (the player
# didn't like the starting options): it must still count, or rejected starts would only be
# measured in the runs where the player kept them and won. These weights allow tuning later.
ABANDONED_WEIGHT = 1.0      # weight of an abandoned run after at least one combat (as a loss)
REROLL_WEIGHT_SOLO = 0.9    # single player: rerolling for a better start is common, so nearly a full loss
REROLL_WEIGHT_MULTI = 1.0   # multiplayer: a full loss
COMBAT_ROOMS = {"monster", "elite", "boss"}
# Items changed in the newest patch (see build_history.classify_changes): while one has fewer than
# this many (weighted) runs in a table since the patch, the mod shows its previous-patch tier with a
# star (A*) and a note, e.g. "Nerfed in newest patch, not enough data yet". "changed_behavior" items
# never get previous-patch data.
MIN_CURRENT_RUNS = 150
USES_PREVIOUS = {"nerf", "buff", "rework", "changed"}
# Which difficulties count, and how much each run weighs: standard Ascension 10 and Dread (its own
# game mode, always A10) fully, A9 and A8 a little less. Each run is compared with runs of its own
# difficulty (ReachTable per bracket), so easier brackets don't flatter the items common in them.
# Lower Ascensions, Blitz and Daily runs play too differently to include.
BRACKETS = {("standard", 10): 1.0, ("dread", 10): 1.0, ("standard", 9): 0.85, ("standard", 8): 0.7}
# Lower Ascensions are used only for combos (which cards/relics work together), never for tiers:
# what works together barely depends on the Ascension, and these runs double the pair data.
PAIR_BRACKETS = {("standard", a): 0.5 for a in range(8)}
# Starting relics whose value is only known after the first combat's card reward (Silken Tress
# enchants that reward with Glam). Abandoning right after that first combat is still a reroll.
REROLL_AFTER_FIRST_COMBAT = {"RELIC.SILKEN_TRESS"}
# Potions in a fight: each use is compared with the loss rate of the same encounter in fights
# where any potion was used, shrunk toward the room type's rate with this many virtual fights.
SHRINK_ENCOUNTER = 30.0
# Event types left out of event-option stats: Ancient options are relics, which get relic badges.
SKIP_EVENT_TYPES = {"Ancient"}


# ---------------------------------------------------------------- downloading

def http_get(path: str) -> bytes:
    req = urllib.request.Request(SITE + path, headers={"User-Agent": USER_AGENT})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read()
        except Exception as e:  # noqa: BLE001 - retry anything network-ish
            if attempt == 3:
                raise
            wait = 2 ** (attempt + 1)
            print(f"  GET {path} failed ({e}); retrying in {wait}s", file=sys.stderr)
            time.sleep(wait)
    raise AssertionError("unreachable")


def download_file(path: str, dest: Path, sha256: str | None) -> Path:
    """Download a static dump unless the cached copy already matches the manifest hash."""
    if dest.exists() and sha256 and file_sha256(dest) == sha256:
        print(f"  cached {dest.name}")
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(SITE + path, headers={"User-Agent": USER_AGENT})
    print(f"  downloading {path}")
    with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as f:
        total = int(resp.headers.get("Content-Length") or 0)
        done, last = 0, 0.0
        while chunk := resp.read(1 << 20):
            f.write(chunk)
            done += len(chunk)
            if time.time() - last > 5:
                last = time.time()
                pct = f" {done * 100 / total:.0f}%" if total else ""
                print(f"    {done / 1e6:.0f} MB{pct}")
    print(f"    done: {done / 1e6:.0f} MB")
    if sha256 and file_sha256(tmp) != sha256:
        tmp.unlink()
        raise RuntimeError(f"{path}: checksum mismatch")
    tmp.replace(dest)
    return dest


def file_sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def version_key(v: str) -> tuple[int, int, int, str]:
    core, _, pre = v.lstrip("vV").partition("-")
    parts = (core.split(".") + ["0", "0", "0"])[:3]
    nums = tuple(int(p) if p.isdigit() else 0 for p in parts)
    # a release sorts after its own pre-releases ("" > "rc.8" is False, so invert)
    return (*nums, "~" if not pre else pre)  # type: ignore[return-value]


# ---------------------------------------------------------------- catalog

# Pairs with these measure the run, not a combo: curses such as Ascender's Bane track the
# Ascension level, statuses come from enemies, and quest cards (Spoils Map) leave the deck
# once completed, so still holding one mostly means the run ended early.
NO_PAIR_COLORS = {"CURSE", "STATUS", "QUEST"}


CATALOG_MAX_AGE = 24 * 3600   # re-download a cached catalog after a day (beta versions change)


def fetch_catalog(version: str, entity: str) -> list[dict]:
    """One catalog endpoint for one version, cached in .cache/catalog."""
    path = CACHE / "catalog" / f"{version}-{entity}.json"
    if not path.exists() or time.time() - path.stat().st_mtime > CATALOG_MAX_AGE:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(http_get(f"/api/{entity}?version={version}"))
        time.sleep(0.2)
    return json.loads(path.read_text(encoding="utf-8"))


def catalog_version_for(run_version: str, catalog_versions: list[str]) -> str | None:
    """The catalog to use for a run version: the same one, else the newest older one (v0.111.1 -> v0.111.0)."""
    older = [v for v in catalog_versions if version_key(v) <= version_key(run_version)]
    return max(older, key=version_key) if older else None


class Catalog(NamedTuple):
    owner: dict            # card/relic/potion id -> owning character ("" for shared)
    characters: set        # official character ids
    no_pair: set           # items left out of pairs
    events: set            # event ids (EVENT.X without the prefix) that get option stats
    ancients: set          # Ancient event ids (NEOW, PAEL, ...): their relics are compared per Ancient


def load_catalog(version: str) -> Catalog:
    owner: dict[str, str] = {}
    no_pair: set[str] = set()
    chars = {c["id"] for c in fetch_catalog(version, "characters")}
    for c in fetch_catalog(version, "cards"):
        color = (c.get("color") or "").upper()
        owner["CARD." + c["id"]] = color if color in chars else ""
        if color in NO_PAIR_COLORS:
            no_pair.add("CARD." + c["id"])
    for r in fetch_catalog(version, "relics"):
        pool = (r.get("pool") or "").upper()
        owner["RELIC." + r["id"]] = pool if pool in chars else ""
    for x in fetch_catalog(version, "potions"):
        pool = (x.get("pool") or "").upper()
        owner["POTION." + x["id"]] = pool if pool in chars else ""
    all_events = fetch_catalog(version, "events")
    events = {e["id"] for e in all_events if e.get("type") not in SKIP_EVENT_TYPES}
    ancients = {e["id"] for e in all_events if e.get("type") == "Ancient"}
    return Catalog(owner, chars, no_pair, events, ancients)


# ---------------------------------------------------------------- enchantment guide
#
# Which cards an enchantment works best on. Per card there is too little data (most cards are
# enchanted a handful of times per character), so enchantments are grouped by what they do, each
# group has a card trait we expect to matter (strength-like damage: number of hits; damage %: size
# of the hit; replay: card type, Powers expected best; ...), and the data says how runs did per
# trait value, all characters together. Picks common enough to stand alone (COMMON_ENCHANT_RUNS)
# are also listed per card. Tezcatara's Ember is left out: the game picks the card, not the player.

ENCHANT_GROUPS = {  # group id -> (label, enchantments, trait)
    "strength": ("strength-like damage", ["SHARP", "MOMENTUM", "VIGOROUS"], "hits"),
    "damage_pct": ("damage %", ["INSTINCT", "CORRUPTED"], "damage"),
    "replay": ("Replay", ["SPIRAL", "GLAM"], "type_cost"),
    "innate_retain": ("Innate / Retain", ["ROYALLY_APPROVED", "STEADY"], "type_cost"),
    "block": ("extra Block", ["NIMBLE", "ADROIT"], "type_cost"),
    "first_play": ("first-play bonus", ["SWIFT", "SOWN"], "type_cost"),
    "cost": ("cost change", ["SLITHER", "SLUMBERING_ESSENCE"], "cost"),
    "perfect_fit": ("Perfect Fit", ["PERFECT_FIT"], "type_cost"),
    "imbued": ("Imbued", ["IMBUED"], "type_cost"),
    "souls_power": ("Soul's Power", ["SOULS_POWER"], "type_cost"),
    "goopy": ("Goopy", ["GOOPY"], "type_cost"),
    "clone": ("Clone", ["CLONE"], "type_cost"),
    "inky": ("Inky", ["INKY"], "type_cost"),
}
COMMON_ENCHANT_RUNS = 100
# Older versions (history/older, from build_older_history.py) add to enchantments and combos with
# a recency decay: the first version past the ones read daily (VERSION_WEIGHTS) counts
# VERSION_WEIGHTS[-1] * OLDER_DECAY, each older one OLDER_DECAY times the one after it.
# Enchantments: always for the trait buckets (with the card's type/cost/hits as it was then:
# "Replay on Powers costing 1" holds across reworks), per card only if the card plays the same now,
# never for an enchantment that works differently now. Combos: cards/relics changed since (nerf,
# buff, rework) are left out with all their pairs.
OLDER_DECAY = 0.8
# Changes since an older version: buffed items keep their old combos (they only got better), nerfed
# ones keep them weakened (NERF_COMBO_CUT at most, see finish) with a note, reworked ones are left out.
NERF_COMBO_CUT = 0.5
MAX_COMBOS_PER_TABLE = 60  # strongest combos kept per character + party (see finish)
NERF_NOTE_SHARE = 0.1  # note a nerf when at least this share of the pair's runs predate it
OLDER_HISTORY = HERE / "history" / "older"
# How each enchantment works per version (its text, stacking, what it applies to), committed like
# history/items.json, so results from a version where an enchantment worked differently are dropped.
ENCHANT_BEHAVIOR = HERE / "history" / "enchantments.json"
BEHAVIOR_FIELDS = ("description", "extra_card_text", "card_type", "applicable_to", "is_stackable")


def enchantment_behavior(versions: list[str]) -> dict[str, dict[str, dict]]:
    """version -> enchantment id -> behaviour; adds missing versions to history/enchantments.json."""
    known = json.loads(ENCHANT_BEHAVIOR.read_text(encoding="utf-8")) if ENCHANT_BEHAVIOR.exists() else {}
    added = False
    for v in versions:
        if v in known:
            continue
        try:
            rows = fetch_catalog(v, "enchantments")
        except Exception as e:  # noqa: BLE001  (old versions may have no enchantment catalog)
            print(f"  note: no enchantment catalog for {v} ({e})", file=sys.stderr)
            continue
        known[v] = {x["id"]: {k: x.get(k) for k in BEHAVIOR_FIELDS} for x in rows if x.get("id")}
        added = True
    if added:
        ordered = dict(sorted(known.items(), key=lambda kv: version_key(kv[0])))
        ENCHANT_BEHAVIOR.parent.mkdir(parents=True, exist_ok=True)
        ENCHANT_BEHAVIOR.write_text(json.dumps(ordered, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        known = ordered
    return known


def changed_enchantments(behavior: dict, old: str, new: str) -> set[str] | None:
    """Enchantments that work differently in `new` than in `old` (None: a version is unknown)."""
    a, b = behavior.get(old), behavior.get(new)
    if a is None or b is None:
        return None
    return {e for e in a.keys() & b.keys() if _behavior_key(a[e]) != _behavior_key(b[e])}


def _behavior_key(x: dict) -> tuple:
    """Behaviour without wording noise ("Strike, Defend cards" = "Strike or Defend cards")."""
    def norm(v):
        if not isinstance(v, str):
            return v
        words = re.sub(r"[^a-z0-9\[\]/ ]+", " ", v.lower()).split()
        return tuple(sorted(w for w in words if w not in ("or", "and", "a", "an", "the")))
    return tuple(norm(x.get(k)) for k in BEHAVIOR_FIELDS)


def card_traits(card: dict) -> dict[str, str]:
    """The trait values ENCHANT_GROUPS can use, as display labels."""
    desc = card.get("description") or ""
    hits = 3 if re.search(r"X times", desc) else (card.get("hit_count") or 1)
    cost = card.get("cost")
    cost_label = "X" if card.get("is_x_cost") else str(cost) if isinstance(cost, int) and cost >= 0 else "?"
    cost_band = "X" if cost_label == "X" else "0" if cost == 0 else "1" if cost == 1 else "2+"
    total = (card.get("damage") or 0) * hits
    return {
        "hits": "1 hit" if hits == 1 else "2 hits" if hits == 2 else "3+ hits",
        "damage": "under 10 damage" if total < 10 else "10-19 damage" if total < 20 else "20+ damage",
        "type_cost": f"{card.get('type')}s costing {cost_band}",
        "cost": f"cost {cost_label}",
    }


def card_trait_map(cards: list[dict]) -> dict[str, dict[str, str]]:
    return {"CARD." + c["id"]: card_traits(c) for c in cards if c.get("type") in ("Attack", "Skill", "Power")}


# Potions players keep over others: Bradley-Terry ratings (as Elo) from "took X, threw away Y on the
# same floor", every potion also playing POTION_PRIOR_GAMES virtual games (half won) against an
# average potion so rarely swapped potions stay near 0.
POTION_PRIOR_GAMES = 5


# A card counts as coming from an event option when that option accounts for this share of its gains
# on event floors (and there are at least CARD_SOURCE_MIN_GAINS of them).
CARD_SOURCE_SHARE = 0.8
CARD_SOURCE_MIN_GAINS = 30
CARD_SOURCE_MAX_CARDS = 3  # an option giving more different cards than this is no card's source


def card_sources(gains: dict[str, dict[str, int]]) -> dict[str, str]:
    """Card id -> the event option that gives it (Spoils Map -> THE_LEGENDS_WERE_TRUE...NAB_THE_MAP).

    The mod shows that option's tier on cards you can't pick yourself (quest cards and the like),
    since the choice was the option, not the card."""
    # Options that give many different cards copy or randomise them (Reflections duplicates your deck,
    # Trash Heap grabs a random card): they aren't the source of any one card.
    cards_per_option: dict[str, int] = defaultdict(int)
    for by_option in gains.values():
        for option, n in by_option.items():
            if n >= 5:
                cards_per_option[option] += 1
    out = {}
    for card, by_option in sorted(gains.items()):
        by_option = {o: n for o, n in by_option.items() if cards_per_option[o] <= CARD_SOURCE_MAX_CARDS}
        if not by_option:
            continue
        total = sum(gains[card].values())
        option, n = max(by_option.items(), key=lambda x: x[1])
        if total >= CARD_SOURCE_MIN_GAINS and n >= CARD_SOURCE_SHARE * total:
            out[card] = option
    return out


# Count combos: cards and relics that do better (or worse) the more cards of a kind the deck has:
# Mummified Hand and Powers, Perfected Strike and Strikes. Pairs can't show it (no single Power is
# Mummified Hand's partner), so for every item and every kind we measure how its runs' wins change
# with the number of cards of that kind held when the item was added, against runs that held as many
# at the same floor (any run, with or without the item). That compares like with like: decks gain
# cards of every kind as a run goes on, and longer runs win more.
# Every item is tested. Card text is only a guide, as with linked pairs: an item whose text names the
# kind ("Whenever you play a Power") needs less evidence (MIN_Z_COUNT_LINKED) than one whose text
# doesn't (MIN_Z_COUNT: ~2,000 tests, so about one false hit).
# All characters are pooled (a relic works the same for each), each against its own reference.
# Counts are copies in the deck as it was when the item was added (five Strikes count five; cards
# removed or transformed later still count before that), not counting cards added on that floor.
COUNT_TYPES = ("Power", "Attack", "Skill", "Strike")  # card types, and cards containing "Strike"
COUNT_CAP = {"Power": 6, "Attack": 20, "Skill": 20, "Strike": 10}  # counts above this are binned together
COUNT_CAP_OTHER = 40        # and the rest of the deck above this
ALL_CARDS = "*"             # every card, for the deck's size
COUNT_FLOOR_BIN = 6         # reference floors are binned in steps of this many floors
MIN_COUNT_RUNS = 100        # an item needs this many (weighted) runs
MIN_Z_COUNT = 3.5           # and its slope this many standard errors from zero
MIN_Z_COUNT_LINKED = 2.0    # or this many, if its text names the kind
MIN_COUNT_SPREAD = 0.5      # counts among its runs must spread this much (standard deviation, cards)
SHRINK_COUNT = 200.0        # the slope is shrunk toward zero as if this many runs showed none


def _count_pattern(t: str) -> "re.Pattern":
    if t == "Strike":
        return re.compile(r"containing “Strike”")
    return re.compile(rf"\b(play(ed|ing)?|Play) (an? |\d+ |\d+th |X |your first |the first )?{t}s?\b"
                      rf"|\b{t}s? (in your|you play|played|cost)|for each {t}\b|\b{t}s (deal|gain)")


def count_items(cards: list[dict], relics: list[dict], no_pair: set[str]) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Items count combos are measured for (not starters, curses or statuses) with their sort ("RELIC Event",
    "CARD Rare": each is compared with the average of its sort), and the kinds each one's text names."""
    pats = {t: _count_pattern(t) for t in COUNT_TYPES}
    measured, links = {}, {}
    for prefix, entries in (("CARD.", cards), ("RELIC.", relics)):
        for x in entries:
            key = prefix + x["id"]
            if key in no_pair or x.get("rarity_key") in mechanics.SKIP_RARITIES:
                continue
            measured[key] = f"{prefix[:-1]} {x.get('rarity_key')}"
            d = mechanics.clean(x.get("description"))
            types = {t for t, p in pats.items() if p.search(d)}
            if types:
                links[key] = types
    return measured, links


class CountCombos:
    def __init__(self, card_kinds: dict[str, tuple[str, ...]], measured: dict[str, str], links: dict[str, set[str]]) -> None:
        self.card_kinds, self.measured, self.links = card_kinds, measured, links
        # (table, floor bin, kind, count) -> [runs, wins]: every run, at every other floor it reached
        self.ref: dict[tuple, list[float]] = defaultdict(lambda: [0.0, 0.0])
        # (item, kind, table, floor bin, count) -> [runs, wins]: runs that added the item then
        self.cells: dict[tuple, list[float]] = defaultdict(lambda: [0.0, 0.0])

    def add(self, key: tuple[str, str], r: "PlayerRun", weight: float, mine: list[str]) -> None:
        # The deck as held entering floor f: copies added before f that hadn't left before f.
        # The starting deck (added on floor 1) is held on floor 1 too. ALL is every card, for deck size.
        kinds = (*COUNT_TYPES, ALL_CARDS)
        added: dict[str, list[int]] = {t: [] for t in kinds}
        left: dict[str, list[int]] = {t: [] for t in kinds}
        own: dict[str, list[tuple[int, int, str]]] = defaultdict(list)  # item -> its copies (added, left, kind)
        for i, a, e in r.copies:
            for t in (*self.card_kinds.get(i, ()), ALL_CARDS):
                added[t].append(a)
                left[t].append(e)
                own[i].append((a, e, t))
        for t in kinds:
            added[t].sort()
            left[t].sort()

        def held(t: str, f: int) -> int:
            f = max(f, 2)
            return bisect.bisect_left(added[t], f) - bisect.bisect_left(left[t], f)

        w = weight if r.win else 0.0
        for f in range(1, r.reached + 1, 2):
            for t in COUNT_TYPES:
                s = self.ref[(key, f // COUNT_FLOOR_BIN, t, min(held(t, f), COUNT_CAP[t]))]
                s[0] += weight; s[1] += w
        for i in mine:
            if i not in self.measured:
                continue
            f = r.floors.get(i, 1)
            mine_held = lambda t: held(t, f) - sum(1 for a, e, k in own.get(i, ()) if k == t and a < max(f, 2) <= e)  # noqa: E731
            deck = mine_held(ALL_CARDS)
            for t in COUNT_TYPES:
                c = mine_held(t)
                other = min(deck - c, COUNT_CAP_OTHER)
                s = self.cells[(i, t, key, f // COUNT_FLOOR_BIN, min(c, COUNT_CAP[t]), other)]
                s[0] += weight; s[1] += w

    def finish(self) -> dict[str, list]:
        """item -> [[kind, log-odds per card, average count when added, runs, text names it 1/0], ...].

        The slope is for the kind's count with the rest of the deck held fixed (a two-variable fit with
        the other cards' count): one card matters less in a big deck, which isn't about its kind."""
        acc: dict[tuple[str, str], list[float]] = defaultdict(lambda: [0.0] * 10)
        for (i, t, key, fb, c, o), (n, w) in self.cells.items():
            rn, rw = self.ref.get((key, fb, t, c), (0.0, 0.0))
            e = (rw + 1) / (rn + 2)
            r = w - n * e
            a = acc[(i, t)]  # n, Σc, Σo, Σc², Σo², Σco, Σr, Σrc, Σro, Σvar
            a[0] += n; a[1] += n * c; a[2] += n * o; a[3] += n * c * c; a[4] += n * o * o; a[5] += n * c * o
            a[6] += r; a[7] += r * c; a[8] += r * o; a[9] += n * e * (1 - e)
        def fit(n, sc, so, scc, soo, sco, sr, src, sro, sv):
            cc, oo, co = scc - sc * sc / n, soo - so * so / n, sco - sc * so / n
            rc, ro = src - sc * sr / n, sro - so * sr / n
            det = cc * oo - co * co
            if det <= 0 or oo <= 0:
                return None
            return (rc * oo - ro * co) / det, det / oo  # slope, spread of the count the other cards don't explain

        # The average relic (and the average card) also shows a slope: decks with more Powers reach
        # more elites and chests. Each item is compared with the average of its own sort: relics and
        # cards of its rarity (Ancient and Event relics come on other floors than elite relics).
        pooled: dict[tuple[str, str], list[float]] = defaultdict(lambda: [0.0] * 10)
        for (i, t), a in acc.items():
            p = pooled[(self.measured[i], t)]
            for k in range(10):
                p[k] += a[k]
        average = {k: (fit(*p) or (0.0, 0.0))[0] for k, p in pooled.items()}
        print("count combos: average slope per card " + ", ".join(
            f"{sort.lower()} x {t} {v * 100:+.2f}pp" for (sort, t), v in sorted(average.items()) if t == "Power"))

        out: dict[str, list] = defaultdict(list)
        for (i, t), (n, sc, so, scc, soo, sco, sr, src, sro, sv) in sorted(acc.items()):
            if n < MIN_COUNT_RUNS:
                continue
            f = fit(n, sc, so, scc, soo, sco, sr, src, sro, sv)
            if f is None or f[1] < MIN_COUNT_SPREAD ** 2 * n:
                continue
            var = sv / n
            det_over_oo = f[1]
            # win chance per extra card of the kind, beyond the reference and the average item of its sort
            slope = f[0] - average[(self.measured[i], t)]
            z = slope / math.sqrt(var / det_over_oo)
            linked = t in self.links.get(i, ())
            if abs(z) < (MIN_Z_COUNT_LINKED if linked else MIN_Z_COUNT):
                continue
            per_card = slope / var * n / (n + SHRINK_COUNT)  # in log-odds, shrunk
            out[i].append([t, round(per_card, 4), round(sc / n, 2), round(n), int(linked)])
        return dict(out)


def potion_guide(swaps: dict[tuple[str, str], float], rooms: dict[str, dict[str, list[float]]]) -> dict:
    """Replace ratings and where potions get used (all characters, A8+).

    elo:   potion -> [rating (0 = average, +400 = kept over an average potion 10 to 1), swaps]
    rooms: potion -> {room type: [fights entered holding it, fights it was used in]}
    """
    wins: dict[str, float] = defaultdict(float)
    games: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for (w, l), n in swaps.items():
        wins[w] += n
        games[w][l] += n
        games[l][w] += n
    items = sorted(games)
    strength = {i: 1.0 for i in items}
    for _ in range(500):
        new = {}
        for i in items:
            den = sum(n / (strength[i] + strength[j]) for j, n in games[i].items())
            den += POTION_PRIOR_GAMES / (strength[i] + 1)
            new[i] = (wins[i] + POTION_PRIOR_GAMES / 2) / den
        mean = math.exp(sum(math.log(v) for v in new.values()) / max(1, len(new)))
        strength = {i: v / mean for i, v in new.items()}
    return {
        "elo": {i: [round(400 * math.log10(strength[i]), 1), round(sum(games[i].values()), 1)] for i in items},
        "rooms": {p: {k: [round(h, 1), round(u, 1)] for k, (h, u) in sorted(by.items())}
                  for p, by in sorted(rooms.items())},
    }


def enchant_guide(tables: list[dict], cards: list[dict],
                  older: list[tuple[dict, dict, set, float]] = ()) -> dict:
    """older: (enchants, that version's card traits, cards changed since, weight) per history version."""
    traits = card_trait_map(cards)
    total: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
    for t in tables:
        for k, v in t["enchants"].items():
            for i in range(3):
                total[k][i] += v[i]
    sources = [(total, traits, set(), 1.0), *older]
    groups = {}
    for gid, (label, members, trait) in ENCHANT_GROUPS.items():
        per_card: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])  # cards as they play now
        buckets: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
        for enchants, card_traits_then, changed, weight in sources:
            for k, v in enchants.items():
                ench, _, card = k.partition("|")
                if ench.removeprefix("ENCHANTMENT.") not in members or card not in card_traits_then:
                    continue
                for i in range(3):
                    buckets[card_traits_then[card][trait]][i] += v[i] * weight
                if card in traits and card not in changed:
                    for i in range(3):
                        per_card[card][i] += v[i] * weight
        groups[gid] = {
            "label": label, "enchantments": members, "trait": trait,
            "all": triples({"all": [sum(v[i] for v in buckets.values()) for i in range(3)]}).get("all", [0, 0, 0]),
            "buckets": triples(buckets),
            "cards": triples({c: v for c, v in per_card.items() if v[0] >= COMMON_ENCHANT_RUNS}),
        }
    return {"groups": groups, "card_traits": dict(sorted(traits.items()))}


# ---------------------------------------------------------------- balance changes between versions
#
# Runs from an older version only count for items that play the same in the build's version.
# build_history.py keeps our own record of every card's and relic's values per version
# (server/history/items.json) and answers "what changed between these two versions".

# ---------------------------------------------------------------- reading runs

NEVER_LEFT = 10_000  # `copies` floor for cards still in the final deck


class PlayerRun(NamedTuple):
    char: str
    party: str            # "solo" or "multi"
    win: bool
    items: frozenset      # card and relic ids in the final deck
    weight: float         # 1.0, or less for rerolls
    floors: dict          # item id -> floor it was first added on
    reached: int          # floors the run got through
    bracket: tuple = ("standard", 10)  # (game mode, ascension)
    pairs_only: bool = False  # lower-Ascension run: used for combos, enchantments and upgrades only (PAIR_BRACKETS)
    events: tuple = ()    # (event option key, floor) for each option picked
    potions: tuple = ()   # (potion id, floor) for each potion taken from a reward or bought
    potion_fights: tuple = ()  # (potion id, encounter id, room type, fight lost) for each potion used
    ancients: tuple = ()  # ("NEOW|RELIC.X", floor) for each relic chosen at an Ancient
    act1_end: int = 0     # last floor of Act 1 (0 = unknown)
    enchants: tuple = ()  # ("ENCHANTMENT.X|CARD.Y", floor) for each card the player enchanted
    # card id -> floor it was upgraded on (or added on, if it came upgraded), for cards that are
    # upgraded in the final deck (any copy); the other cards in `floors` were not upgraded
    upgraded: tuple = ()
    # (card id, floor, picked) for each card offered in a card reward (picked: the one taken)
    offers: tuple = ()
    # (potion taken, potion thrown away) on the same floor: the player chose the first over the second
    potion_swaps: tuple = ()
    # (potion id, room type, used) for each potion held entering a fight (tracked from rewards and shops)
    potion_rooms: tuple = ()
    # (card id, event option key) for each card gained on a floor where an event option was picked
    event_cards: tuple = ()
    # (card id, floor added, floor it left the deck or NEVER_LEFT) for every card copy the deck ever held:
    # the final deck plus cards removed or transformed (`floors` has each final-deck id once)
    copies: tuple = ()


def option_key(title_key: str) -> str:
    """'TRASH_HEAP.pages.INITIAL.options.DIVE_IN.title' -> 'TRASH_HEAP.pages.INITIAL.options.DIVE_IN' (the game's TextKey)."""
    return title_key.removesuffix(".title")


def walk_points(run: dict, lost_run: bool) -> dict:
    """Event options, potion picks, potion uses, Ancient relics, enchanted and upgraded cards per player id."""
    out: dict = defaultdict(lambda: ([], [], [], [], [], [], [], [], [], [], []))
    # Each player's potion belt, from potions taken from rewards and bought, minus used and thrown
    # away. Potions made by cards, relics or events aren't in the run file, so they are missing.
    belts: dict = defaultdict(list)
    points = [p for act in run.get("map_point_history") or [] for p in act]
    for i, point in enumerate(points):
        floor = i + 1
        room = (point.get("rooms") or [{}])[-1]
        room_type = room.get("room_type") or point.get("map_point_type")
        combat = room_type in COMBAT_ROOMS
        # The fight was lost if the run ended in it (abandoned runs excluded: nobody died).
        lost = combat and lost_run and i == len(points) - 1
        for ps in point.get("player_stats") or []:
            events, potions, fights, ancients, enchants, upgrades, offers, swaps, rooms, event_cards, gone = out[ps.get("player_id")]
            # Cards that left the deck (removed, or transformed into another): (id, floor added, floor left).
            for c in ps.get("cards_removed") or []:
                if isinstance(c, dict) and c.get("id"):
                    gone.append((c["id"], c.get("floor_added_to_deck") or 1, floor))
            for c in ps.get("cards_transformed") or []:
                orig = (c or {}).get("original_card") or {}
                if orig.get("id"):
                    gone.append((orig["id"], orig.get("floor_added_to_deck") or 1, floor))
            belt = belts[ps.get("player_id")]
            used = [x for x in ps.get("potion_used") or [] if x]
            if combat:
                for x in sorted(set(belt)):
                    rooms.append((x, room_type, x in used))
            for x in used:
                if x in belt:
                    belt.remove(x)
            dropped = []
            for x in ps.get("potion_discarded") or []:
                if x in belt:
                    belt.remove(x)
                    dropped.append(x)
            gained = [c["choice"] for c in ps.get("potion_choices") or [] if c.get("was_picked") and c.get("choice")]
            gained += [x for x in ps.get("bought_potions") or [] if x]
            swaps.extend((g, d) for g in gained for d in dropped if g != d)
            belt.extend(gained)
            for c in ps.get("upgraded_cards") or []:
                if isinstance(c, str):
                    upgrades.append((c, floor))
            ancient = (room.get("model_id") or "").removeprefix("EVENT.")
            for c in ps.get("ancient_choice") or []:
                if c.get("was_chosen") and c.get("TextKey"):
                    ancients.append((f"{ancient}|RELIC.{c['TextKey']}", floor))
            for c in ps.get("cards_enchanted") or []:
                card = (c.get("card") or {}).get("id")
                if c.get("enchantment") and card:
                    enchants.append((f"{c['enchantment']}|{card}", floor))
            # Cards that come enchanted (Silken Tress's Glam rewards, ...) count like enchanting one.
            for c in ps.get("card_choices") or []:
                card = c.get("card") or {}
                if card.get("id"):
                    offers.append((card["id"], floor, bool(c.get("was_picked"))))
                ench = (card.get("enchantment") or {}).get("id")
                if c.get("was_picked") and ench and card.get("id"):
                    enchants.append((f"{ench}|{card['id']}", floor))
            picked_options = []
            for c in ps.get("event_choices") or []:
                key = (c.get("title") or {}).get("key")
                if key and ".options." in key:
                    events.append((option_key(key), floor))
                    picked_options.append(option_key(key))
            for c in ps.get("cards_gained") or []:
                card = c.get("id") if isinstance(c, dict) else c
                if card:
                    event_cards.extend((card, o) for o in picked_options)
            potions.extend((x, floor) for x in gained)
            if combat:
                for x in ps.get("potion_used") or []:
                    fights.append((x, room.get("model_id") or "", room_type, lost))
    return out


class ReadStats:
    def __init__(self) -> None:
        self.abandoned = 0
        self.rerolls = 0
        self.late_rerolls = 0  # rerolls after the first combat (REROLL_AFTER_FIRST_COMBAT)
        self.by_mode: dict[str, int] = defaultdict(int)  # runs read per game mode


def combats_fought(run: dict) -> int:
    return sum(1 for act in run.get("map_point_history") or [] for point in act
               if point.get("map_point_type") in COMBAT_ROOMS)


def read_runs(path: Path, limit: int | None, info: ReadStats):
    """Yields compact player-runs: (character, party, win, frozenset of item ids, weight).

    party is "solo" or "multi" (2-4 players all count as multi). Tolerates a truncated file."""
    seen: set[tuple] = set()
    count = 0
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            for line in f:
                try:
                    run = json.loads(line)
                except json.JSONDecodeError:
                    continue  # last line of a truncated file
                bracket = (run.get("game_mode"), run.get("ascension"))
                pairs_only = bracket not in BRACKETS
                if pairs_only and bracket not in PAIR_BRACKETS:
                    continue
                info.by_mode[f"{bracket[0]} A{bracket[1]}"] += 1
                win = bool(run.get("win"))
                abandoned = bool(run.get("was_abandoned"))
                combats = combats_fought(run) if abandoned else 0
                reached = sum(len(act) for act in run.get("map_point_history") or [])
                act1_end = len((run.get("map_point_history") or [[]])[0])
                solo = len(run.get("players") or []) <= 1
                per_player = walk_points(run, not win and not abandoned)
                for p in run.get("players") or []:
                    char = (p.get("character") or "").removeprefix("CHARACTER.")
                    # multiplayer runs appear once per submitting player: de-duplicate
                    key = (run.get("seed"), run.get("start_time"), p.get("id"), char)
                    if not char or key in seen:
                        continue
                    seen.add(key)
                    floors: dict[str, int] = {}
                    for x in (p.get("deck") or []) + (p.get("relics") or []):
                        if "id" in x:
                            f = x.get("floor_added_to_deck") or 1
                            floors[x["id"]] = min(f, floors.get(x["id"], f))
                    items = set(floors)
                    relics = {r["id"] for r in p.get("relics") or [] if "id" in r}
                    weight = PAIR_BRACKETS[bracket] if pairs_only else BRACKETS[bracket]
                    if abandoned:
                        reroll = combats == 0 or (combats == 1 and not relics.isdisjoint(REROLL_AFTER_FIRST_COMBAT))
                        if reroll:
                            weight *= REROLL_WEIGHT_SOLO if solo else REROLL_WEIGHT_MULTI
                        else:
                            weight *= ABANDONED_WEIGHT
                        info.abandoned += 1
                        info.rerolls += reroll
                        info.late_rerolls += reroll and combats == 1
                        if weight <= 0:
                            continue
                    events, potions, fights, ancients, enchants, upgrades, offers, swaps, rooms, event_cards, gone = per_player.get(p.get("id"), ((),) * 11)
                    upgraded: dict[str, int] = {}
                    for x in p.get("deck") or []:
                        if "id" in x and (x.get("current_upgrade_level") or 0) > 0:
                            added = x.get("floor_added_to_deck") or 1
                            later = [f for c, f in upgrades if c == x["id"] and f >= added]
                            f = min(later) if later else added
                            upgraded[x["id"]] = min(f, upgraded.get(x["id"], f))
                    yield PlayerRun(char, "solo" if solo else "multi", win and not abandoned, frozenset(items),
                                    weight, floors, reached, bracket=bracket, pairs_only=pairs_only, events=tuple(events),
                                    potions=tuple(potions), potion_fights=tuple(fights), ancients=tuple(ancients),
                                    act1_end=act1_end, enchants=tuple(enchants), upgraded=tuple(upgraded.items()),
                                    offers=tuple(offers), potion_swaps=tuple(swaps), potion_rooms=tuple(rooms),
                                    event_cards=tuple(event_cards),
                                    copies=tuple((x["id"], x.get("floor_added_to_deck") or 1, NEVER_LEFT)
                                                 for x in p.get("deck") or [] if "id" in x) + tuple(gone))
                    count += 1
                    if limit and count >= limit:
                        return
    except (EOFError, zlib.error, OSError) as e:
        print(f"  note: {path.name} ended early ({type(e).__name__}); using what was read", file=sys.stderr)


# ---------------------------------------------------------------- parsed-run cache and parallel reading
#
# Reading a dump (gunzip + one JSON parse per line) is most of the build time, and a dump only changes
# when Spire Codex rebuilds it. So each file's parsed runs are cached in .cache/parsed, keyed by the
# file's size and modification time plus everything that changes what read_runs produces. Files not
# in the cache are read in parallel, one process per file (threads would not help: JSON parsing holds
# Python's global lock).

PARSE_VERSION = 10  # bump whenever read_runs / walk_points change what they produce


def _parse_key(path: Path, limit: int | None) -> str:
    st = path.stat()
    settings = (PARSE_VERSION, sorted(BRACKETS.items()), sorted(PAIR_BRACKETS.items()), ABANDONED_WEIGHT, REROLL_WEIGHT_SOLO, REROLL_WEIGHT_MULTI,
                sorted(COMBAT_ROOMS), sorted(REROLL_AFTER_FIRST_COMBAT), limit, st.st_size, int(st.st_mtime))
    return hashlib.sha256(repr(settings).encode()).hexdigest()[:16]


def load_runs(path: Path, limit: int | None) -> tuple[list[PlayerRun], ReadStats]:
    """read_runs for a whole file, through the parsed-run cache."""
    runs, info = _load_runs_plain(path, limit)
    stats = ReadStats()
    stats.abandoned, stats.rerolls, stats.late_rerolls = info["abandoned"], info["rerolls"], info["late_rerolls"]
    stats.by_mode.update(info["by_mode"])
    return [PlayerRun(*r) for r in runs], stats


def _load_runs_plain(path: Path, limit: int | None) -> tuple[list[tuple], dict]:
    """Plain tuples and dicts, so results pickle safely between processes and runs."""
    cache = CACHE / "parsed" / f"{path.name}.{_parse_key(path, limit)}.pickle"
    if cache.exists():
        try:
            with open(cache, "rb") as f:
                return pickle.load(f)
        except Exception:  # noqa: BLE001 - a broken cache file is just re-read
            pass
    info = ReadStats()
    runs = [tuple(r) for r in read_runs(path, limit, info)]
    result = (runs, {"abandoned": info.abandoned, "rerolls": info.rerolls, "late_rerolls": info.late_rerolls,
                     "by_mode": dict(info.by_mode)})
    cache.parent.mkdir(parents=True, exist_ok=True)
    for old in cache.parent.glob(f"{path.name}.*.pickle"):
        old.unlink()  # earlier settings or an older copy of the dump
    tmp = cache.with_suffix(".part")
    with open(tmp, "wb") as f:
        pickle.dump(result, f, protocol=pickle.HIGHEST_PROTOCOL)
    tmp.replace(cache)
    return result


def load_runs_parallel(paths: list[Path], limit: int | None) -> list[tuple[list[PlayerRun], ReadStats]]:
    """load_runs for several files at once, in the same order."""
    if len(paths) <= 1:
        return [load_runs(p, limit) for p in paths]
    with ProcessPoolExecutor(max_workers=min(len(paths), os.cpu_count() or 1)) as pool:
        futures = [pool.submit(_load_runs_plain, p, limit) for p in paths]
        plain = [f.result() for f in futures]
    out = []
    for runs, info in plain:
        stats = ReadStats()
        stats.abandoned, stats.rerolls, stats.late_rerolls = info["abandoned"], info["rerolls"], info["late_rerolls"]
        stats.by_mode.update(info["by_mode"])
        out.append(([PlayerRun(*r) for r in runs], stats))
    return out


# ---------------------------------------------------------------- statistics

def logit(p: float) -> float:
    p = min(max(p, 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))


def sigmoid(x: float) -> float:
    return 1 / (1 + math.exp(-x))


class ReachTable:
    """Win chance of runs that got at least as far as a given floor, for one character and party.

    An item added on floor 30 only exists in runs that reached floor 30, and those win far more
    often than the average run (relics are the worst case: most are picked up late). So each item
    is compared with the runs that reached the floor it was added on, not with all runs.
    """

    def __init__(self, runs: list[tuple[float, bool, int]]) -> None:  # (weight, win, floors reached)
        top = max((r for _, _, r in runs), default=1) + 1
        n, w = [0.0] * (top + 1), [0.0] * (top + 1)
        for weight, win, reached in runs:
            n[reached] += weight
            w[reached] += weight if win else 0.0
        for f in range(top - 1, -1, -1):  # cumulative: reached floor f or further
            n[f] += n[f + 1]
            w[f] += w[f + 1]
        self._p = [w[f] / n[f] if n[f] else 0.0 for f in range(top + 1)]
        self._top = top

    def at(self, floor: int) -> float:
        return self._p[max(0, min(floor, self._top))]


class CharacterStats:
    def __init__(self) -> None:
        self.runs = 0.0
        self.wins = 0.0
        self.items: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])   # id -> [n, w, expected w]
        self.pairs: dict[tuple[str, str], list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])  # [n, w, expected w]
        # Same [runs, wins, expected wins] as items, for event options picked and potions taken.
        self.events: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
        self.potions: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
        # "NEOW|RELIC.X" -> relics chosen at each Ancient (compared only with that Ancient's other relics)
        self.ancients: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
        # Cards added to the deck in Act 1 only, for the Act 1 tier list (same [n, w, expected w]).
        self.items_act1: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
        # Cards offered in a card reward, split by whether the player took it: [n, w, expected w at the
        # offer floor]. Taken minus skipped is what taking it is worth, among runs that had the same
        # choice (picked vs everyone flatters cards offered to runs already doing well: Demon Form).
        self.offered_picked: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
        self.offered_skipped: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
        # Cards upgraded in the final deck (expected at the floor upgraded on) and not upgraded.
        self.upgraded: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
        self.not_upgraded: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
        # "ENCHANTMENT.X|CARD.Y" -> runs that put that enchantment on that card
        self.enchants: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
        # potion -> [fights used in, fights lost, expected losses for those encounters]
        self.potion_fights: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
        # pair -> [weighted runs from older versions where one of them was stronger (nerfed since), that item]
        self.pre_nerf: dict[tuple[str, str], list] = {}
        self.additivity = 1.0  # fitted in finish()
        self.combos_found = 0   # combos passing the tests, before MAX_COMBOS_PER_TABLE

    def add_choices(self, r: "PlayerRun", weight: float, reach: "ReachTable", encounter_loss, catalog: "Catalog") -> None:
        events, owner = catalog.events, catalog.owner
        w = weight if r.win else 0.0
        mine = lambda x: x in owner and owner[x] in ("", r.char)  # noqa: E731
        for key, floor in set(r.events):  # an option counts once per run
            if key.partition(".")[0] in events:
                s = self.events[key]
                s[0] += weight; s[1] += w; s[2] += weight * reach.at(floor)
        self.add_enchants(r, weight, reach, catalog)
        for key, floor in set(r.ancients):
            ancient, _, relic = key.partition("|")
            if ancient in catalog.ancients and relic in owner:
                s = self.ancients[key]
                s[0] += weight; s[1] += w; s[2] += weight * reach.at(floor)
        firsts: dict[str, int] = {}
        for x, floor in r.potions:
            firsts[x] = min(floor, firsts.get(x, floor))
        for x, floor in firsts.items():
            if mine(x):
                s = self.potions[x]
                s[0] += weight; s[1] += w; s[2] += weight * reach.at(floor)
        for x, encounter, room_type, lost in r.potion_fights:
            if mine(x):
                s = self.potion_fights[x]
                s[0] += weight; s[1] += weight if lost else 0.0; s[2] += weight * encounter_loss(encounter, room_type)

    def add_enchants(self, r: "PlayerRun", weight: float, reach: "ReachTable", catalog: "Catalog") -> None:
        """Cards enchanted (or picked already enchanted), expected at the floor it happened on."""
        w = weight if r.win else 0.0
        firsts: dict[str, int] = {}
        for key, floor in r.enchants:  # a card enchanted twice the same way counts once per run
            firsts[key] = min(floor, firsts.get(key, floor))
        for key, floor in firsts.items():
            if key.partition("|")[2] in catalog.owner:
                s = self.enchants[key]
                s[0] += weight; s[1] += w; s[2] += weight * reach.at(floor)

    def add_offers(self, r: "PlayerRun", weight: float, reach: "ReachTable", skip: set[str], owner: dict) -> None:
        """Each offered card once per run: taken (at the floor taken) or else skipped (first offer)."""
        w = weight if r.win else 0.0
        first: dict[str, tuple[int, bool]] = {}
        for card, floor, picked in r.offers:
            if card in skip or owner.get(card, "") not in ("", r.char):
                continue
            prev = first.get(card)
            if prev is None or (picked and not prev[1]):
                first[card] = (floor, picked)
        for card, (floor, picked) in first.items():
            s = (self.offered_picked if picked else self.offered_skipped)[card]
            s[0] += weight; s[1] += w; s[2] += weight * reach.at(floor)

    def add_upgrades(self, items: list[str], r: "PlayerRun", weight: float, expected: dict[str, float], reach) -> None:
        """Each card of the final deck, split by whether it ended upgraded."""
        w = weight if r.win else 0.0
        up = dict(r.upgraded)
        for i in items:
            if not i.startswith("CARD."):
                continue
            if i in up:
                s = self.upgraded[i]
                s[0] += weight; s[1] += w; s[2] += weight * reach.at(up[i])
            else:
                s = self.not_upgraded[i]
                s[0] += weight; s[1] += w; s[2] += weight * expected[i]

    def add_act1(self, items: list[str], r: "PlayerRun", weight: float, expected: dict[str, float]) -> None:
        """Cards from `items` that were added during Act 1."""
        if r.act1_end <= 0:
            return
        w = weight if r.win else 0.0
        for i in items:
            if i.startswith("CARD.") and r.floors.get(i, 1) <= r.act1_end:
                s = self.items_act1[i]
                s[0] += weight; s[1] += w; s[2] += weight * expected[i]

    def add(self, items: list[str], win: bool, weight: float, expected: dict[str, float], pairs: bool = True) -> None:
        """expected: item -> win chance of a run that reached the floor the item was added on.
        pairs=False skips pair counting (tier stats; combos come from pair_stats)."""
        self.runs += weight
        w = weight if win else 0.0
        self.wins += w
        for i in items:
            s = self.items[i]
            s[0] += weight
            s[1] += w
            s[2] += weight * expected[i]
        if not pairs:
            return
        for a in range(len(items)):
            ia = items[a]
            ea = expected[ia]
            for b in range(a + 1, len(items)):
                ib = items[b]
                s = self.pairs[(ia, ib)]
                s[0] += weight
                s[1] += w
                s[2] += weight * max(ea, expected[ib])  # the pair exists from the later item's floor on

    def finish(self, no_pair: set[str], linked: dict[tuple[str, str], str] | None = None) -> dict:
        p0 = self.wins / self.runs if self.runs else 0.0
        # Starter cards and relics are in nearly every run: their pairs say nothing.
        ubiquitous = {i for i, (n, _, _) in self.items.items() if n > UBIQUITOUS * self.runs} | no_pair
        # Each item's lift over what runs reaching its floor win (log-odds), shrunk toward none.
        # Raw win rates can't be used: an item in the final deck wins more mostly because it was
        # picked up late in a run that went far, so two late items always looked worse together
        # than "each alone" predicted, and every combo came out negative.
        def clamp(p: float) -> float:
            return min(max(p, 1e-4), 1 - 1e-4)
        lift = {}
        for i, (n, w, e) in self.items.items():
            exp_i = clamp(e / n) if n else p0
            lift[i] = logit(clamp((w + exp_i * SHRINK_ITEM) / (n + SHRINK_ITEM))) - logit(exp_i)

        # Items that come with another (Break with Archaic Tooth): their pairs with third items
        # repeat the creator's (Break + Stoke = Archaic Tooth + Stoke), so only the creator keeps them.
        derived = set()
        for (a, b), (n, _, _) in self.pairs.items():
            na, nb = self.items[a][0], self.items[b][0]
            if a in ubiquitous or b in ubiquitous:  # starter items are with everything
                continue
            if n >= MIN_PAIR_RUNS and n >= ALWAYS_TOGETHER * min(na, nb):
                # a card that comes with a relic was made by it (Archaic Tooth -> Break); else the rarer one
                if a.startswith("CARD.") != b.startswith("CARD."):
                    derived.add(a if a.startswith("CARD.") else b)
                else:
                    derived.add(a if na < nb else b)

        # How much two items' lifts add up when held together. Fully (1.0) is what "no interaction"
        # would mean, but in the data they add up to less: two cards that are weak alone (filler of
        # weaker runs) are not twice as bad together, two strong ones not twice as good. Taking 1.0
        # made nearly every pair of weak cards a "combo" and every pair of strong ones a clash (Fool:
        # 82% of its 203 combos were two weak cards). So the factor is fitted per table over all
        # pairs (least squares, weighted by runs), and a combo is what is left beyond it.
        sxy = sxx = 0.0
        for (a, b), (n, w, e) in self.pairs.items():
            if n < MIN_PAIR_RUNS or a in ubiquitous or b in ubiquitous or a in derived or b in derived:
                continue
            x = lift[a] + lift[b]
            y = logit(clamp((w + 0.5) / (n + 1))) - logit(clamp(e / n))
            sxy += n * x * y
            sxx += n * x * x
        self.additivity = min(1.0, max(0.0, sxy / sxx)) if sxx > 0 else 1.0

        partners: dict[str, list[tuple[float, str, float, int]]] = defaultdict(list)
        found = []
        for (a, b), (n, w, e) in self.pairs.items():
            if n < MIN_PAIR_RUNS or a in ubiquitous or b in ubiquitous or a in derived or b in derived:
                continue
            expect = logit(clamp(e / n)) + self.additivity * (lift[a] + lift[b])
            p_ab = (w + sigmoid(expect) * SHRINK_PAIR) / (n + SHRINK_PAIR)
            combo = logit(p_ab) - expect
            # standard error of a log-odds estimate from n runs
            z = (logit((w + 0.5) / (n + 1)) - expect) * math.sqrt(n * p_ab * (1 - p_ab))
            mechanic = (linked or {}).get((min(a, b), max(a, b)))
            if abs(combo) < MIN_COMBO or abs(z) < (MIN_Z_LINKED if mechanic else MIN_Z):
                continue
            # Evidence from before one of them was nerfed: the combo is cut by up to NERF_COMBO_CUT,
            # in proportion to that evidence's share, and marked (the mod says so).
            nerf = None
            if (a, b) in self.pre_nerf:
                share = min(1.0, self.pre_nerf[(a, b)][0] / n)
                combo *= 1 - NERF_COMBO_CUT * share
                nerf = self.pre_nerf[(a, b)][1] if share >= NERF_NOTE_SHARE else None
            rank = abs(combo) * math.sqrt(n)  # strong AND well-supported first
            found.append((a, b, rank, combo, round(n), mechanic, nerf))

        # Characters built around packages (Fool's Melody and arrow cards: weak alone, good together)
        # pass far more pairs than the others. Keep only the strongest MAX_COMBOS_PER_TABLE, so each
        # character's tips show its standout combos rather than every pair inside a package.
        found.sort(key=lambda f: abs(f[3]), reverse=True)
        self.combos_found = len(found)
        for a, b, rank, combo, n, mechanic, nerf in found[:MAX_COMBOS_PER_TABLE]:
            partners[a].append((rank, b, combo, n, mechanic, nerf))
            partners[b].append((rank, a, combo, n, mechanic, nerf))

        pairs_out = {}
        for item, lst in partners.items():
            lst.sort(reverse=True)
            pairs_out[item] = [[b, round(c, 3), n] + ([m] if m or x else []) + ([x] if x else [])
                               for _, b, c, n, m, x in lst[:TOP_PARTNERS]]

        return {
            "runs": round(self.runs, 1),
            "wins": round(self.wins, 1),
            "baseline": round(p0, 4),
            "items": {i: [round(n, 1), round(w, 1), round(e, 1)] for i, (n, w, e) in sorted(self.items.items())},
            "pairs": dict(sorted(pairs_out.items())),
            "pair_additivity": round(self.additivity, 3),
            "combos_found": self.combos_found,
            "events": triples(self.events),
            "potions": triples(self.potions),
            "ancients": triples(self.ancients),
            "items_act1": triples(self.items_act1),
            "offered_picked": triples(self.offered_picked),
            "offered_skipped": triples(self.offered_skipped),
            "upgraded": triples(self.upgraded),
            "not_upgraded": triples(self.not_upgraded),
            "enchants": triples(self.enchants),
            "potion_fights": triples(self.potion_fights, digits=2),
        }


def triples(d: dict[str, list[float]], digits: int = 1) -> dict:
    return {k: [round(n, 1), round(w, 1), round(e, digits)] for k, (n, w, e) in sorted(d.items()) if n > 0}


class EncounterLoss:
    """Chance to lose a fight in which a potion was used, per encounter (all characters together).

    Potions are drunk when a fight goes badly, so comparing with all fights would make every potion
    look harmful. Comparing with other potion uses in the same encounter measures which potion
    helped more than the average potion there; rare encounters lean on their room type's rate."""

    def __init__(self, uses: list[tuple[str, str, bool, float]]) -> None:  # (encounter, room type, lost, weight)
        enc: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
        rooms: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
        for e, room, lost, w in uses:
            for d in (enc[e], rooms[room]):
                d[0] += w
                d[1] += w if lost else 0.0
        self._room = {k: l / n for k, (n, l) in rooms.items() if n}
        self._enc = {k: (l, n) for k, (n, l) in enc.items()}
        self._cache: dict[tuple[str, str], float] = {}

    def __call__(self, encounter: str, room_type: str) -> float:
        key = (encounter, room_type)
        if key not in self._cache:
            prior = self._room.get(room_type, 0.0)
            l, n = self._enc.get(encounter, (0.0, 0.0))
            self._cache[key] = (l + prior * SHRINK_ENCOUNTER) / (n + SHRINK_ENCOUNTER)
        return self._cache[key]


# ---------------------------------------------------------------- main

def candidate_sources(manifest: dict, game_version: str | None) -> list[tuple[str, dict, float]]:
    """Versions to read, newest first: the game version, then older ones (weighted down) for top-up."""
    versions = {v: x for v, x in manifest["versions"].items() if x.get("runs", 0) > 0}
    ordered = sorted(versions, key=version_key, reverse=True)
    if game_version:
        ordered = [v for v in ordered if version_key(v) <= version_key(game_version)]
    # Pre-releases newer than the latest release are the newest data: all of them count as the current
    # version. Pre-releases older than a release (v0.113.0-rc.8 before v0.113.0) were replaced by it.
    releases = [v for v in ordered if "-" not in v]
    latest_release = releases[0] if releases else None
    pre = [v for v in ordered if "-" in v and (latest_release is None or version_key(v) > version_key(latest_release))]
    current = [(v, versions[v], VERSION_WEIGHTS[0]) for v in pre]
    older_weights = VERSION_WEIGHTS[1:] if pre else VERSION_WEIGHTS
    return current + [(v, versions[v], w) for v, w in zip(releases, older_weights)]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", help="game version to build for (default: newest on the site)")
    ap.add_argument("--dump", type=Path, help="use this local .jsonl.gz instead of downloading")
    ap.add_argument("--no-topup", action="store_true", help="only use the newest version, even if it has few runs")
    ap.add_argument("--max-runs", type=int, help="stop after this many player-runs per source (testing)")
    ap.add_argument("--out", type=Path, default=OUT / "combos.json.gz")
    args = ap.parse_args()
    t0 = time.time()

    if args.dump:
        version = args.version or "local"
        sources = [(version, {"url": None}, 1.0)]
    else:
        manifest = json.loads(http_get("/api/exports/runs/manifest"))
        sources = candidate_sources(manifest, args.version)
        if not sources:
            print("no run data for that version", file=sys.stderr)
            return 1
        version = sources[0][0]
    print(f"building for {version} from {', '.join(f'{v} x{w}' for v, _, w in sources)}")

    catalog_version = args.version or (version if version != "local" else None)
    if not catalog_version:
        print("--version is required with --dump (to load the card/relic catalog)", file=sys.stderr)
        return 1
    history = build_history.update(quiet=True)  # also brings server/history up to date
    catalog_versions = list(history["versions"])
    build_catalog = catalog_version_for(catalog_version, catalog_versions)
    if not build_catalog:
        print(f"no card/relic catalog for {catalog_version}", file=sys.stderr)
        return 1
    catalog = load_catalog(build_catalog)
    owner, official, no_pair = catalog.owner, catalog.characters, catalog.no_pair
    linked = mechanics.links(fetch_catalog(build_catalog, "cards"), fetch_catalog(build_catalog, "relics"))
    print(f"mechanics: {len(linked):,} source + payoff pairs linked by card text")
    card_catalog = fetch_catalog(build_catalog, "cards")
    measured, count_links = count_items(card_catalog, fetch_catalog(build_catalog, "relics"), no_pair)
    count_combos = CountCombos({"CARD." + c["id"]: tuple(t for t in COUNT_TYPES if t == c.get("type") or t in (c.get("tags") or []))
                                for c in card_catalog}, measured, count_links)
    print(f"count combos: {len(measured)} items measured, {len(count_links)} name a kind of card")
    if build_catalog != catalog_version:
        print(f"catalog: no data for {catalog_version}, using {build_catalog}")
    print(f"catalog: {len(owner)} cards and relics, characters {', '.join(sorted(official))}")

    # What changed in the newest patch, and how (nerf / buff / rework / changed_behavior / changed).
    older_catalogs = [c for c in catalog_versions if build_history.version_key(c) < build_history.version_key(build_catalog)]
    prev_catalog = max(older_catalogs, key=build_history.version_key) if older_catalogs else None
    patch = build_history.classify_changes(prev_catalog, build_catalog, history) if prev_catalog else {}
    carry = {i for i, c in patch.items() if c["kind"] in USES_PREVIOUS}  # items that may use previous-patch data
    if patch:
        kinds = defaultdict(int)
        for c in patch.values():
            kinds[c["kind"]] += 1
        print(f"patch {prev_catalog} -> {build_catalog}: " + ", ".join(f"{n} {k}" for k, n in sorted(kinds.items())))
    # (character, party) -> item -> [runs, wins] from the previous patch, for items in `carry`
    previous: dict[tuple[str, str], dict[str, list[float]]] = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0, 0.0]))
    read_previous = False

    previous_runs: list[tuple[PlayerRun, float, set[str]]] = []

    # Runs played with content mods (cards/relics no official catalog knows, e.g. CHAOS_CARD048)
    # are left out entirely: modded content changes the balance, and the unknown items would
    # otherwise be ranked too, filling the middle of every pool with near-empty entries.
    known_by_catalog: dict[str | None, set[str]] = {}

    def vanilla(all_runs: list[PlayerRun], run_catalog: str | None) -> tuple[list[PlayerRun], int]:
        if run_catalog not in known_by_catalog:
            extra = load_catalog(run_catalog).owner.keys() if run_catalog and run_catalog != build_catalog else ()
            known_by_catalog[run_catalog] = set(owner) | set(extra)
        known = known_by_catalog[run_catalog]
        runs = [r for r in all_runs if r[0] in official]  # drop modded characters
        kept = [r for r in runs if r.items <= known]
        return kept, len(runs) - len(kept)

    def add_previous(runs: list[PlayerRun], weight: float, old_catalog: str | None) -> None:
        # Only runs whose catalog plays like the previous patch for that item.
        same_as_prev = carry - (build_history.changed_between(history, old_catalog, prev_catalog)
                                if old_catalog and old_catalog != prev_catalog else set())
        previous_runs.extend((r, weight, same_as_prev) for r in runs if r.items & same_as_prev)

    # Runs are collected first and counted after, because each item's expected win chance needs
    # the win chance by floor reached of all runs in its table (ReachTable).
    pending: list[tuple[tuple[str, str], list[str], PlayerRun, float, set]] = []  # last: changed since

    stats: dict[tuple[str, str], CharacterStats] = defaultdict(CharacterStats)  # (character, party)
    # Combos come from their own stats: the tier runs plus lower-Ascension runs (PAIR_BRACKETS).
    # Those runs also add to enchantments and upgrades in `stats` (see the main loop), not to tiers.
    pair_stats: dict[tuple[str, str], CharacterStats] = defaultdict(CharacterStats)
    cross_runs: list[tuple[str, str, bool, float, list[str]]] = []
    source_info = []

    total = 0.0
    if args.no_topup:
        sources = sources[:1]
    # Download first (one at a time, polite to the site), then read every file in parallel.
    paths = [args.dump if args.dump else download_file(info["url"], CACHE / f"runs-{v}.jsonl.gz", info.get("sha256"))
             for v, info, _ in sources]
    loaded = load_runs_parallel(paths, args.max_runs)
    print(f"  read {len(paths)} run files ({time.time() - t0:.0f}s)")
    for (v, info, weight), (all_runs, read_info) in zip(sources, loaded):
        old_catalog = catalog_version_for(v, catalog_versions)
        runs, modded = vanilla(all_runs, old_catalog)
        pair_runs = [r for r in runs if r.pairs_only]
        runs = [r for r in runs if not r.pairs_only]
        # Older versions: leave out cards/relics that have changed since, so they only count
        # with the version they play like now.
        changed: set[str] = set()
        if total > 0 and old_catalog and old_catalog != build_catalog:
            changed = build_history.changed_between(history, old_catalog, build_catalog)
            print(f"  {v}: {len(changed)} cards/relics changed since (catalog {old_catalog} -> {build_catalog}), "
                  f"their runs from {v} are ignored: {', '.join(sorted(changed)) or '-'}")
        if changed and carry:
            add_previous(runs, weight, old_catalog)
            read_previous = True
        for r in runs + pair_runs:
            items = r.items - changed if changed else r.items
            mine = sorted(i for i in items if owner.get(i, "") in ("", r.char))
            pending.append(((r.char, r.party), mine, r, weight * r.weight, changed))
            if r.pairs_only:
                continue
            if len(mine) != len(items):  # has another character's card/relic
                cross_runs.append((r.char, r.party, r.win, weight * r.weight, sorted(items)))
        total += len(runs) * weight
        source_info.append({"version": v, "player_runs": len(runs), "weight": weight,
                            "abandoned": read_info.abandoned, "rerolls": read_info.rerolls,
                            "rerolls_after_first_combat": read_info.late_rerolls,
                            "modded_runs_dropped": modded, "pair_only_runs": len(pair_runs),
                            "runs_by_mode": dict(read_info.by_mode),
                            "catalog": old_catalog, "ignored_changed_items": sorted(changed)})
        modes = ", ".join(f"{m} {n:,}" for m, n in sorted(read_info.by_mode.items()))
        print(f"  {v}: {len(runs):,} player-runs x{weight} ({modes}), of which {read_info.abandoned:,} abandoned runs "
              f"({read_info.rerolls:,} rerolls, {read_info.late_rerolls:,} of them after the first combat) counted as losses; "
              f"{modded:,} modded runs dropped; {len(pair_runs):,} A0-A7 runs for combos only (total {total:,.0f}, {time.time() - t0:.0f}s)")

    # Win chance by floor reached, per table AND difficulty: each run is compared with its own bracket.
    by_table: dict[tuple, list[tuple[float, bool, int]]] = defaultdict(list)
    for key, _, r, w, _ in pending:
        by_table[(*key, r.bracket)].append((w, r.win, r.reached))
    reach_by = {key: ReachTable(rows) for key, rows in by_table.items()}
    encounter_loss = EncounterLoss([(e, room, lost, w) for _, _, r, w, _ in pending if not r.pairs_only
                                    for x, e, room, lost in r.potion_fights if x in owner])
    potion_swaps: dict[tuple[str, str], float] = defaultdict(float)
    event_cards: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    potion_rooms: dict[str, dict[str, list[float]]] = defaultdict(dict)
    for key, mine, r, w, changed_since in pending:
        for card, option in r.event_cards:  # every run: which option gives a card doesn't depend on difficulty
            event_cards[card][option] += 1
        rt = reach_by[(*key, r.bracket)]  # lower Ascensions have their own (PAIR_BRACKETS)
        expected = {i: rt.at(r.floors.get(i, 1)) for i in mine}
        pair_stats[key].add(mine, r.win, w, expected)
        if r.pairs_only:
            # Lower Ascensions also count (at their PAIR_BRACKETS weight, against their own reach
            # table) where per-card data is thin: enchantments and upgrades. Not for tiers.
            stats[key].add_upgrades(mine, r, w, expected, rt)
            stats[key].add_enchants(r, w, rt, catalog)
            continue
        stats[key].add(mine, r.win, w, expected, pairs=False)
        count_combos.add(key, r, w, mine)
        stats[key].add_act1(mine, r, w, expected)
        stats[key].add_upgrades(mine, r, w, expected, rt)
        stats[key].add_choices(r, w, rt, encounter_loss, catalog)
        stats[key].add_offers(r, w, rt, changed_since, owner)
        for x in r.potion_swaps:
            potion_swaps[x] += w
        for x, room_type, used in r.potion_rooms:
            acc = potion_rooms[x].setdefault(room_type, [0.0, 0.0])
            acc[0] += w
            acc[1] += w * used
    del pending

    # Changed items without enough runs since the patch need previous-patch data, even when the
    # newest version alone has enough runs overall. Read the previous version just for those.
    def lacking() -> set[str]:
        return {i for i in carry for (char, _), s in stats.items()
                if owner.get(i, "") in ("", char) and s.items.get(i, (0, 0, 0))[0] < MIN_CURRENT_RUNS}
    if lacking() and not read_previous and not args.dump:
        older = [(v, info, w) for v, info, w in sources[1:]]
        if args.no_topup or not older:
            print(f"  note: {len(lacking())} changed items lack data since the patch; "
                  f"previous-patch data skipped ({'--no-topup' if args.no_topup else 'no older version'})")
        else:
            v, info, w = older[0]
            path = download_file(info["url"], CACHE / f"runs-{v}.jsonl.gz", info.get("sha256"))
            old_catalog = catalog_version_for(v, catalog_versions)
            runs, _ = vanilla(load_runs(path, args.max_runs)[0], old_catalog)
            runs = [r for r in runs if not r.pairs_only]
            add_previous(runs, w, old_catalog)
            print(f"  {v}: read for previous-patch data of {len(lacking())} changed items")

    for r, weight, items in previous_runs:
        key = (r.char, r.party)
        rt = reach_by.get((*key, r.bracket))
        if rt is None:
            continue
        for i in r.items & items:
            s = previous[key][i]
            s[0] += weight * r.weight
            s[1] += weight * r.weight if r.win else 0.0
            s[2] += weight * r.weight * rt.at(r.floors.get(i, 1))

    # Older versions this build doesn't read itself (build_older_history.py), newest first.
    read_now = {v for v, _, _ in sources}
    older_files = []
    for p in OLDER_HISTORY.glob("*.json.gz"):
        with gzip.open(p, "rt", encoding="utf-8") as f:
            h = json.load(f)
        if h.get("format") != 2:
            print(f"  note: {p.name} is not compact; run build_older_history.py --compact", file=sys.stderr)
            continue
        if version != "local" and h["version"] not in read_now and h.get("catalog") and version_key(h["version"]) < version_key(version):
            older_files.append(h)
    older_files.sort(key=lambda h: version_key(h["version"]), reverse=True)
    behavior = enchantment_behavior(sorted({build_catalog, *(h["catalog"] for h in older_files)}, key=version_key))
    # Each older version counts at most as much as the current data (per table for combos, overall for
    # enchantments: a huge old version can't dominate), and then its decay weight on top, so all of
    # them together stay below the current data.
    decay_w, w = [], VERSION_WEIGHTS[-1]
    for _ in older_files:
        w *= OLDER_DECAY
        decay_w.append(w)
    cur_enchant_runs = sum(v[0] for st in stats.values() for v in st.enchants.values())
    cur_runs = {k: st.runs for k, st in pair_stats.items()}
    older_enchants = []
    for h, older_w in zip(older_files, decay_w):
        kinds = build_history.classify_changes(h["catalog"], build_catalog, history) if h["catalog"] != build_catalog else {}
        dropped = {i for i, c in kinds.items() if c["kind"] not in ("buff", "nerf")}  # reworks, behaviour changes
        nerfed = {i for i, c in kinds.items() if c["kind"] == "nerf"}
        reworked = changed_enchantments(behavior, h["catalog"], build_catalog)
        if reworked is None:
            print(f"  {h['version']}: skipped (no enchantment catalog to compare)")
            continue
        enchants = {k: v for k, v in h["enchants"].items()
                    if k.partition("|")[0].removeprefix("ENCHANTMENT.") not in reworked}
        old_e = sum(v[0] for v in enchants.values())
        e_scale = min(1.0, cur_enchant_runs / old_e) if old_e else 0.0
        older_enchants.append((enchants, card_trait_map(fetch_catalog(h["catalog"], "cards")), dropped, older_w * e_scale))
        n_pairs = n_nerf = 0
        scales = []
        for key, t in h["tables"].items():  # compact format (build_older_history.compact)
            char, _, party = key.partition("|")
            if char not in official or t["runs"] <= 0:
                continue
            ps = pair_stats[(char, party)]
            cap = min(1.0, cur_runs.get((char, party), 0.0) / t["runs"])  # at most as many runs as the current data
            tw = older_w * cap
            scales.append(cap)
            if tw <= 0:
                continue
            ps.runs += t["runs"] * tw
            ps.wins += t["wins"] * tw
            ids = t["ids"]
            ok = [i not in dropped and i in owner for i in ids]
            for i, v, keep in zip(ids, t["items"], ok):
                if not keep:
                    continue
                s_ = ps.items[i]
                for k in range(3):
                    s_[k] += v[k] * tw
            for ia, ib, *v in t["pairs"]:
                if not (ok[ia] and ok[ib]) or v[0] * tw < 1.0:  # can't matter at this weight
                    continue
                a, b = ids[ia], ids[ib]
                s_ = ps.pairs[(a, b)]
                for k in range(3):
                    s_[k] += v[k] * tw
                n_pairs += 1
                if a in nerfed or b in nerfed:
                    pn = ps.pre_nerf.setdefault((a, b), [0.0, a if a in nerfed else b])
                    pn[0] += v[0] * tw
                    n_nerf += 1
        print(f"  {h['version']} x{older_w:.3f}, capped to x{min(scales, default=0) * older_w:.3f}-x{max(scales, default=0) * older_w:.3f}: "
              f"{n_pairs:,} pairs used ({n_nerf:,} with a since-nerfed item), {len(dropped)} reworked cards/relics left out"
              + (f", enchantments {', '.join(sorted(reworked))}" if reworked else ""))

    characters = {}
    for (char, party), s in sorted(stats.items()):
        table = characters.setdefault(char, {})[party] = s.finish(no_pair)
        if (char, party) in pair_stats:
            pf = pair_stats[(char, party)].finish(no_pair, linked)
            table["pairs"], table["pair_additivity"] = pf["pairs"], pf["pair_additivity"]
            table["combos_found"] = pf["combos_found"]
        prev = previous.get((char, party), {})
        table["previous_items"] = {i: [round(n, 1), round(w, 1), round(e, 1)] for i, (n, w, e) in sorted(prev.items()) if n > 0}
        print(f"  {char:12} {party:5}: {table['runs']:7,.0f} runs, baseline {table['baseline']:.1%}, "
              f"{len(table['pairs'])} items with combos, {len(table['events'])} event options, "
              f"{len(table['potions'])} potions")

    guide = enchant_guide([t for parties in characters.values() for t in parties.values()],
                          fetch_catalog(build_catalog, "cards"), older_enchants)

    # Compact cross-character runs: item ids -> indexes into one shared list.
    index: dict[str, int] = {}
    compact = []
    for char, party, win, weight, items in cross_runs:
        compact.append([char, party, int(win), weight, [index.setdefault(i, len(index)) for i in items]])

    result = {
        "schema": SCHEMA,
        "enchant_guide": guide,
        "potion_guide": potion_guide(potion_swaps, potion_rooms),
        "card_sources": card_sources(event_cards),
        "count_combos": count_combos.finish(),
        "status": "wip",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "game_version": version,
        "sources": source_info,
        # Newest patch: how each changed card/relic changed. The mod uses this with
        # previous_items and min_current_runs to show A* and a note.
        "patch": {"version": build_catalog, "previous": prev_catalog, "changes": patch},
        "settings": {
            "brackets": {f"{m}:A{a}": w for (m, a), w in sorted(BRACKETS.items())},
            "shrink_item": SHRINK_ITEM, "shrink_pair": SHRINK_PAIR, "min_pair_runs": MIN_PAIR_RUNS, "min_z_linked": MIN_Z_LINKED, "always_together": ALWAYS_TOGETHER,
            "min_combo": MIN_COMBO, "min_z": MIN_Z, "top_partners": TOP_PARTNERS, "version_weights": VERSION_WEIGHTS,
            "abandoned_weight": ABANDONED_WEIGHT, "reroll_weight_solo": REROLL_WEIGHT_SOLO,
            "reroll_weight_multi": REROLL_WEIGHT_MULTI,
            "reroll_after_first_combat": sorted(REROLL_AFTER_FIRST_COMBAT),
            "min_current_runs": MIN_CURRENT_RUNS, "uses_previous": sorted(USES_PREVIOUS),
            "shrink_encounter": SHRINK_ENCOUNTER,
        },
        "characters": characters,
        "cross_items": list(index),
        "cross_runs": compact,
    }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(args.out, "wt", encoding="utf-8") as f:
        json.dump(result, f, separators=(",", ":"))
    print(f"wrote {args.out} ({args.out.stat().st_size / 1e6:.1f} MB, {len(compact):,} cross-character runs) "
          f"in {time.time() - t0:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
