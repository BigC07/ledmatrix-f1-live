# F1 Live

**Version 1.13.6** (2026-12-03) · by [BigC07](https://github.com/BigC07) · [Changelog](CHANGELOG.md)

A Formula 1 plugin for [LEDMatrix](https://github.com/ChuckBuilds/LEDMatrix) with **live timing
from F1's own feed**: the running order during races, qualifying and practice, flags as they
happen, and the winner and the podium when the chequered flag falls.

It is a fork of ChuckBuilds' [F1 Scoreboard](https://github.com/ChuckBuilds/ledmatrix-plugins)
1.8.6 (GPL-3.0). Everything upstream draws still works -- standings, results, qualifying, practice,
sprint, the calendar and the upcoming-race card -- and is described in
[README-upstream.md](README-upstream.md). This file covers what the fork adds. Its plugin id is
`f1-live`, so the plugin store's updates to `f1-scoreboard` never overwrite it.

## On the panel

Drawn with the plugin's own code from the 2026 Spanish Grand Prix, one dot per LED. Each card is
128 × 32 LEDs, and the scroll carries them across the panels one after another.

**The live board.** The header with the lap and a LIVE chip, then a card per driver: the interval
to the car ahead, places gained since the start, and a red rail along the top of every live card.
During a sprint race the header turns orange and the counter reads `SPRINT 12/20`. Under a safety
car or a virtual safety car that rail turns yellow on every card in the block, matching the badge
on the header, so the flag is readable from any glance and not only while the header is on screen.

![The live board: SPANISH GP, LAP 57, then Antonelli leading, Verstappen, Norris and Leclerc](docs/images/live-board.png)

**Flags** get a badge on the live header, which keeps its colours: as normal, the safety car,
the virtual safety car, and a red flag.

![The live header as normal, then with a yellow SAFETY CAR badge, a darker yellow VIRTUAL SC badge, and a red RED FLAG badge](docs/images/flags.png)

**The fastest lap** gets a purple stopwatch and its time. Audi's rings and Cadillac's crest are
drawn for the panel, and a lapped car says so.

![Russell's row with the fastest-lap stopwatch and 1:35.587, Hulkenberg's with the Audi rings, and Bottas lapped, with the Cadillac crest](docs/images/rows.png)

**When the chequered flag falls,** the winner card goes out, four times about a minute apart,

![SPANISH GP WINNER, ANTONELLI, between chequered bands](docs/images/winner.png)

**then the podium** leads the F1 block until the official result is published.

![PODIUM, Spanish GP: Antonelli the winner, Verstappen +4.351, Norris +5.089](docs/images/podium.png)

**Qualifying's result** stays on the ticker until the race starts.

![QUALIFYING - Q3, Spanish GP: Norris 1:31.824, Antonelli +0.011, Verstappen +0.140](docs/images/qualifying-result.png)

## What it adds

- **A live board.** While a session runs, its order leads the F1 block of the scroll: position,
  surname in the team's colour, and in a race the interval to the car ahead, as on TV (or the gap
  to the leader). Lapped and retired cars are labelled, places gained are shown, and a red rail
  along the top marks every live card. Practice and qualifying show the time to beat and each
  driver's gap to it.
- **Flags.** A badge on the live header: SAFETY CAR in yellow, VIRTUAL SC in a darker yellow,
  RED FLAG in red.
- **Race control's mark.** The broadcast's box after a driver's name while the stewards have a
  case open against that car: yellow while it is noted or under investigation, red for a penalty
  still to serve. It comes off when the case ends: the penalty is served, the stewards take no
  further action, or they leave it for after the race.
- **Fastest lap.** A purple stopwatch and the lap time on the holder's row.
- **Results between sessions.** A finished practice or qualifying stays at the front, drawn like
  the Q3 cards, until the next session goes live. Qualifying goes when its race starts.
- **After the race.** A chequered WINNER card with the winner's name, four times about a minute
  apart, then a PODIUM header and the top three until the official result is published.
- **Small-panel readability.** Race rows with the full surname, bigger times (5x8), cleaner team
  logos, and drawn logos for Cadillac and for Audi (red rings) in place of the Sauber K.

One thing needs a small change to the LEDMatrix core that is not part of this plugin: cards that
jump into the scroll just ahead of the screen (the flag and winner cards, offered through
`get_vegas_alert()`). Without it the plugin still works: flags show on the live board itself, and
the winner card is not shown (the podium is). Repainting the live board while it crosses the panel
needs no change: since 1.15.0 its rows are the core's own live elements (LEDMatrix 3.8.0 and
later). On an older core the board is as old as the scroll's prefetch.

## How fresh it is

- **Live timing** streams from F1's feed without a break. The plugin reads it every
  `live.poll_interval` (20 s by default, 10 to 120) and redraws the live cards only when something
  has changed. With no session live, it checks every 60 s. F1's feed itself runs 2 to 7 s behind
  F1's own timing screens.
- **Flags and the winner card** are offered at the next read. With the core change described
  above, they reach the screen about 20 s after the event. The winner card then goes out three
  more times, about a minute apart.
- **Standings, results and the schedule** come from Jolpica and ESPN every `update_interval`: an
  hour by default, every 10 minutes during a race weekend, and every 5 while a session is live.
  The podium gives way to the official result at the first refresh after Jolpica publishes it.
  A server that fails is left alone for a minute, or as long as its `Retry-After` asks up to ten,
  and the cards keep their last good data meanwhile: an outage costs one failed request per
  refresh, and a `Retry-After` is never waited out in line. A server that takes the connection
  and then says nothing is given up on after 20 seconds. An answer missing a piece that failed
  is shown but not cached, so the next refresh asks for the missing piece. The season's pole
  counts take one request.
- **On the wall**, the rest is LEDMatrix's Vegas scroll, which fetches a plugin's cards shortly
  before they scroll on. With `plugins_per_cycle: 1`, cards are about 40 s old when they pass, and
  a change that comes while other plugins are on screen waits for F1's next turn. A long live board
  crosses the screen over a minute or more, so since 1.15.0 its rows are repainted in place after
  every read, on screen included (LEDMatrix 3.8.0 and later): a row is at most one read old, 20 to
  25 s with the default `live.poll_interval`, plus the feed's own 2 to 7 s. Drawn once per pass, the 2026 Spanish GP's board ran about a lap behind
  the TV broadcast on a 256×32 wall.

## Where the data comes from

- **F1 live timing** (`livetiming.formula1.com`), the feed behind F1's own live timing, also used
  by FastF1. No key, but unofficial and undocumented, so it can change without notice. The
  plugin connects only while a session it shows is streaming.
- **Jolpica** (the Ergast successor) and **ESPN** for standings, results, qualifying and the
  schedule, as upstream.
- **OpenF1**, only to replay a past session for testing: it turns anonymous clients away while a
  session is live.

## Install

Install it from its URL, `https://github.com/BigC07/ledmatrix-f1-live`, in the LEDMatrix web UI's
plugin manager, or from the Pi:

```bash
curl -X POST http://localhost:5000/api/v3/plugins/install-from-url \
  -H "Content-Type: application/json" \
  -d '{"repo_url": "https://github.com/BigC07/ledmatrix-f1-live"}'
```

Then enable **F1 Live**, and disable **F1 Scoreboard** if it is installed: the two draw the same
sections. The settings are in the web UI; [example_config.json](example_config.json) shows the
main ones as they sit in `config.json`. The plugin's Update button pulls the latest version from
this repository. It needs `requests`, `Pillow` and `pytz` (`requirements.txt`), which a LEDMatrix
install already has.

## Settings the fork adds

| Setting | Default | What |
|---|---|---|
| `live.source` | `"f1"` | `"f1"`: F1's own feed. `"openf1"`: the OpenF1 API, which needs a paid key during a live session |
| `live.session_types` | `["Race"]` | Which live sessions get a live board: `"Race"` (the Grand Prix and the sprint), `"Qualifying"`, `"Practice"` |
| `live.result_sessions` | `["Practice", "Qualifying"]` | Finished sessions kept on the ticker until the next one goes live; `[]` turns it off |
| `live.race_gap` | `"auto"` | `"auto"` alternates between the gap to the leader and the interval to the car ahead, the way the TV tower does, labelling the header with which is up; `"leader"` and `"interval"` pin it |
| `live.race_gap_seconds` | `60` | With `auto`, how long each column stays up before it swaps |
| `live.winner_rotations` | `2` | After a race, how many passes of the marquee the chequered winner card leads the podium block for. `0` turns it off |
| `live.cars` | `10` | How many cars the live board shows, from the front: `22` is the whole 2026 field. The favourite driver is added when outside them |
| `live.solo_wall` | `{"enabled": false, "session_types": ["Race"]}` | While a live session is on, take the whole display instead of a turn in the rotation, and give it back by itself when the session ends. Needs a core that asks the plugin (`get_vegas_solo()`); where it does not, this does nothing |
| `live.tyres` | `{"enabled": false}` | Show each car's compound and the laps on it as a coloured ring beside the team logo, in place of the places-gained figure on live rows. From F1's own feed, at no extra request; an OpenF1 replay shows none |
| `visual.row_logo_height` | `0` | How tall a driver row's team badge is, in pixels. `0` keeps the automatic size (about two thirds of the card). Past about 22 on a 32px card a round badge crowds the row |
| `visual.row_logo_label` | `"logo"` | What a driver row's badge says about the team. `"logo"` draws each logo as it is (only Audi's has a name in it). `"code"` shrinks the mark and puts a three-letter code under it -- `MER`, `FER`, `AUD`... `"none"` draws marks only, Audi's rings without the wordmark. Rows only |
| `live.poll_interval` | `20` | Seconds between live snapshots |
| `live.replay_session_key`, `live.replay_at`, `live.fixture_dir` | `null` | Replay a finished OpenF1 session, to test the live cards without a Grand Prix |
| `recent_races.podium_only_after_days` | `0` | Days after a race before its result drops to the podium: the top three, with no favourite driver appended. `0` keeps `recent_races.top_finishers` rows until the next race |
| `vegas.sections` | `["upcoming", "last_race"]` | Which sections join the Vegas scroll, in this order. A live session, a kept result and a podium lead them by themselves |

## Testing

Each release is checked with the author's own test suite, kept outside this repository, and with
LEDMatrix's safety harness, which draws every screen at 64×32, 128×32, 128×64 and 256×32.

To see an alert card without a race (with the core change described above), create a file named
`alert-test` in the plugin's folder. It is picked up within about 20 seconds and removed. Empty,
it gives the red flag; `SC`, `VSC` or `WINNER` in it gives the safety car, the virtual safety car
or the winner card:

```bash
printf WINNER > ~/LEDMatrix/plugin-repos/f1-live/alert-test
```

## Versions

The short list. [CHANGELOG.md](CHANGELOG.md) has every release in full.

**1.16.0** (2026-12-06): race control's marks follow each case to its end, as the broadcast does: a penalty stays until it is served, a case the stewards close comes off, and nothing is cut after ten minutes. Red is for a penalty only; an investigation is yellow, like a noted incident.

**1.15.0** (2026-12-06): the live board's rows are repainted in place, on screen included, after every read of F1's feed, so a flag reaches every row within about 20 s instead of a whole pass of the board later. Needs LEDMatrix 3.8.0 or later; an older core draws the board once per pass, as before.

**1.14.1** (2026-12-06): the race card stops saying RACE LIVE when the race is over.

**1.14.0** (2026-12-06): race control's mark is the broadcast's box after the driver's name, yellow while an incident is only noted and red once it is investigated or penalised; the race card says RACE LIVE while its race is being run.

**1.13.6** (2026-12-03): the standings header's "Rd N/M" and the battle cards' races left count the season's rounds, not the calendar's next few sessions.

**1.13.5** (2026-12-03): in the off-season the driver standings show last season's poles instead of 0 for every driver.

**1.13.4** (2026-11-29): pole counts on the driver standings take one request for the season instead of one per round, so counting them no longer trips Jolpica's limit of about 20 requests a minute every day.

**1.13.3** (2026-11-29): an answer missing a piece that failed to download is no longer cached, so the newest race no longer goes missing from the recent races for a day, and pole counts keep the last full count while a walk is incomplete.

**1.13.2** (2026-11-29): a server that takes the connection and then says nothing is given up on after 20 seconds, not two minutes.

**1.13.1** (2026-11-29): a failing data server can no longer hold the plugin up for minutes. `Retry-After` is not slept on any more; a server that fails is left alone for a while instead, and the cards keep their last good data.

**1.13.0** (2026-11-07): `visual.row_logo_label` labels every team the same way on a driver row -- a three-letter code under each mark (`"code"`) or no name at all (`"none"`). Only Audi's logo had a name in it. The default draws logos as before.

**1.8.0** (2026-09-26): the chequered winner card rides the marquee for a couple of passes instead of interrupting the scroll; `LAP 49/51`; race gaps to one decimal; and `live.race_gap: "auto"` alternates the gap column the way the TV tower does.

**1.7.0** (2026-09-26): race rows show the gap to the leader by default, the column the TV tower shows. They had shown the time to the car ahead since 1.1.0 on the belief that was what TV displayed; it is not. `live.race_gap: "interval"` puts it back.

**1.6.0** (2026-09-26): driver row badges can be made bigger (`visual.row_logo_height`), and are centred in the height they actually have rather than the full card -- which had them sitting a pixel or two low all along.

**1.5.0** (2026-09-26): tyres on the live board. `live.tyres` shows the compound as a coloured ring beside the team logo with the laps on that set beside it, in place of the places-gained figure on live rows. Off by default, and it costs no extra requests.

**1.4.0** (2026-09-25): a live session can take the whole wall. `live.solo_wall` gives the plugin the entire display while a wanted session is running, instead of its turn in the rotation, and hands it back by itself when the session ends. Off by default, and it needs a core that asks for it.

**1.3.1** (2026-09-20): documentation only -- a changelog, and a README whose version line no longer lags two releases behind.

**1.3.0** (2026-09-19): a race result can be given a shelf life. `recent_races.podium_only_after_days` keeps the full result for that many days after the race and then shows only the podium, so the last Grand Prix is not still scrolling ten rows a week later. `0`, the default, leaves it as it was.

**1.2.1** (2026-09-13): the safety car and the virtual safety car get a badge like the red
flag's, in yellow and a darker yellow, and the live header keeps its colours.

**1.2.0** (2026-09-13): ready for the plugin store's review. The display modes are
`f1_live_*`, so they no longer collide with F1 Scoreboard's when both are installed; an
`example_config.json`; the alert test file sits in the plugin's own folder; installing from the
repository's URL; and `live.cars`, how many cars the live board shows, up to the whole field.

**1.1.0** (2026-09-13): the first release under its own name and repository. It carries
everything the fork has added to F1 Scoreboard 1.8.6 since 2026-09-07, as listed above: live
timing from F1's own feed, the flags, the fastest lap, results between sessions, the winner card
and the podium, and the readability work.

## Credits and licence

Based on [F1 Scoreboard](https://github.com/ChuckBuilds/ledmatrix-plugins) by ChuckBuilds, for
[LEDMatrix](https://github.com/ChuckBuilds/LEDMatrix), and licensed like it under the GNU General
Public License v3 ([LICENSE](LICENSE)). Most of the fork's changes carry an `f1-live:` comment in
the code.

Not affiliated with Formula 1. F1, FORMULA 1 and the team names and logos are trademarks of their
owners.
