# steamtox

[![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/platform-linux%20%7C%20windows-lightgrey)](#quick-start)
[![Steam API key](https://img.shields.io/badge/Steam%20API%20key-not%20required-brightgreen?logo=steam&logoColor=white)](#quick-start)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![Last commit](https://img.shields.io/github/last-commit/alan-berger/steamtox)](https://github.com/alan-berger/steamtox/commits)

Tracks how toxic Steam games' communities are over time, for deciding whether to buy a
multiplayer game you'd be playing with strangers. English only.

## Quick start

```bash
git clone https://github.com/alan-berger/steamtox.git
cd steamtox
pip install -r requirements.txt

python3 steamtox.py check "deep rock galactic"   # check now and print a report
python3 steamtox.py add 730 570 548430           # watch games daily
python3 steamtox.py report                       # compare everything collected
python3 steamtox.py report 730 --examples 10     # one game, with the text that matched
python3 steamtox.py history 730 --json           # daily series, ready to graph
```

Games can be app ids, store URLs or names. Data goes in `~/.local/share/steamtox.db`
(`--db` or `$STEAMTOX_DB` to change it). Global options such as `--db` go before the command.

## Daily checks

Run `tick` from cron as an unprivileged user:

```cron
*/15 * * * * /opt/steamtox/venv/bin/python /opt/steamtox/steamtox.py -q tick
```

Each watched game gets its own slot, spaced evenly over 24 hours, and a tick checks at
most one game. Most ticks make no web requests. Checks missed while the machine was off
are caught up one per tick. A 15-minute tick covers up to 96 games.

After the first check, only topics with new replies are fetched, resuming at the first
unseen comment page. Requests are at least 2 seconds apart (`--delay`).

## What it looks for

**Forum posts**

| Signal | Example | Weight |
|---|---|---|
| Censored insult aimed at someone | "you ♥♥♥♥", "you're a ♥♥♥♥" | 1 |
| Uncensored insult aimed at someone | "your a bot", "you clowns" | 1 |
| Slur or threat that got past Steam's filter | | 1 |
| Dismissive or name-calling | "stfu", "skill issue", "those losers" | 0.5 |
| Disruption called out by others | "ragebait", "stop derailing the thread" | 0.5 |
| Thread disrupted | see below | 0.5 |

Steam replaces swearing and slurs with `♥♥♥♥`. Hearts after "you", "your" or "you're" are
assumed to be aimed at a person, except in phrases like "get your ♥♥♥♥ together" or
"you ♥♥♥♥ed up".

A thread counts as disrupted when the same two people trade 4 or more posts in a row and
at least one is hostile, or when one person posts the same message 3 or more times.

**Reviews** are searched for complaints about other players (toxicity, slurs, griefing,
being kicked) and for praise of the community.

**Cheaters** are counted in both, ignoring anti-cheat software and people saying they
didn't cheat.

## Scores

- **Toxicity**: 75% reviews, 25% forum. Reviews describe the players people actually met,
  and they separate games far better than forum posts do.
- **Cheating**: a separate score with the same weighting, because a game can be full of
  cheaters and still friendly, or the reverse.

Bands: under 25 low, under 45 moderate, under 65 high, otherwise very high. The weights
and ceilings are constants near the top of the script.

Text is stored and classified when you run a report, so changing a rule rescores the whole
history instead of putting a step in the graph. Post authors are stored only as salted
hashes, to tell people apart within a thread.

## Reading the history

Single days hold too few posts to score, so `history` scores a trailing window (28 days by
default, `--window` to change it) and also gives each day's raw counts.

Days before the first check are marked `backfilled`. They only include what was still
online and recently active at the time, so treat them as a rough guide.

## Calibration

English content, 29 December 2026. Collected through a browser and scored with the same
rules and formula, before two small wording fixes to the disruption rules.

| Game | Toxicity | Cheating | Reviews | Forum |
|---|---:|---:|---:|---:|
| Dota 2 | 82 | 3 | 76 | 100 |
| Rust | 78 | 10 | 78 | none |
| Dead by Daylight | 74 | 5 | 87 | 33 |
| Counter-Strike 2 | 51 | 94 | 58 | 31 |
| Rainbow Six Siege | 46 | 22 | 56 | 17 |
| Helldivers 2 | 32 | 5 | 28 | 42 |
| Risk of Rain 2 | 15 | 0 | 17 | 10 |
| Deep Rock Galactic | 14 | 0 | 14 | 15 |
| Terraria | 11 | 1 | 10 | 12 |
| Warframe | 8 | 1 | 8 | 8 |

The rules were tuned while looking at these games, so this shows the scores behaving
sensibly on them. It is not an independent accuracy test.

## Limits

- Forum signals are rare: only a handful of hits per few hundred posts. Moderators also
  remove posts, and anything deleted before a check is never seen.
- Patterns misread some sarcasm and jokes. Check the examples behind a surprising score.
- Derailing is mostly invisible to pattern matching. Someone wandering off topic politely
  won't be noticed.
- Very busy forums are capped at the 150 most recently active topics per check.
- A few games, such as Rust, have no Steam forum and are scored on reviews alone.
- Forum pages are parsed from HTML. If Steam changes the layout, the check records a warning.

## Tests

```bash
python3 -m unittest -v
```

## Licence

Released under the [MIT License](LICENSE).

Not affiliated with or endorsed by Valve Corporation. Steam and the Steam logo are
trademarks of Valve Corporation.
