# PILOT WATCH

**Native, stdlib-only change detection over ~55 sources.** Fetch a value, diff it against the last
snapshot, write a review-only markdown artifact when it moves. No database, no daemon framework,
no dependencies — `urllib` + `html.parser` + `json` + `hashlib`.

PILOT WATCH is the **afferent (sensory) half** of a pipeline called **REFLEX**. It detects change
and writes artifacts; it never gates, scores, or posts. The motor half — **RADAR** — reads those
artifacts and decides what to do. See [`reflex-pipeline`](../reflex-pipeline) for the umbrella.

```
watchlist.json ──▶ pilot_watch.py ──▶ snapshots/ ──▶ artifacts/*.md
 (what to watch)     (DETECT change)   (the baseline)   (the signal — review only)
```

---

## Contents

| Path | What it is |
|---|---|
| `watchlist.json` | **The input list.** 55 approved watches. Hand-edited — nothing is auto-added. |
| `engine/pilot_watch.py` | The detector. Source adapters, diff loop, artifact writer. ~34 KB, stdlib only. |
| `engine/observer_route.py` | v4 — artifacts → digest → gated Discord post. |
| `engine/watchtower.py` | v5 — score / dedupe / confidence / memory / operator approval queue. |
| `engine/cadence.sh` | One poll + one ingest. Deliberately does *not* install itself. |
| `docs/WATCH_ROADMAP.md` | The staged v1–v5 plan (see *Known issues* — it contradicts itself). |
| `examples/` | A real change artifact and a real poll-result log line. |

---

## The watchlist

`watchlist.json` is the whole configuration surface. Two keys: `_config` and `watches`.

```json
{
  "_config": { "rate_limit_sec": 2.0, "min_interval_sec": 3600 },
  "watches": [
    { "name": "ollama_gh_latest", "source": "github_release", "repo": "ollama/ollama" }
  ]
}
```

Per-watch fields common to every adapter: `name` (required, unique — it becomes the snapshot
filename), `source` (adapter; defaults to `static_url`), `enabled` (default `true`),
`min_interval_sec` (per-watch cadence floor, overrides `_config`).

**Current composition — 55 watches:**

| Adapter | Count | What's in there |
|---|---|---|
| `polymarket` | 24 | 2028 US primaries, 2026 World Cup, NBA finals, Brazilian election, Xi-out-before-2027 |
| `rss` | 13 | BBC World, Fed FOMC, plus Google-News queries for tariffs, sanctions, chip export controls, CVEs, earnings |
| `scrape` | 10 | Sector-ETF cashtag searches on X (CIBR, SKYY, KBWB, COPX, PJP, PPA, SLX, XLK, JETS, KBWP) |
| `static_url` | 3 | camoufox / yt-dlp release pages, FastAPI on PyPI (regex-extracted versions) |
| `github_release` | 2 | `vercel/next.js`, `ollama/ollama` |
| `pypi_version` | 2 | `fastapi`, `moviepy` |
| `harvests` | 1 | Top recent upload from the HARVEST MCP (≥1000 views / 48 h) |

---

## Source adapters

Nine adapters, registered in an `ADAPTERS` dict in `pilot_watch.py`. Every one normalizes its
source down to a **single string** — that string is the entire unit of change detection.

| `source` | Required fields | Returns | Depends on |
|---|---|---|---|
| `static_url` *(default)* | `url`, `mode` | `sha256:…`, text[:4000], or regex match | urllib |
| `github_release` | `repo` (`owner/name`) | `tag_name` | api.github.com (`GITHUB_TOKEN` optional) |
| `pypi_version` | `package` | `info.version` | pypi.org JSON |
| `rss` | `url` | guid ‖ id ‖ link ‖ title of the newest entry | `xml.etree` |
| `harvests` | `tool`, `args` | `"{video_id\|metric}"` | subprocess → HARVEST venv + Postgres |
| `scrape` | `url`, `mode`, `browser?` | page text through the scrape ladder | super_scraper venv → camofox `:9377` |
| `polymarket` | `market_id`, `bucket?` | YES price snapped to `bucket` (default 0.05) | gamma-api.polymarket.com |
| `local_file` | `path`, `mode` | hash/text/regex of a local file | filesystem |
| `polymarket_trades` | `condition_id`\|`market_id`, `min_usd?` | tx-hash prefix of newest large fill, else `"quiet"` | gamma-api + data-api |

`mode` applies to `static_url`, `scrape`, and `local_file`:
- **`hash`** — sha256 of visible text. Answers *"did anything at all change?"*
- **`text`** — visible body, first 4000 chars. Diffable.
- **`regex`** — first match of `extract`. Pins a version or price and ignores all other churn.

`local_file` and `polymarket_trades` are implemented but unused by this watchlist — they exist for
the REFLEX variants, which run the same engine against their own watchlists via `--base-dir`.

**Adding a source = one adapter function + one watchlist entry.** No engine changes elsewhere.

---

## How change is decided

Per watch, per cycle:

1. Skip if `enabled: false`, or if `min_interval_sec` hasn't elapsed since the last **successful**
   extract (timestamps live in `.pollstate.json`).
2. Run the adapter → a string.
3. Compare against `snapshots/<name>.json` by **exact string equality**.

| Outcome | Condition | Effect |
|---|---|---|
| `first_seen` | no prior snapshot | baseline saved, **no artifact** |
| `unchanged` | `prev == new` | nothing |
| `changed` | `prev != new` | **artifact written**, then snapshot updated |
| `degraded` | adapter raised | error logged, **snapshot untouched** |

**DEGRADED is a first-class outcome, not a synonym for "unchanged."** The whole extract is wrapped;
any exception increments `degraded`, records the error, and `continue`s *before* the snapshot is
read or written. A site that 500s cannot silently reset your baseline. (The code comments this as
the "HARVEST lesson.")

A consequence worth knowing: because `.pollstate.json` is only stamped after a *successful* extract,
**degraded watches ignore their cadence floor and retry every cycle.**

---

## CLI

There is **no argparse** — all three programs hand-scan `sys.argv`.

```bash
python engine/pilot_watch.py --list                    # show configured watches
python engine/pilot_watch.py --dry-run                 # fetch + print, write NOTHING
python engine/pilot_watch.py --poll-once               # fetch all, diff, write artifacts
python engine/pilot_watch.py --poll-once --name cve_security   # just one
python engine/pilot_watch.py --watch --interval 1800   # foreground loop
python engine/pilot_watch.py --base-dir DIR            # relocate all state (variant mode)
```

| Flag | Effect |
|---|---|
| `--list` | Print the watch table and exit |
| `--dry-run` | Fetch and print current values; no snapshots, no artifacts |
| `--poll-once` | One full cycle |
| `--name X` | Restrict to one watch |
| `--watch` | Loop forever in the foreground |
| `--interval N` | Loop sleep in seconds (default 1800) |
| `--max-cycles N` | Stop after N loops |
| `--base-dir DIR` | Relocate watchlist/snapshots/artifacts/logs. Also `PILOT_WATCH_HOME`. Parsed at **import** time. |

Downstream:

```bash
python engine/observer_route.py --to geopolitical --since 6h [--send]
python engine/watchtower.py --ingest --since 24h
python engine/watchtower.py --list-queue
python engine/watchtower.py --approve <id> | --reject <id> [reason]
python engine/watchtower.py --post-approved [--send]
```

Neither downstream tool posts without a literal `--send`. `watchtower` additionally requires each
signal to be manually `--approve`d. Note that `observer_route --send` **bypasses the approval
queue entirely** — the v5 gate is a convention, not an enforced check.

---

## Output

One markdown file per change, in `artifacts/`, named `<watch>_<YYYYmmdd>_<HHMMSS>.md`:

```markdown
# PILOT Watch change — trump_tariff_megacaps

> **REVIEW ONLY** — PILOT detected a change. No action was taken. You decide.

- **watch:** trump_tariff_megacaps
- **source:** rss
- **detected:** 2026-08-25T22:29:48
- **title:** World braces as Trump's Canada tariff stand-off escalates - Reuters

## Old value / ## New value
```

Unknown watch keys (`ticker`, `sector`, `momentum_score`, `title`) are preserved into the artifact
as context for RADAR. Full example in [`examples/artifact-sample.md`](examples/artifact-sample.md).

Each cycle appends a JSON line to `logs/watch-YYYY-MM-DD.log`
([`examples/poll-result-sample.json`](examples/poll-result-sample.json)).

---

## Deployment reality

**The upstream docs claim this never self-schedules. In production, it does.** The header of the
original README says *"`--poll-once` is the only way it runs. There is NO daemon, NO cron, NO
LaunchAgent, NO scheduler."* That is not what is deployed:

```
com.observer.geo.autotrigger.plist   StartInterval 1800
  └─▶ ~/.openclaw/radar/run_radar.sh
        ├─ 1. pilot_watch.py --poll-once
        ├─ 2. prune artifacts >14d, logs >30d
        └─ 3. radar.py --send --since-hours 1      ← posts to Discord, unattended
```

Observed cadence is ~33 min (1800 s sleep + ~180 s of rate-limited fetching), **41 cycles/day**.
So: the *engine* honors the claim — nothing in `pilot_watch.py` forks, daemonizes, or writes a
plist, and `cadence.sh` explicitly refuses to install its own crontab line. But a LaunchAgent one
layer up drives it continuously, and step 3 posts without human approval. The safety property is
real at the file level and not real at the system level. Documented here rather than smoothed over.

---

## Known issues

Verified against the running system on 2026-08-25, not inherited from the docs.

- ~~**10 of 55 watches (18%) fail every single cycle.**~~ **FIXED 2026-08-25.** All ten
  `sector_etf_momentum_*` scrape watches had been erroring with `Connection refused` for 12 days —
  nothing was listening on camofox `:9377`. Now `checked=55 degraded=0`. See
  [*Outage post-mortem*](#outage-post-mortem-2026-08-25) below; the root cause was four stacked
  failures, none of which reported anything.
- **`WATCH_ROADMAP.md` contradicts itself** — line 3 says "Only v1 is built" while lines 27/38/48
  mark v3/v4/v5 BUILT, and v2 is marked "⏳ FUTURE" though it ships in the code.
- **The `_comment` field in `watchlist.json` is stale** — it documents 5 adapters; 9 exist.
- **`observer_route.py` defines `ROUTED_LOG` and never uses it** — the promised post-dedupe does
  not exist. With no `--since`, `collect()` uses `cutoff = 0.0` and digests *every* artifact on disk.
- **`watchtower.py` can crash on parse** — `art.get("new", "").startswith(...)` raises
  `AttributeError` when `_parse_artifact` returns `None` for a missing `## New value` block.
- **`SOURCE_TRUST` has no entry** for `scrape`, `polymarket`, `local_file`, or `polymarket_trades`
  — all four silently score at the 0.6 default.
- **`observer_route.py` / `watchtower.py` use `HERE`, not `BASE`** — they ignore `--base-dir` and
  `PILOT_WATCH_HOME`, so they cannot route artifacts for any REFLEX variant.
- **`--dry-run` is documented in both downstream tools but never parsed** — it's only the
  else-branch of `--send`.

---

## Outage post-mortem (2026-08-25)

Ten of 55 watches — every `scrape` watch — failed on every cycle for **12 days** while the system
reported healthy. Worth recording, because the interesting part is not the breakage but why
nothing said so.

**Four stacked failures, each hiding the next:**

1. **Homebrew broke the `node@22` binary.** `node@22` links `libsimdutf.31.dylib`, a symlink into
   the `simdutf/8.0.0` keg. Homebrew upgraded to 9.0.0 (which ships `.34`) and removed 8.0.0. The
   symlink survived pointing at nothing, so `node` itself died with a `dyld` error.
2. **The self-heal pointed at a path that no longer existed.** `run_radar.sh` hardcoded
   `Cellar/node@22/22.22.0/bin` — a *patch version* in a path. The bump to 22.23.2 deleted that
   directory. The self-heal ran every 30 min, failed, waited 30 s for a health check that would
   never pass, and **logged nothing**.
3. **The browser binary was missing.** `~/Library/Caches/camoufox/` was gone (~298 MB, fetched
   separately from the npm package). The restore hook is `npx camoufox-js fetch || true` — the
   `|| true` had silently swallowed a failed fetch.
4. **Native module ABI mismatch.** `better-sqlite3` was compiled for node 22's
   `NODE_MODULE_VERSION 127`; camoufox can't launch without it.

**Fixes applied:** reinstalled `node@22`; re-fetched the Camoufox browser; restored the
`better-sqlite3` prebuilt; and repointed the self-heal at the version-independent
`/opt/homebrew/opt/node@22/bin` so a patch bump can't repeat this.

**Verified after:** `checked=55 changed=4 first_seen=0 unchanged=51 degraded=0`.

**The actual lesson.** Every failure in this chain was *silent* — a dangling symlink, a `|| true`,
a self-heal that never reported, and a watchdog measuring liveness instead of health. The
architecture's characteristic failure mode is **silent starvation**: a starved lane doesn't error,
it just receives nothing, and "no artifacts" is indistinguishable from "no news." RADAR's watchdog
was consequently patched to read *this* half's log and alert when >15 % of watches are degraded,
rather than only checking that a cycle wrote a line.

---

## Configuration & secrets

Only two environment variables are read: **`PILOT_WATCH_HOME`** (state relocation) and
**`GITHUB_TOKEN`** (optional, raises the `github_release` rate limit).

No API keys, webhooks, or database credentials live in this repo. `watchlist.json` contains only
public URLs and public Polymarket market IDs. The camofox endpoint is a hardcoded localhost
literal (`http://localhost:9377`, session key `pilot-watch`) — local-only, not a credential.

Private Discord channel IDs **have been redacted** from `engine/observer_route.py` and replaced
with `<DISCORD_CHANNEL_*>` placeholders; absolute paths are rewritten to `$HOME`. Restore your own
values before running the routing layer.

---

## Design rules

1. **Nothing is auto-added.** You edit `watchlist.json` by hand.
2. **Review-only output.** An artifact is a claim that something changed — never an instruction.
3. **Degraded ≠ unchanged.** A fetch failure never touches the baseline.
4. **Detection never decides.** Scoring, gating, and posting live in RADAR, so there is exactly one
   place to audit before anything leaves the machine.
