# PILOT Watch — Roadmap

Staged evolution of PILOT's change-detection capability. **Only v1 is built.** v2–v5 are
recorded intent, not commitments — each is a future phase requiring its own explicit approval
before any code is written. The through-line never changes: **radar observes; Observer
synthesizes; PILOT drafts; the human approves; agents act only after approval.** Nothing
auto-remediates at any stage.

---

## PILOT Watch v1 — static release/version watcher  ✅ BUILT
- Manual `--poll-once` only.
- Static, approved URLs (`watchlist.json`, hand-maintained).
- Regex / text / hash extraction modes.
- Snapshots + **review-only** markdown artifacts.
- No daemon, no scheduler, no notifications, no auto-action.
- Files: `pilot_watch.py`, `watchlist.json`, `snapshots/`, `artifacts/`, `README.md`.

## PILOT Watch v2 — scheduled local radar  ⏳ FUTURE
- Add **optional** local scheduling — only after explicit approval.
- Safe cadence configs (per-watch interval, jitter), run logs, rate limits, and
  pause/disable controls.
- **No LaunchAgent / cron / autostart** unless separately approved (a distinct gate from
  "scheduling exists").
- Still review-only output; the scheduler only decides *when* to poll, never *acts*.

## PILOT Watch v3 — multi-source intelligence collector  ✅ BUILT (2026-05-31)
- Modular **source-adapter registry** (`ADAPTERS` in `pilot_watch.py`): each adapter is
  `fn(watch) -> {value, meta}`; the core is source-agnostic over one normalized value.
- Adapters built: `static_url` (v1/v2 HTML, default), `github_release` (api.github.com,
  /releases/latest = newest non-prerelease), `pypi_version` (pypi JSON), `rss` (RSS 2.0/Atom,
  stdlib xml — no feedparser), `harvests` (reads HARVEST MCP via its OWN venv; DEGRADES if
  Postgres is down). Adding a source = adding one adapter; nothing else changes.
- **Harvests is a SOURCE ADAPTER** — confirmed: zero YouTube/DB logic in the core; the adapter
  shells into Harvests' venv and normalizes the top row to `{value, meta}`. Disabled by default.
- Remaining-but-optional: package-registry / market-news adapters — add as needed, same pattern.

## PILOT Watch v4 — Observer & market-observer integration + Discord wall  ✅ BUILT (2026-05-31)
- `observer_route.py`: collects review-only artifacts → routes by rule (market keywords →
  market-observer, else observer) → synthesizes one Markdown digest → posts via the sanctioned
  `openclaw message send` path. Read-only / review-only end to end; **no auto-remediation**.
- Channels (from openclaw.json bindings): observer `<DISCORD_CHANNEL_OBSERVER>`,
  market-observer `<DISCORD_CHANNEL_MARKET>`. (No literal `#observer-wall`; the observer's bound
  channel IS the wall.)
- **`--send` is a GATED outbound action** — default is `--dry-run` (build + print, send nothing).
  Live post verified 2026-05-31 (messageId <REDACTED_MESSAGE_ID>).

## PILOT Watch v5 — full watchtower (scoring, routing, memory, agents)  ✅ BUILT (2026-05-31)
- `watchtower.py` — `--ingest` runs: parse artifacts (reuses v4 parser) → **importance score**
  0..100 (source trust + semver bump magnitude major>minor>patch + hot keywords like
  security/cve/breaking) + **confidence** (source trust ± bump clarity; opaque hash diffs lose
  confidence; corroboration adds) → **cross-source dedupe** (collapse same (locator,new)) →
  **memory** (`memory.json` — every seen signal; never re-queues) → **operator approval queue**
  (`approval_queue.json`, sorted by importance).
- `--approve <id>` / `--reject <id> [reason]` = operator decisions. `--post-approved` posts
  ONLY approved-unposted entries, grouped by dest, as a digest — `--dry-run` default,
  `--send` GATED. Marks entries `posted` so they never double-post.
- **Pipeline of record enforced in code:** Radar observes → Observer synthesizes → PILOT
  drafts → **human approves** → act only after approval. Verified end-to-end (score ordering,
  approve/reject, memory dedup on re-ingest, dry-run shows only approved). Live `--send` path
  is v4's proven Discord send; not re-fired with synthetic data.

---
**ROADMAP COMPLETE (v1–v5) 2026-05-31.** All review-only / human-in-the-loop; no daemon, cron,
autostart, or auto-remediation anywhere. Outbound posts are gated and operator-approved.

---

### Invariants across all phases
1. Review-only by default; the human is always in the approval loop before any action.
2. No background automation (scheduler/daemon/autostart) without its own explicit, separate approval.
3. No outbound sends without approval; Observer/Discord posting is itself an approved capability, not a default.
4. Source adapters stay modular; the core stays source-agnostic over one normalized event schema.
5. DEGRADED ≠ unchanged — a fetch/source failure is always surfaced, never hidden as "no change".
