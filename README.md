# codexTiers server (WIP)

Repository: https://github.com/Seglats/StS2TierCalc. The mod lives in its own repository and downloads
the files this one publishes. Commands below run from this folder.

> **Work in progress.** The method, thresholds and file format will change.

Builds the data file the codexTiers mod downloads. For each official character, separately for
**single player** and **multiplayer** (2–4 players all count as multiplayer), it holds:

- **base stats** for every card and relic (runs that ended with it, and how many of those were won);
- **combos**: pairs of cards/relics that win more (or less) together than each one alone predicts;
- **cross-character runs** in compact form, so the mod can score mixed-character pairs on demand.

The same command runs locally and daily in the GitHub Action (`.github/workflows/build-data.yml`, below). The mod then downloads one small
file instead of every player hitting Spire Codex.

## Running it

```sh
python3 build_combos.py                       # newest game version on the site
./build.sh                                           # data, then the mod (deployed to the game)
python3 build_combos.py --version v0.115.0    # a specific version
python3 build_combos.py --version v0.115.0 --dump some-file.jsonl.gz   # local dump, no download
python3 build_combos.py --max-runs 5000       # quick test
python3 build_combos.py --no-topup            # newest version only, no older top-up
python3 build_history.py                      # only update the card/relic history
python3 build_history.py --rebuild            # rebuild the history from every version
python3 build_picks.py                        # what strong players pick (out/picks.json.gz)
```

- Needs only Python 3.10+, with no extra packages.
- Output goes to `out/combos.json.gz`. Run dumps are cached in `.cache/` and downloaded
  again only when the site rebuilds them (checked by sha256). Both folders are git-ignored.
- `./build.sh` (repo root) runs this and then builds the mod, which bundles the file and deploys it.
- A build for v0.115.0 reads four versions (1.3 GB of dumps, about 80k weighted runs) and writes a
  1.0 MB file. Each dump is read in its own process, in parallel: about 65 s the first time. Parsed
  runs are cached in `.cache/parsed/` (about 210 MB) until the dump or the reading settings
  change (`PARSE_VERSION`), so later builds take about 25 s, almost all of it counting.

## Enemy info (`build_enemies.py`, for the in-combat "i" button)

`python3 build_enemies.py` writes `out/enemies.json.gz`, published and bundled with the mod like the
tier data (`./build.sh` runs it too). It reads the Slay the Spire 2 enemy pages of the
**Slay the Spire Wiki** (https://slaythespire.wiki.gg, content **CC BY-SA 4.0**, credited in the
mod's panel) through the MediaWiki API: one request to list the pages that use `{{Enemy Infobox}}`
and then the page sources 50 at a time (2 requests for the 75 pages), cached in `.cache/wiki`
for 2 days. Players never contact the wiki.

Per enemy (matched to the game's monster id by name, or the page's `CODEname`): HP and Ascension HP,
moves (intent and effect), the wiki's pattern description, the page's Notes, and the turn-by-turn
damage schedule where a page has one. Ascension values become `{asc:9|11|13}` tokens that the mod
resolves for the run (HP from A8, damage from A9). Left out on purpose: Useful Cards, Trivia,
dialogue, animations. 103 of 117 game monsters have a page; the rest (Osty, Byrdpip, Battle
Friends, Decimillipede segments, The Adversary, ...) fall back to Spire Codex data in the mod.

## Data source

- The public run export from [Spire Codex](https://spire-codex.com) (`/api/exports/runs/manifest`
  and the per-version static files). Only the static files are used, because they are CDN files and
  cheap for the site to serve.
- The card and relic catalog (`/api/cards`, `/api/relics`, `/api/characters`) says which character
  owns each item. Not every run version has a catalog (v0.111.1 has runs but no catalog); then the
  newest older catalog is used (v0.111.0).

## Card and relic history (`history/`, committed)

`build_history.py` keeps our own record of how every card and relic plays in each version, so
older-version runs can be used safely. `build_combos.py` runs it first.

- **`items.json`**: for each card/relic, its values and the version they apply from. A new entry is
  only added when something changes.
- **`CHANGES.md`**: readable changes per version, newest first.

| | recorded values |
|---|---|
| cards | cost, X-cost, star cost, type, target, keywords (Exhaust, …), buffs/debuffs applied with amounts, every number in the shown text (base and upgraded) |
| relics | rarity, pool, the names of the values its text uses (`{StrengthPower}`, `{Energy}`, …), every number in the shown text |

Values are compared, not field names, because Spire Codex sometimes changes how a card is stored
without the card changing (v0.113.0 moved Twin Strike's hit count from `hit_count` into `vars`).

- The first build reads every version on the site once (75 small requests, ~25 s). After that only new
  versions are added, and the newest version is always recorded again (betas still change).
- **When topping up from an older version**, every card/relic that changed between that version and
  the build's version is removed from those older runs, so it only counts with the version it plays
  like now. Unchanged items still get the extra data. The output lists the ignored items per source.
- **Wording-only changes are not counted** but are listed under *check by hand* in `CHANGES.md`. In
  v0.115.0 that list has three real changes: Compost ("an enemy dies" → "anyone dies"), Dislike You
  ("Shots this turn" → "the next Shot") and Ki Verse (no longer "this turn"). Their older runs are
  still used. If one matters, add it to a manual list (not built yet).

## Method

For one character and one party size (single player or multiplayer), everything in log-odds
(`logit`), with `e_a` the item's expected win rate (see the next section) and `e_ab` the pair's (the
expected rate at the floor the later of the two was added):

| step | formula |
|---|---|
| single item lift | `lift_a = logit((wins_a + e_a·50) / (runs_a + 50)) − logit(e_a)` |
| expected pair | `expect = logit(e_ab) + lift_a + lift_b` (what A+B win if they don't interact) |
| observed pair | `p_ab = (wins_ab + sigmoid(expect)·200) / (runs_ab + 200)` |
| combo | `logit(p_ab) − expect` (> 0 means better together) |

An earlier version compared pairs with each item's *raw* win rate. That made every combo negative:
an item in the final deck wins more mostly because it was picked up late in a run that went far, so
two late items always did worse together than "each alone" predicted. Lifts over the expected rate
remove that; after the fix about 20 items per table keep a combo, both positive and negative
(Ironclad single player: Rupture + Blood Wall, Juggernaut + Pillage).

**Card text as a prior (`mechanics.py`).** A pair whose card text links it (a source and a payoff of
the same mechanic: True Grit + Feel No Pain, Storm + Thunder) is plausible before looking at the data,
so it needs only `MIN_Z_LINKED` = 1.5 standard errors instead of 2.5. The combo's size still comes
only from the win rates. Such pairs carry the mechanic as a 4th field (`["CARD.X", combo, runs, "Exhaust"]`),
which the hover tips show. About two thirds of the kept pairs are linked.

**Lower Ascensions for combos, enchantments and upgrades.** These also use standard-mode A0–A7
runs at half weight (`PAIR_BRACKETS`), which roughly doubles their data; they are compared with runs
of their own Ascension (their own `ReachTable`). Tiers, events and potions still use only A8–A10.

**Additivity.** "No interaction" would mean two items' lifts add up fully, but in the data they add
up to less (two cards weak alone are not twice as bad together, two strong ones not twice as good).
With full addition nearly every pair of weak cards became a "combo" and every pair of strong ones a
clash (Fool: 247 combos, 82% of the positive ones two weak cards). The factor is fitted per table
over all pairs (`pair_additivity` in the output, 0.88-0.93), and a combo is what is left beyond it.

**At most 60 combos per character and party** (`MAX_COMBOS_PER_TABLE`, the strongest by size;
`combos_found` in the output has the count before). Package characters pass far more pairs than the
others (Fool solo: 173, its Melody and arrow cards are weak alone and good together); this keeps their
standout combos in line with the other characters instead of every pair inside a package.

**Older versions for combos and enchantments (recency decay).** `build_older_history.py` reads the
releases from v0.107.1 that the daily build doesn't read itself, once, and saves compact per-version
counts in `history/older/<version>.json.gz` (committed, ~26 MB): combo counts per character and party
and enchantment counts. Pairs that can't matter at their version's weight are pruned (seen 10+ times
and count x weight >= 1), so the oldest versions shrink the most. The daily build adds them:

- Each older version counts at most as much as the current data (per character and party; a huge
  old version like v0.107.1 can't dominate), then its recency decay on top: the first older version
  `VERSION_WEIGHTS[-1] x OLDER_DECAY` (0.3 x 0.8 = 0.24), each older one 0.8 times the next newer one.
- Changes since that version (`build_history.classify_changes`): buffed cards/relics keep their old
  combos; nerfed ones keep them but weakened, by up to half in proportion to the share of the pair's
  runs from before the nerf, and marked so the mod says so; reworked ones (rework, changed
  behaviour, relics changed) are left out with all their pairs.
- Checked: of combos significant in v0.107-v0.111, 79% point the same way in v0.113-v0.115 (54% for
  noise pairs), strength correlation ~0.5. Combos with few current runs that old data doesn't
  support drop out; well-supported ones (often linked by card text) come in.
- The GitHub Action runs `build_older_history.py` before each build: when a new patch pushes a
  version out of the daily window, it is saved the same way (its dump is still in the cache).

### Single items: compared with runs that got as far

An item picked up on floor 30 only exists in runs that reached floor 30, and those win far more often
than the average run. Without a correction nearly every relic scored S (Ironclad single player:
Whetstone 34.6% vs a 15.7% average). So for every item the server also stores **expected wins**: for
each run with the item, the win rate of runs (same character and party) that reached the floor it was
added on (`floor_added_to_deck`, `ReachTable` in the script), in the same difficulty bracket. The mod scores against `expected / runs`
instead of the table average. After this, Ironclad single-player relics spread out as 8 A, 33 B,
65 C, 41 D and 8 F.

### Thresholds (tuning, in `build_combos.py`)

| setting | value | why |
|---|---|---|
| `VERSION_WEIGHTS` | 1.0, 0.5, 0.4, 0.3 | the newest version and the three releases before it, all runs of each. Pre-releases newer than the latest release (e.g. v0.116.0-rc.1 and rc.2 while 0.116.0 is not out) are all read at the first weight and the latest release becomes the "previous" one; pre-releases older than a release (v0.113.0-rc.8) are skipped; a run from the previous version counts 0.5, and so on. Older versions leave out every card/relic changed since |
| `SHRINK_ITEM` / `SHRINK_PAIR` | 50 / 200 | pair shrinkage is strong because ~100k pairs are tested |
| `MIN_PAIR_RUNS` | 30 | pairs seen less often are skipped |
| `MIN_Z` | 2.5 | combos within 2.5 standard errors of "no interaction" are dropped: pure luck makes a pair look that strong about 1 time in 80, and ~100k pairs are tested |
| `MIN_COMBO` | 0.05 | tiny effects are dropped |
| `TOP_PARTNERS` | 50 | strongest partners kept per item |
| `UBIQUITOUS` | 80% | items in more runs than this (starter cards/relics) get no pairs |

### Abandoned runs count as losses

About 20% of standard runs are abandoned (7,156 of 36,392 in v0.115.0), and they all count as losses.
If they were skipped, a weak start would only be measured in the runs where the player kept it, so it
would look better than it is.

| kind | how it is detected | counts as | setting |
|---|---|---|---|
| reroll, single player | abandoned before the first combat (`monster`/`elite`/`boss` in `map_point_history`) | **0.9** of a loss | `REROLL_WEIGHT_SOLO` |
| reroll, multiplayer | same, with more than one player | a full loss | `REROLL_WEIGHT_MULTI` |
| reroll after the first combat | abandoned after exactly one combat while holding a relic in `REROLL_AFTER_FIRST_COMBAT` | same as a reroll above | `REROLL_AFTER_FIRST_COMBAT` |
| any other abandon | abandoned after at least one combat | a full loss | `ABANDONED_WEIGHT` |

`REROLL_AFTER_FIRST_COMBAT` lists starting relics whose value is only known after the first combat's
card reward, so players reroll after seeing it. It currently holds **Silken Tress** ("Enchant all cards
in your first card reward with Glam"); 100 of the v0.115.0 rerolls come from it.
Candidate to add later: **Silver Crucible** ("The first 3 card rewards you see are Upgraded").

Rerolls are common in single player (2,871 of the 7,156 abandons have no combat at all; after that the
count drops to about 400 per combat), so they count slightly less than a real loss.

### Newest patch: nerfed, buffed, reworked (A* tiers)

`build_history.classify_changes` labels every card/relic that changed in the newest patch, from its
structured values (not its wording):

| kind | rule | example (v0.115.0) | data used |
|---|---|---|---|
| `nerf` | only worse: cost up, a value down, a bad keyword added (Exhaust, Ethereal), a part removed | Salvo 12 → 10 damage (v0.113.0) | previous patch while new data is short |
| `buff` | only better | Twin Shot 7 → 8 damage | previous patch while new data is short |
| `rework` | worse **and** better | Sow cost 1 → 2, damage 8 → 12 | previous patch while new data is short |
| `changed_behavior` | type or target changed, or a part removed **and** a new part added | Fear Attack → Skill; Tune lost draw, gained the Tune power | **never** previous data: new data only, else `?` |
| `changed` | values changed but the direction can't be told | relics (no named values), e.g. Brilliant Scarf 5th → 6th card | previous patch while new data is short |

"Better" goes by the value's name: higher is better, except names in `WORSE_WHEN_HIGHER` (cost, HP
loss, …). An upgrade `cost` is the cost it sets, not an amount added. Unknown keywords count as
changed behavior.

In each table, a changed item with fewer than `MIN_CURRENT_RUNS` (150) runs since the patch is
"not enough data yet". The mod then shows its previous-patch tier with a star (`A*`) and a note,
e.g. *"Nerfed in newest patch, not enough data for where it lies now"*. A `changed_behavior` item
shows only new data.

Previous-patch data comes from the previous version's run file. It is read for this even when the
newest version alone has enough runs overall (skipped with `--no-topup`). In v0.115.0, 21 of the 27
changed cards are under 150 runs in at least one table.

## Event options and potions

Both come from `map_point_history` (every map point lists each player's choices).

**Event options** (`events`): every option a player picked, keyed by the game's text key
(`TRASH_HEAP.pages.INITIAL.options.DIVE_IN`), counted once per run with `[runs, wins, expected_wins]`,
where expected is the win rate of runs that reached that floor (same as items).

Runs that take events win a little *less* than runs that got as far (in v0.115.0 nearly every option
scored D): weaker decks route to `?` rooms instead of elites. So the mod does not tier an option by
its absolute numbers but **against the other options on the same event page**: the page's average
over/under-performance is added to each option's expected rate, so 50 (C) is the average choice
there and the best option stands out ("Usually the best choice here"). Pages with only one option in
the data get no badge.

**Ancient relics** (`ancients`, key `"NEOW|RELIC.GOLDEN_PEARL"`): relics chosen at each Ancient (Neow,
Pael, Tezcatara, … and the act-end Ancients that replace boss relics). An Ancient's relics are only
ever offered against each other, so on an Ancient's screen a relic is tiered against **that Ancient's
average pick**, the same way as event options. Elsewhere (collection, shop) the relic's normal tier
is shown.

**Potions**, two numbers:

- `potions`: potions **taken** (picked from a reward or bought), `[runs, wins, expected_wins]` by the
  floor they were first taken on. This is the tier: does taking it help the run?
- `potion_fights`: fights a potion was **used** in, `[fights, fights lost, expected losses]`. A fight
  is lost when the run ended there (not abandoned). Expected losses compare with **other potions used
  in the same encounter** (`EncounterLoss`, shrunk toward the room type's rate with
  `SHRINK_ENCOUNTER` virtual fights), not with all fights, because potions are drunk when a fight is
  going badly. Shown as a tooltip line, not the tier: it still reflects *when* players drink a potion.
  Fairy in a Bottle triggers by itself when you would die, so it "loses" 32% of its fights vs 15%;
  Speed, Dexterity and Fortifier are drunk in emergencies and look worse for the same reason.

Not done yet for these: balance changes between versions are only tracked for cards and relics, so
events and potions from older top-up versions are always counted.

## Rarity and Foul Potion (client)

- Each card, relic and potion is shrunk toward the average result of its own rarity (capped at ±5pp), not toward "no effect", so rarity is part of the tier. Ancient cards and relics count as rare.
- Starter, curse and quest cards are kept out of the card ranking pool (nobody picks them from a reward).
- Rarity balance, **compendium only** (no run in progress): a card's strength mixes its rank among all cards (75%) with its rank among cards of its own rarity (25%), so being rare doesn't by itself put it far above the commons beside it. During a run (rewards, shop, deck) the tier is the plain rank among all cards, so the choice in front of you is graded as it is; the rare-only reward balance (rank among rares 50%, no rare below D) is off too.
- Shop: the usual price counts half (it is set by rarity, which the tier already has); a price above or below the usual one counts in full.
- Combo and upgrade tips are only shown outside fights.
- Foul Potion gets no tier: it is mostly thrown at the Merchant for 100 Gold, so it depends on the map. A hover tip says so instead.

## Packages (analysis only, `analysis/packages.py`)

Mechanic groups (self-damage, Exhaust, orbs, Stars, Melody, ...) measured as a whole: how much more
sources help when a payoff is also held. Not used for tiers or tips: a class's core mechanic always
"scales" (Regent Stars +34pp, Fool Melody +12.5pp, Defect orbs +15pp with 3+ sources), which says the
main build works rather than pointing out a combo. Notable non-results: self-damage, Strength +
multi-hit, Strikes, Sly/discard, Doom and Souls did not get better with more sources. Card removal is
not measured yet (shop/event removals aren't items).

## Picked vs skipped (`offered_picked` / `offered_skipped`)

Every card offered in a card reward, once per run: taken (at the floor taken) or skipped (first
offer), each compared with runs reaching that floor. "Picked vs everyone" flatters cards offered to
runs already doing well: Ironclad Demon Form +11.8 points when taken, but +10.8 when skipped, so
taking it is worth ~+1. The mod ranks cards on half their result vs everyone and half taken minus
skipped (shrunk toward the first with 100 virtual runs, so rarely offered cards keep their usual
tier), and shows both in the tooltip. Low pick rates (Havoc 7%) mean the players who take it chose
it for their deck, which this can't fully separate.

## Strong players (`build_picks.py`, `out/picks.json.gz`)

Spire Codex groups A10 runs by the player's lifetime win rate (30%+, 50%+, 75%+, 5+ claimed runs).
Our run export has no player ids, so we can't build those groups; `build_picks.py` reads Spire
Codex's own tables instead (`/api/runs/metrics/{cards,relics}?bracket=solo:wr75&character=...`, about
60 small requests a day) and keeps only how often each card/relic was **taken when offered**, per
group and character, with all A10 players as the reference. One table per group in a separate file,
so a failed download never blocks the main build.

Win rates in those groups are too thin to grade with (wr75 Ironclad: 541 runs, 161 of 230 cards C),
but pick rates are clear: strong Ironclads take Burning Pact, Feel No Pain and Dark Embrace more often
than A10 players overall, and Molten Fist, Perfected Strike and Bludgeon less (Demon Form: 24% vs 27%).
The mod compares each group's pick rate with the reference in log-odds (each group shrunk with 30
virtual offers at the reference rate, rates clamped to 5-95% so 0% vs 1% isn't a gap), weights
75%+ ×4, 50%+ ×3, 30%+ ×2, and shifts the card's win rate by 0.04 per log-odds, capped at ±4 points.
The shift is part of every card's ranking score, so tiers stay balanced, and the tooltip shows the
pick rates.

### High risk, high reward (`risk` in `picks.json.gz`)

Items that do worse than average for players under 30% lifetime win rate (all A10 runs minus the
30%+ group) but better than average for players above 50%: hard to use well. Lifts are each group's
win rate with the item against the group's own, in log-odds, shrunk with 10 virtual average runs
(raw win rates, but both groups share that bias, so the difference mostly cancels it). ~400 items are
tested per character, so an item is flagged only at z >= 3.5. The all-characters result combines the
per-character ones (inverse-variance weights): testing on the all-characters table compares a Silent
card with every character's win rate, and the character mix differs between the skill groups.

First build (2026-12-19): nothing per character (closest: Fishing Rod for Silent z 2.8, Crescent
Spear for Regent z 2.9); all characters: Fishing Rod (-0.26 under 30%, +0.10 above 50%, z 3.6).
The log lists the closest candidates each day.

## Potions players keep (`potion_guide`)

Run files list potions taken, bought, used and thrown away per floor, so each player's belt is
rebuilt floor by floor (potions made by cards, relics or events aren't listed, so they're missing).
All characters, A8+:

- `elo`: when a player throws a potion away and takes another on the same floor, the new one beat
  the old one. Bradley-Terry ratings as Elo (0 = average; 5 virtual games against an average potion
  each): Fairy in a Bottle, Orobic Acid and Power Potion are kept, Speed Potion, Stable Serum and
  Flex Potion thrown away. It agrees with how often each is thrown away (2-5% vs 20-32%). The mod
  shifts every potion's score by 0.7 points per 100 Elo (pulled toward 0 with 50 virtual swaps,
  capped at ±4), since taken-vs-expected win rates of potions are noisy.
- `rooms`: per room type, fights entered holding the potion and fights it was used in. The mod's
  tip says whether players use it freely or save it (Mazaleth's Gift: 2% of normal fights, 65% of
  bosses). How long a potion is held hardly differs between potions (3-5 floors), so it isn't used.

## Cards from one event option (`card_sources`)

Cards gained on a floor where an event option was picked are counted per option. A card that gets
80%+ of those gains (30+) from one option comes from it: Spoils Map from The Legends Were True →
Nab the Map, Byrdonis Egg, Mighty Weapon/Shield, Ultimate Strike/Defend, ... Options that give many
different cards (more than 3; Reflections duplicates your deck, Trash Heap grabs a random card)
are nobody's source. The mod shows the option's tier on these cards, since the choice was the
option; curses keep their own tier (ranked among curses, never above A), and the starting curse
(Ascender's Bane) gets none.

## Count combos (`count_combos`)

Some items do better the more cards of a kind the deck has: Mummified Hand and Game Piece with
Powers, Perfected Strike and Strike Dummy with cards containing "Strike". No single card is their
partner, so pairs miss them. For every card and relic (not starters, curses or statuses) and every
kind (Powers, Attacks, Skills, Strike cards), runs that added the item are compared with runs that
held as many cards of that kind at the same floor (with or without the item). The slope is the win
chance per extra card beyond that. Counts are copies in the deck as it was entering the floor the
item was added on: rebuilt from the final deck plus `cards_removed` and `cards_transformed`, so a
Strike removed later still counts before that. Copies of the item itself are left out. Items whose
runs all held about the same count (standard deviation under 0.5 cards, e.g. Neow relics on floor
1) get no slope. All characters are pooled.

Every item is tested; card text is only a guide, like linked pairs. An item whose text names the
kind ("Whenever you play a Power") needs z >= 2; any other item needs z >= 3.5 (about 2,000 tests,
so about one false hit). Slopes are shrunk toward zero as if 200 more runs showed none.

The mod counts your deck's cards of that kind and shifts the item by slope x (your count - the
average count when runs took it), at most 5 cards either way, as part of its synergy (same cap as
pair combos). The tip says e.g. "Better with your 4 Powers: +2.1% (runs that took it had 1.9 then)".

## Multiplayer tiers (client)

Multiplayer has far fewer runs per character, so a card with ~100 multiplayer runs could be S on luck
(Grand Finale: +10pp in multiplayer, -8pp solo). In multiplayer a card's or relic's score is 30%
multiplayer and 70% singleplayer, for items with data in both; items only multiplayer has keep their
multiplayer score. Ranking, Act 1 and the shop all use the blend (Grand Finale: S -> B).

## Combos with what you hold (client)

An offered item's combos and clashes with the cards and relics you hold shift its tier (capped at
1.0 log-odds). Pair combos only count from Act 2 on: in Act 1 the deck isn't built yet, and a card
taken to survive one fight shouldn't make every card that clashes with it an F. From Act 2 on,
combos and clashes are each scaled by how many held cards point that way, n/(n + 2): one card counts
a third, two half, four two thirds. A Power counts as two cards: it works every fight once
played, so it says more about where the deck is going. Example (Silent multiplayer): Leading Strike with one Deadly
Poison went from C to F in the shop; now -0.05 instead of -0.15, so C (D at full price).

## Upgrades (`upgraded` / `not_upgraded`)

Per card, runs whose copy ended upgraded (expected rate at the floor it was upgraded on, from
`upgraded_cards`) and runs whose copy did not. Every upgrade looks good (runs that upgrade more got
further), so the mod compares each card's gain with the average card's (about +9pp) and pulls cards
with few runs toward that average (100 virtual runs). ±3pp or more: "Worth upgrading" / "Not worth
upgrading", else "Normal upgrade"; shown as a hover box on cards that can still be upgraded. Cards
with fewer than 20 runs on either side get nothing. Ironclad single player, best: Stoke, Stone Armor,
Havoc, Pyre, Burning Pact, Vicious; worst: Anger, Bully, Headbutt, Molten Fist, Twin Strike.
`analysis/upgrades.py IRONCLAD solo` prints the full list.

## Act 1 tiers

Cards added during Act 1 are also counted on their own (`items_act1`, same `[runs, wins, expected]`).
While the player is in Act 1 the mod ranks cards among Act 1 picks; Acts 2 and 3 use the normal
tier from all picks. Act 1 has roughly 110-420 runs per typical card (single player is the low end),
so each card is shrunk toward its *overall* result (100 virtual runs) rather than toward average.

## Enchantment guide (`enchant_guide`)

Which card to enchant. Per card and character the data is thin (most cards have under 20 runs), so:

- Enchantments are grouped by what they do (`ENCHANT_GROUPS`): strength-like damage (Sharp,
  Momentum, Vigorous), damage % (Instinct, Corrupted), Replay (Spiral, Glam), Innate/Retain,
  extra Block, first-play bonus (Swift, Sown), cost change, and single ones (Perfect Fit, Imbued,
  Soul's Power, Goopy, Clone, Inky). Tezcatara's Ember is left out: the game picks the card.
- Each group has one card trait we expect to matter: hits (strength-like), total damage (damage %),
  type and cost (most others), cost (cost change). `card_traits` gives every card's trait values.
- Runs are pooled over all characters and parties, per trait value (`buckets`), and compared with
  the group's average pick. Card+enchantment pairs with 100+ runs are kept on their own (`cards`).
- Counted: cards the player enchanted (`cards_enchanted`) and cards picked already enchanted
  (Silken Tress's Glam rewards and the like), A8+ and A0–A7.
- Older versions (`history/older/`, see "Older versions" above) count with the same recency decay
  as combos. They always count for the trait
  buckets, with each card's type/cost/hits as it was in that version (the general lesson holds
  across reworks), and per card only if the card plays the same now (`build_history`).
  `history/enchantments.json` (committed, updated by the daily build) records how each enchantment
  works per version (text, what it applies to, stacking); an older version's results for an
  enchantment that works differently now are left out (Inky lost its +1 damage in v0.111.0).
  Wording-only changes ("Strike, Defend" -> "Strike or Defend") don't count.
- In the mod, a card offered already enchanted gets a small bias from these numbers (its own when
  20+ runs, else its trait's), capped at ±2 win-rate points.
- What the data says (v0.113-v0.115): Replay on Powers +12-16 points; extra Block on Attacks
  +4-10; strength-like damage only slightly favours 3+ hits; damage % shows no clear size trend.
- Relics that enchant cards (Gnarled Hammer, Kifuda, Tri-Boomerang, Punch Dagger, Royal Stamp,
  Electric Shrymp, Pael's Growth, Beautiful Bracelet, Pael's Claw) are shifted in the mod by how
  well the player's deck fits: the best N eligible cards when the player chooses, the average
  eligible card when it's random, capped at +-5 win-rate points; no eligible card costs the most.
  Mystic Lighter is not adjusted: its lift over runs without it is +10 to +22 points whether the
  deck has 0 or 4+ enchanted Attacks (no trend).

## Excluded data: remember to revisit

These are left out on purpose. Each entry says **where** it is excluded, so it can be added back later.

### Runs left out completely

| what | why | to revisit |
|---|---|---|
| everything except **standard A8–A10** and **Dread** (A0–A7, Blitz, Daily, …) | lower ones play too differently. A9 counts ×0.85 and A8 ×0.7 (`BRACKETS`) | — |
| modded characters | not in the game catalog | — |
| modded potions and events | not in the game catalog | — |
| runs with modded cards or relics | ids no official catalog knows (e.g. `CHAOS_CARD048`); ~5% of runs. Before this they were ranked too, filling the middle of every pool and pushing slightly-below-average cards to F | — |

### Items left out of **combos only** (still in their own win rate)

| what | why | to revisit |
|---|---|---|
| **curses** (e.g. Ascender's Bane) | not picked by the player; Ascender's Bane mostly tracks the Ascension level, so its pairs measure "which Ascension" instead of a combo | could split by Ascension instead |
| **status cards** | come from enemies | — |
| **quest cards** (e.g. **Spoils Map**) | leave the deck once the quest is done, so still holding one at the end means the run ended early: every pair with it looked terrible | could use "was in the deck at any point" from `map_point_history` instead of the final deck |
| starter cards/relics (in > 80% of runs) | in almost every deck, so pairs say nothing | — |

### Items that should probably also be handled (not done yet)

The base win rate (the single-item numbers) has the same problem for these, because the mod's tier for
Spoils Map or Ascender's Bane also comes from the final deck:

- **Spoils Map / quest cards:** their own win rate is too low for the same reason (completed quests
  are gone). Fix: count "ever held" instead of "held at the end".
- **Ascender's Bane:** its win rate is mostly the Ascension level's win rate.
- **Cards removed or transformed during the run:** not counted at all, because only the final deck
  is read.

## Known limitations

- Only the **final** deck and relics are used. Cards removed, transformed or used up along the way are
  missed. `map_point_history` has the full history; using it is the next big improvement.
- **All difficulties share one table**, but each run's expected wins come from runs of its own
  difficulty (`ReachTable` per bracket), so items common in easier A8/A9 runs or harder Dread runs
  are not flattered or punished for it. The win/loss counts themselves are weighted by `BRACKETS`.
- A normal build reads four versions: for v0.115.0 that is v0.114.0 (569 MB), v0.113.1 (455 MB) and
  v0.113.0 (135 MB) as well, one-time downloads cached in `.cache/`. `--no-topup` reads only
  the newest. Balance changes to *other* cards in between (the meta) are not corrected for, only the
  item's own changes, which is why older versions count less.
- **Single player and multiplayer are separate tables**, because they win very differently
  (Ironclad 15.8% solo vs 26.6% multiplayer in v0.115.0). With the newest version alone that is
  only 1,000–2,200 runs per table, so few combos pass `MIN_Z` without the older versions.
- Upgraded and unupgraded cards are counted together here (the mod scores upgraded cards from the base
  card for now).
- Combos are pairs only. Three-way synergies show up only as several pairs.

## Output format (`combos.json.gz`, schema 7)

```jsonc
{
  "schema": 6, "status": "wip", "generated_at": "…", "game_version": "v0.115.0",
  "sources": [{"version": "v0.115.0", "player_runs": 17469, "weight": 1.0, "abandoned": …, "rerolls": …,
               "catalog": "v0.115.0", "ignored_changed_items": []}],
  "patch": {"version": "v0.115.0", "previous": "v0.114.0",
            "changes": {"CARD.SOW": {"kind": "rework", "details": ["cost 1 → 2", "damage 8 → 12", …]}, …}},
  "settings": { …, "min_current_runs": 150, "uses_previous": ["buff", "changed", "nerf", "rework"] },
  "characters": {
    "IRONCLAD": {
      "solo":  {"runs": …, "wins": …, "baseline": 0.158,
                "items": {"CARD.BASH": [runs, wins, expected_wins], "RELIC.VAJRA": [runs, wins, expected_wins], …},
                "pairs": {"CARD.IMPERVIOUS": [["RELIC.ORICHALCUM", combo, runs], …], …},
                "previous_items": {"CARD.SOW": [runs, wins, expected_wins], …},   // previous-patch stats of changed items
                "events": {"TRASH_HEAP.pages.INITIAL.options.DIVE_IN": [runs, wins, expected_wins], …},
                "potions": {"POTION.FRUIT_JUICE": [runs, wins, expected_wins], …},   // taken (reward or shop)
                "ancients": {"NEOW|RELIC.GOLDEN_PEARL": [runs, wins, expected_wins], …},  // chosen at that Ancient
                "potion_fights": {"POTION.FRUIT_JUICE": [fights, fights_lost, expected_losses], …}},
      "multi": { …same shape… }
    }
  },
  "cross_items": ["CARD.X", …],                         // index table for cross_runs
  "cross_runs": [["IRONCLAD", "solo", win, weight, [itemIndex, …]], …]
}
```

## GitHub Action (`.github/workflows/build-data.yml`)

Runs daily (and on demand from the Actions tab): restores `.cache/` from the last run so unchanged
dumps aren't downloaded again, runs `build_combos.py` and `build_enemies.py`, checks both outputs,
commits `history/` changes, and uploads `out/combos.json.gz` and `out/enemies.json.gz` to the `data`
release (`https://github.com/Seglats/StS2TierCalc/releases/download/data/<file>`), creating it on the
first run. No secrets: only the built-in `GITHUB_TOKEN`; Settings → Actions → General → Workflow
permissions must be "Read and write".
