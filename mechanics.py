"""Mechanic groups read from card and relic text: sources and payoffs of the same mechanic.

A source makes or feeds something ("Lose 2 HP", "Channel 1 Frost", "Forge 5"); a payoff gets better
with it ("Whenever you lose HP", "Evoke", "Sovereign Blade deals..."). A source + payoff pair of the
same group is a *plausible* combo. build_combos.py uses that only as a prior (a looser significance
bar for linked pairs); whether the pair is good is still decided by the win rate.
analysis/packages.py measures whole groups.

Text matching is rough: some payoffs are missed and some matches are loose. Payoff is checked
before source, so a card that is both counts as a payoff.
"""
from __future__ import annotations

import re

_TAGS = re.compile(r"\[/?[a-z:0-9]+\]")


def clean(text: str | None) -> str:
    return _TAGS.sub("", text or "").replace("\n", " ")


def _kw(x: dict, keyword: str) -> bool:
    return keyword in (x.get("keywords_key") or [])


def _hits(x: dict) -> bool:
    d = clean(x.get("description"))
    return (x.get("hit_count") or 1) > 1 or " X times" in d or "twice" in d or "additional time" in d


def _re(pattern: str):
    rx = re.compile(pattern)
    return lambda x, d: bool(rx.search(d))


def _raw(pattern: str):
    rx = re.compile(pattern)
    return lambda x, d: bool(rx.search(x.get("description_raw") or ""))


# group id -> (label, source test, payoff test); tests take (catalog entry, cleaned description)
GROUPS = {
    "self_damage": ("self-damage", _re(r"(?<!you )\b[Ll]ose \d+ HP"),
                    _re(r"(Whenever|If|each time|time) you (lose|lost) HP")),
    "exhaust": ("Exhaust",
                lambda x, d: bool(re.search(r"\bExhaust (\d|your|all|a random|it)|and Exhaust it|, Exhaust it", d)) or _kw(x, "Exhaust"),
                _re(r"is Exhausted|Exhausted a card|Exhaust Pile|cards? Exhausted")),
    "strength": ("Strength + multi-hit",
                 lambda x, d: bool(re.search(r"[Gg]ain \d+ Strength", d)) and "this turn" not in d,
                 lambda x, d: x.get("type_key") == "Attack" and _hits(x)),
    "block": ("Block", lambda x, d: (x.get("block") or 0) >= 8 or "Plating" in d,
              _re(r"equal to your Block|Whenever you gain Block|Block is not removed|gain Block from a card")),
    "vulnerable": ("Vulnerable", _re(r"[Aa]pply \d+ Vulnerable|Double the enemy"),
                   _re(r"(for each|If the enemy is|you apply) Vulnerable|Vulnerable enemies")),
    "strike": ("Strikes", lambda x, d: "Strike" in (x.get("tags") or []) and x.get("rarity_key") != "Basic",
               _re(r"containing “Strike”|Strikes")),
    "sly": ("Sly / discard", _re(r"[Dd]iscard (\d|your Hand|a card|any|all|up to|X)(?! Pile)"),
            lambda x, d: _kw(x, "Sly") or bool(re.search(r"\bSly\b|(is|are|you) [Dd]iscard(ed)?\b(?! Pile)|Whenever you discard", d))),
    "draw": ("card draw", _re(r"[Dd]raw \d+ cards?|[Dd]raw a card|[Dd]raw cards until"),
             _re(r"Whenever you draw|cards? drawn|draw a card containing")),
    "poison": ("Poison", _re(r"[Aa]pply \d+ Poison"),
               _re(r"(for each|has|with|of) Poison|Poison (on|damage)|Poisoned|triggers? Poison")),
    "shiv": ("Shivs", _re(r"Add \d+ Shivs?|Shivs? into|a Shiv"),
             _re(r"Whenever you play a Shiv|Shivs (deal|gain|cost)|for each Shiv")),
    # Defect
    "orbs": ("orbs (Channel, Evoke)", _re(r"Channel"),
             _re(r"Evoke|for each (unique|Channeled) Orb|unique Orb|passive ability|Orb Slot")),
    "focus": ("Focus + Channel", lambda x, d: bool(re.search(r"Gain \d+ Focus", d)) and "this turn" not in d, _re(r"Channel")),
    "lightning": ("Lightning", _re(r"Channel (\d+ |X )?Lightning"),
                  _re(r"Evoke Lightning|Trigger all Lightning|Lightning already|Whenever you play a Power, Channel")),
    "frost": ("Frost", _re(r"Channel (\d+ )?Frost"), _re(r"if you have Frost|your Frost")),
    "status": ("Status cards", _re(r"(Add|Shuffle) .*(Dazed|Wound|Slimed|Burn|Void)"), _re(r"Whenever you create a Status")),
    # Necrobinder
    "osty": ("Summon + Osty", _re(r"Summon \d+"),
             _re(r"Osty (deals|heals|loses|dies|has)|Osty's|If Osty|Whenever Osty|Osty Attacks")),
    "doom": ("Doom", _re(r"[Aa]pply (\d+|Doom)"),
             _re(r"enemy's Doom|applied Doom|Whenever you apply Doom|Doom already|as much Doom")),
    "souls": ("Souls", _re(r"Souls? into|into Soul|Add \d+ Souls?"),
              _re(r"play a Soul|Soul in your|create a Soul|Souls? in your Exhaust")),
    "ethereal": ("Ethereal", lambda x, d: _kw(x, "Ethereal") or bool(re.search(r"(gains|Add) Ethereal", d)),
                 _re(r"Ethereal card")),
    # Regent
    "forge": ("Forge + Sovereign Blade", _re(r"Forge \d+"), _re(r"Sovereign Blade (now|deals|gains)|Whenever you Forge")),
    "stars": ("Stars", _raw(r"[Gg]ain \{[A-Za-z]*:?starIcons|[Gg]ain \{singleStarIcon"),
              lambda x, d: bool(x.get("star_cost")) or bool(re.search(r"spend|gained this turn", x.get("description_raw") or ""))),
    # Fool
    "aim": ("Aim + Shoot", _re(r"[Gg]ain \d+ Aim|Aim X"), _re(r"Shoot an Arrow")),
    "impale": ("Shoot + Impaled", _re(r"Shoot an Arrow"), _re(r"Impaled|Whenever you Impale|Dislodge")),
    "melody": ("Melody", lambda x, d: bool(re.match(r"(Cho|Ki|Wah)\b", x.get("name") or "")), _re(r"Melod")),
    "sadness": ("Sadness", _re(r"(Add|add) \d+ Sadness|Sadness (into|to) your Hand|into Sadness"),
                _re(r"create a Sadness|Sadness you have created|Sadness in your Hand|ALL Sadness")),
}

SKIP_RARITIES = {"Basic", "Curse", "Starter"}


def members(cards: list[dict], relics: list[dict]) -> dict[str, tuple[set[str], set[str]]]:
    """group id -> (source ids, payoff ids), ids as "CARD.X" / "RELIC.Y"."""
    out: dict[str, tuple[set[str], set[str]]] = {g: (set(), set()) for g in GROUPS}
    for prefix, entries in (("CARD.", cards), ("RELIC.", relics)):
        for x in entries:
            if x.get("rarity_key") in SKIP_RARITIES:
                continue
            d = clean(x.get("description"))
            for g, (_, src, pay) in GROUPS.items():
                if pay(x, d):
                    out[g][1].add(prefix + x["id"])
                elif src(x, d):
                    out[g][0].add(prefix + x["id"])
    return out


def links(cards: list[dict], relics: list[dict]) -> dict[tuple[str, str], str]:
    """(a, b) with a < b -> group label, for every source + payoff pair of the same group."""
    out: dict[tuple[str, str], str] = {}
    for g, (src, pay) in members(cards, relics).items():
        label = GROUPS[g][0]
        for s in src:
            for p in pay:
                if s != p:
                    out.setdefault((min(s, p), max(s, p)), label)
    return out
