#!/usr/bin/env python3
"""PILOT Watch v1 — native, lightweight change detection. NO external service.

Monitors approved STATIC URLs from watchlist.json, compares the latest fetched value
against the previous snapshot, and writes a REVIEW-ONLY markdown artifact when something
changes. Manual `--poll-once` only — there is NO daemon, NO cron, NO LaunchAgent, NO
outbound notification, NO browser service, NO auto-action. PILOT surfaces changes; the human
decides what to do with them.

Built native instead of installing changedetection.io (Andy's call). Pattern hygiene lifted
from HARVEST's poller (per-item summary, new-vs-existing dedup→snapshot, graceful per-item
try/except, "degraded capability is a distinct signal" — never hide a fetch failure as
"no change"). NO YouTube/db/embedding logic pulled in — this is plain stdlib (urllib +
html.parser + JSON files).

Layout (all under this dir):
    watchlist.json     approved watches (you edit this; nothing is auto-added)
    snapshots/         last-seen value per watch (JSON)
    artifacts/         review-only markdown, one per detected change
    README.md          design + safety rules

Watch modes (per entry in watchlist.json):
    {"name":"...","url":"https://...","mode":"hash"}              full-page text hash
    {"name":"...","url":"https://...","mode":"text"}              whole visible-text body
    {"name":"...","url":"https://...","mode":"regex","extract":"v\\d+\\.\\d+\\.\\d+"}  first match

Usage:
    python pilot_watch.py --list                 show configured watches
    python pilot_watch.py --poll-once            fetch all, diff vs snapshot, write artifacts
    python pilot_watch.py --poll-once --name X    just watch X
    python pilot_watch.py --dry-run              fetch + show current value, write NOTHING
    python pilot_watch.py --watch                 v2 radar: poll on a loop (FOREGROUND, Ctrl-C to stop)
    python pilot_watch.py --watch --interval 1800 --max-cycles 3

v2 (scheduled local radar) is a MANUAL FOREGROUND loop — NOT a daemon. It runs only while this
process is open; it adds no LaunchAgent/cron/autostart (that needs separate approval). Per-watch
`enabled:false` skips it; `min_interval_sec` caps re-poll frequency; an optional `_config` block
in watchlist.json sets radar-wide `rate_limit_sec` / `min_interval_sec`. Each cycle appends a
JSON line to logs/watch-YYYY-MM-DD.log. Output stays review-only.
"""
from __future__ import annotations

import os
import re
import sys
import json
import time
import hashlib
import urllib.request
import urllib.error
from html.parser import HTMLParser

HERE = os.path.dirname(os.path.abspath(__file__))


def _base_dir() -> str:
    """Variant support (2026-07-04): --base-dir DIR (or PILOT_WATCH_HOME env) relocates ALL
    state — watchlist/snapshots/artifacts/logs/pollstate — so ONE engine drives N reflex
    variants (~/.openclaw/reflexes/<name>/pilot). Default = HERE (back-compat, primary REFLEX)."""
    argv = sys.argv[1:]
    if "--base-dir" in argv:
        i = argv.index("--base-dir")
        if i + 1 < len(argv):
            return os.path.abspath(os.path.expanduser(argv[i + 1]))
    env = os.environ.get("PILOT_WATCH_HOME")
    return os.path.abspath(os.path.expanduser(env)) if env else HERE


BASE = _base_dir()
WATCHLIST = os.path.join(BASE, "watchlist.json")
SNAP_DIR = os.path.join(BASE, "snapshots")
ART_DIR = os.path.join(BASE, "artifacts")
LOG_DIR = os.path.join(BASE, "logs")
POLLSTATE = os.path.join(BASE, ".pollstate.json")  # name -> last_polled epoch (v2 cadence)
UA = "PILOT-Watch/1.0 (+local change-detection; static pages only)"

# v2 radar defaults (overridable in watchlist.json "_config", or per-watch). All bounds are
# politeness/safety rails — the radar only decides WHEN to poll; it never acts on a change.
DEFAULT_MIN_INTERVAL_SEC = 3600   # don't re-poll the same watch more often than this
DEFAULT_RATE_LIMIT_SEC = 2.0      # min gap between consecutive fetches in one cycle
DEFAULT_LOOP_INTERVAL_SEC = 1800  # --watch cycle gap when --interval not given
TIMEOUT = 20
NOW = lambda: time.strftime("%Y-%m-%dT%H:%M:%S")


# ---------------- fetch + extract (stdlib only) ----------------

class _TextExtractor(HTMLParser):
    """Collect visible text, skipping script/style. Stdlib — no bs4/lxml dependency."""
    _SKIP = {"script", "style", "noscript", "head"}

    def __init__(self):
        super().__init__()
        self._skip = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            t = data.strip()
            if t:
                self.parts.append(t)

    def text(self):
        return " ".join(self.parts)


def _fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        raw = r.read()
    ctype = r.headers.get("content-type", "")
    body = raw.decode("utf-8", "replace")
    return body, ctype


def _visible_text(html: str) -> str:
    p = _TextExtractor()
    try:
        p.feed(html)
    except Exception:
        pass
    return re.sub(r"\s+", " ", p.text()).strip()


def _fetch_json(url: str, headers: dict | None = None):
    h = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


# ---------------- v3: source adapters (modular, one normalized event schema) ----------------
# Each adapter is `fn(watch) -> {"value": str, "meta": dict}`. `value` is the comparable
# string the core diffs against the snapshot; `meta` is extra context for the artifact.
# The core is source-AGNOSTIC: it only sees normalized events. Adding a source = adding an
# adapter to ADAPTERS, nothing else. (Roadmap v3: GitHub API, PyPI JSON now; RSS / Harvests
# later — Harvests will be its own adapter, never merged into the core.)

def _adapter_static_url(watch: dict) -> dict:
    """The original v1/v2 behavior, now a first-class adapter. mode: hash|text|regex."""
    body, ctype = _fetch(watch["url"])
    mode = watch.get("mode", "hash")
    if mode == "hash":
        norm = _visible_text(body)
        return {"value": "sha256:" + hashlib.sha256(norm.encode("utf-8")).hexdigest(),
                "meta": {"mode": "hash"}}
    if mode == "text":
        return {"value": _visible_text(body)[:4000], "meta": {"mode": "text"}}
    if mode == "regex":
        pat = watch.get("extract")
        if not pat:
            raise ValueError("regex mode requires an 'extract' pattern")
        m = re.search(pat, body)
        return {"value": (m.group(0) if m else ""), "meta": {"mode": "regex"}}
    raise ValueError(f"unknown mode: {mode!r}")


def _adapter_github_release(watch: dict) -> dict:
    """Latest release of a GitHub repo via the official API (structured, robust vs HTML).
    watch: {"source":"github_release","repo":"owner/name"[,"include_prerelease":false]}.
    Uses /releases/latest (newest NON-prerelease) by default; set include_prerelease:true to
    take the very newest tag. Honors GITHUB_TOKEN if present (higher rate limit; optional)."""
    repo = watch.get("repo")
    if not repo:
        raise ValueError("github_release requires 'repo' (owner/name)")
    headers = {"Accept": "application/vnd.github+json"}
    tok = os.environ.get("GITHUB_TOKEN")
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    if watch.get("include_prerelease"):
        rels = _fetch_json(f"https://api.github.com/repos/{repo}/releases?per_page=1", headers)
        rel = rels[0] if isinstance(rels, list) and rels else {}
    else:
        rel = _fetch_json(f"https://api.github.com/repos/{repo}/releases/latest", headers)
    tag = rel.get("tag_name") or ""
    return {"value": tag, "meta": {"repo": repo, "name": rel.get("name"),
                                   "published_at": rel.get("published_at"),
                                   "prerelease": rel.get("prerelease"),
                                   "html_url": rel.get("html_url")}}


def _adapter_pypi_version(watch: dict) -> dict:
    """Latest version of a PyPI package via the JSON API (pypi.org/pypi/<pkg>/json).
    watch: {"source":"pypi_version","package":"fastapi"}."""
    pkg = watch.get("package")
    if not pkg:
        raise ValueError("pypi_version requires 'package'")
    data = _fetch_json(f"https://pypi.org/pypi/{pkg}/json")
    info = data.get("info", {})
    ver = info.get("version") or ""
    return {"value": ver, "meta": {"package": pkg, "summary": (info.get("summary") or "")[:120],
                                   "release_url": info.get("release_url")}}


def _adapter_rss(watch: dict) -> dict:
    """Latest entry of an RSS 2.0 or Atom feed (stdlib xml — no feedparser dep).
    watch: {"source":"rss","url":"https://…/feed.xml"}. value = newest entry's stable id
    (guid/id) or, failing that, its title. Works for blog/release/news feeds."""
    import xml.etree.ElementTree as ET
    body, ctype = _fetch(watch["url"])
    root = ET.fromstring(body)
    # strip namespaces so Atom ({http://www.w3.org/2005/Atom}entry) and RSS both match by localname
    def local(tag):
        return tag.rsplit("}", 1)[-1]
    items = [e for e in root.iter() if local(e.tag) in ("item", "entry")]
    if not items:
        return {"value": "", "meta": {"feed": watch["url"], "note": "no items/entries"}}
    first = items[0]
    fields = {local(ch.tag): (ch.text or "").strip() for ch in first if (ch.text or "").strip()}
    # prefer a stable id, else link, else title
    val = fields.get("guid") or fields.get("id") or fields.get("link") or fields.get("title") or ""
    return {"value": val, "meta": {"feed": watch["url"], "title": fields.get("title"),
                                   "published": fields.get("pubDate") or fields.get("updated")}}


def _adapter_harvests(watch: dict) -> dict:
    """Read a signal from the HARVEST MCP (YouTube trend collector) — Harvests stays its OWN
    source adapter; NO YouTube/DB logic lives in PILOT Watch core. This adapter shells out to
    Harvests' OWN venv to call a read tool and normalizes the top result to {value, meta}.
    Requires Harvests' Postgres to be up; if not, it raises → the core marks it DEGRADED
    (never silently 'no change'). watch: {"source":"harvests","tool":"recent_uploads"|"trends",
    "args":{...}}.  Read-only; no write tools are ever invoked here."""
    import subprocess
    harvest_root = os.path.expanduser("~/.openclaw/workspace/harvest")
    py = os.path.join(harvest_root, ".venv", "bin", "python")
    if not os.path.exists(py):
        raise RuntimeError(f"harvest venv not found at {py}")
    tool = watch.get("tool", "recent_uploads")
    READ_TOOLS = {"recent_uploads": "harvest_recent_uploads", "trends": "harvest_trends"}
    fn = READ_TOOLS.get(tool)
    if not fn:
        raise ValueError(f"harvests adapter: unknown read tool {tool!r} (have {sorted(READ_TOOLS)})")
    args = watch.get("args", {})
    # one-shot: import harvest tools in ITS venv, call the read fn, print compact JSON.
    snippet = (
        "import json,sys\n"
        "from db.connection import conn\n"
        "import tools\n"
        f"args={json.dumps(args)}\n"
        "with conn() as c:\n"
        f"    out=tools.{fn}(c, **args)\n"
        "print(json.dumps(out, default=str))\n"
    )
    proc = subprocess.run([py, "-c", snippet], cwd=harvest_root,
                          capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"harvests read failed (DB down?): {proc.stderr.strip()[:200]}")
    rows = json.loads(proc.stdout.strip() or "[]")
    if not rows:
        return {"value": "", "meta": {"tool": tool, "note": "no rows"}}
    top = rows[0]
    # normalize: stable id is video_id (uploads) or channel_id (trends); value carries it + a metric
    vid = top.get("video_id") or top.get("channel_id") or top.get("title") or ""
    metric = top.get("views") or top.get("view_count") or top.get("views_24h") or ""
    return {"value": f"{vid}|{metric}", "meta": {"tool": tool, "title": top.get("title"),
                                                  "channel": top.get("channel") or top.get("channel_title"),
                                                  "url": top.get("url"), "rows": len(rows)}}


def _superscraper_text(url: str, timeout: int = 90):
    """Fetch page text via the super_scraper ladder (cheap scrapling rung first; it self-escalates).
    Shells into super_scraper's own venv (its deps aren't on the watch interpreter). Returns
    (text, rung). Raises on failure → caller may fall back to camofox or mark DEGRADED."""
    import subprocess
    ss = os.path.expanduser("~/.openclaw/mcp/super_scraper")
    py = os.path.join(ss, ".venv", "bin", "python")
    if not os.path.exists(py):
        raise RuntimeError("super_scraper venv missing")
    code = ("import sys,json;sys.path.insert(0,%r);import orchestrator;"
            "print(json.dumps(orchestrator.walk(%r, goal='text'), default=str))" % (ss, url))
    p = subprocess.run([py, "-c", code], capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError("super_scraper failed: " + (p.stderr or "")[:160])
    # scrapling may log to stdout — take the last JSON-looking line.
    line = next((ln for ln in reversed(p.stdout.splitlines()) if ln.strip().startswith("{")), "")
    res = json.loads(line) if line else {}
    if not res.get("ok"):
        raise RuntimeError("super_scraper not ok: " + str(res.get("error"))[:120])
    return (res.get("text") or res.get("markdown") or ""), res.get("rung")


def _camofox_text(url: str, timeout: int = 60) -> str:
    """Fetch visible text from a JS/anti-bot page via the LIVE camofox browser (:9377).
    create tab -> navigate -> document.body.innerText -> delete. (super_scraper's own browser
    rungs are currently broken — missing Playwright Chromium — so we bridge to camofox directly.)"""
    CAMO, USER, SK = "http://localhost:9377", "pilot-watch", "pilot-watch"

    def call(method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(CAMO + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
        return json.loads(raw) if raw.strip()[:1] in "{[" else raw

    tab = call("POST", "/tabs", {"userId": USER, "sessionKey": SK})
    tid = (tab.get("tabId") or tab.get("id")) if isinstance(tab, dict) else None
    if not tid:
        raise RuntimeError("camofox: no tab id in " + str(tab)[:120])
    try:
        call("POST", f"/tabs/{tid}/navigate", {"userId": USER, "url": url})
        time.sleep(1.5)  # let JS render
        res = call("POST", f"/tabs/{tid}/evaluate",
                   {"userId": USER, "sessionKey": SK, "expression": "document.body.innerText"})
        val = None
        if isinstance(res, dict):
            val = res.get("result")
            if val is None and isinstance(res.get("body"), dict):
                val = res["body"].get("result")
        return val or ""
    finally:
        try:
            call("DELETE", f"/tabs/{tid}?userId={USER}")
        except Exception:
            pass


def _adapter_scrape(watch: dict) -> dict:
    """Browser/anti-bot-capable content adapter — REFLEX's "browser eyes" for change detection.
    Gets page TEXT via the super_scraper ladder (cheap rung handles sites that block urllib), and
    for JS-rendered/anti-bot pages falls back to the live camofox browser. Then applies the same
    mode as static_url (hash|text|regex) to that text.
    watch: {"source":"scrape","url":...,"mode":"hash|text|regex"[,"extract":pat][,"browser":true]}.
    `browser:true` skips the cheap rung and goes straight to camofox (for known-JS pages)."""
    url = watch["url"]
    text, engine = "", None
    if not watch.get("browser"):
        try:
            text, rung = _superscraper_text(url)
            engine = "superscraper:" + (rung or "?")
        except Exception:
            text = ""
    if watch.get("browser") or len(text.strip()) < 200:   # thin/blocked -> escalate to the real browser
        try:
            t2 = _camofox_text(url)
            if len(t2.strip()) > len(text.strip()):
                text, engine = t2, "camofox"
        except Exception as e:
            if not text.strip():
                raise RuntimeError(f"scrape failed (super_scraper + camofox): {e}")
    text = re.sub(r"\s+", " ", text).strip()
    mode = watch.get("mode", "hash")
    if mode == "hash":
        meta = {"engine": engine, "mode": "hash", "chars": len(text)}
        for key in ("title", "ticker", "sector", "momentum_score"):
            if watch.get(key) not in (None, ""):
                meta[key] = watch[key]
        return {"value": "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "meta": meta}
    if mode == "text":
        return {"value": text[:4000], "meta": {"engine": engine, "mode": "text"}}
    if mode == "regex":
        pat = watch.get("extract")
        if not pat:
            raise ValueError("scrape regex mode requires an 'extract' pattern")
        m = re.search(pat, text)
        return {"value": (m.group(0) if m else ""), "meta": {"engine": engine, "mode": "regex"}}
    raise ValueError(f"unknown scrape mode: {mode!r}")


def _adapter_polymarket(watch: dict) -> dict:
    """Current YES price of a Polymarket market via the gamma API, quantized to a price bucket.
    watch: {"source":"polymarket","market_id":"840929"[,"bucket":0.05]}.

    The `value` is the YES price snapped to a bucket (default 0.05) — exact-equality change
    detection would otherwise fire on every poll as the price drifts a thousandth, so only a
    real move across a bucket boundary writes an artifact. The precise price + context ride in
    `meta`. Same gamma endpoint family paper_sim.py settles against. Observe-only — no trading."""
    mid = str(watch.get("market_id") or "").strip()
    if not mid:
        raise ValueError("polymarket requires 'market_id'")
    bucket = float(watch.get("bucket", 0.05)) or 0.05
    m = _fetch_json(f"https://gamma-api.polymarket.com/markets/{mid}")
    if isinstance(m, list):
        m = m[0] if m else {}
    op = m.get("outcomePrices")
    if isinstance(op, str):
        op = json.loads(op)
    if not op:
        raise ValueError(f"polymarket {mid}: no outcomePrices")
    yes = float(op[0])
    snapped = round(round(yes / bucket) * bucket, 4)   # quantized YES price
    slug = m.get("slug") or ""
    meta = {
        "title": f"{m.get('question') or mid} — YES ≈ {yes:.0%}",
        "market_id": mid,
        "yes_price": round(yes, 4),
        "volume": round(float(m.get("volume") or 0), 0),
        "link": f"https://polymarket.com/event/{slug}" if slug else "",
        "closed": m.get("closed"),
    }
    return {"value": f"{snapped:.2f}", "meta": meta}


def _adapter_local_file(watch: dict) -> dict:
    """Watch a LOCAL file (2026-07-04, reflex variants). watch: {"source":"local_file",
    "path":"~/code/...","mode":"hash|text|regex"[,"extract":pat]}. Missing file raises ->
    DEGRADED (a vanished brief is a signal, never silence). meta.title is set so artifact
    lanes (announce/news_lag) get a human headline. Read-only, local, no network."""
    path = os.path.expanduser(watch.get("path") or "")
    if not path or not os.path.isfile(path):
        raise FileNotFoundError(f"local_file: no file at {path!r}")
    with open(path, "r", errors="replace") as fh:
        body = fh.read()
    st = os.stat(path)
    base = os.path.basename(path)
    meta = {"path": path, "bytes": st.st_size,
            "mtime": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(st.st_mtime))}
    mode = watch.get("mode", "hash")
    if mode == "hash":
        meta.update(mode="hash", title=f"{base} updated ({st.st_size}b)")
        return {"value": "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest(), "meta": meta}
    if mode == "text":
        meta.update(mode="text", title=f"{base} updated")
        return {"value": body[:4000], "meta": meta}
    if mode == "regex":
        pat = watch.get("extract")
        if not pat:
            raise ValueError("local_file regex mode requires an 'extract' pattern")
        m = re.search(pat, body, re.M)
        val = m.group(0) if m else ""
        meta.update(mode="regex", title=(f"{base}: {val[:100]}" if val else f"{base}: (no match)"))
        return {"value": val, "meta": meta}
    raise ValueError(f"unknown local_file mode: {mode!r}")


def _adapter_polymarket_trades(watch: dict) -> dict:
    """Newest LARGE fill on a Polymarket market via public data-api /trades (2026-07-04, whale
    reflex). watch: {"source":"polymarket_trades","market_id":"..."|"condition_id":"0x...",
    "min_usd":1000,"limit":100,"url":"https://polymarket.com/event/<slug>"}. value = signature
    (tx hash prefix) of the latest fill >= min_usd, so a new whale print = a change; details in
    meta (meta.title carries the headline). Nothing above threshold -> value "quiet" with NO
    title, so title-gated lanes stay silent. Observe-only — no trading."""
    cid = str(watch.get("condition_id") or "").strip()
    if not cid:
        mid = str(watch.get("market_id") or "").strip()
        if not mid:
            raise ValueError("polymarket_trades requires 'condition_id' or 'market_id'")
        m = _fetch_json(f"https://gamma-api.polymarket.com/markets/{mid}")
        if isinstance(m, list):
            m = m[0] if m else {}
        cid = m.get("conditionId") or ""
        if not cid:
            raise ValueError(f"polymarket_trades: no conditionId for market {mid}")
    min_usd = float(watch.get("min_usd", 1000))
    limit = int(watch.get("limit", 100))
    trades = _fetch_json(f"https://data-api.polymarket.com/trades?market={cid}&limit={limit}")
    big = [t for t in (trades or [])
           if float(t.get("size") or 0) * float(t.get("price") or 0) >= min_usd]
    if not big:
        return {"value": "quiet", "meta": {"condition_id": cid, "min_usd": min_usd,
                                           "scanned": len(trades or [])}}
    t = max(big, key=lambda x: float(x.get("timestamp") or 0))
    usd = float(t["size"]) * float(t["price"])
    when = time.strftime("%H:%M UTC", time.gmtime(int(t.get("timestamp") or 0)))
    sig = (t.get("transactionHash") or f"{t.get('timestamp')}-{t.get('proxyWallet')}")[:18]
    return {"value": sig, "meta": {
        "title": (f"🐋 {t.get('title') or cid[:10]} — {t.get('side')} {t.get('outcome')} "
                  f"${usd:,.0f} @ {float(t['price']):.2f} ({when})"),
        "condition_id": cid, "usd": round(usd, 2), "side": t.get("side"),
        "outcome": t.get("outcome"), "price": float(t.get("price") or 0),
        "size": float(t.get("size") or 0), "wallet": t.get("proxyWallet"),
        "big_fills_in_window": len(big), "min_usd": min_usd}}


ADAPTERS = {
    "static_url": _adapter_static_url,
    "github_release": _adapter_github_release,
    "pypi_version": _adapter_pypi_version,
    "rss": _adapter_rss,
    "harvests": _adapter_harvests,
    "scrape": _adapter_scrape,
    "polymarket": _adapter_polymarket,
    "local_file": _adapter_local_file,
    "polymarket_trades": _adapter_polymarket_trades,
}


def extract_value(watch: dict) -> str:
    """Normalize a watch to its comparable value via its source adapter. Back-compat: a watch
    with no `source` defaults to `static_url` (so v1/v2 watchlists keep working unchanged).
    Raises on failure (caller treats that as DEGRADED, never 'no change'). Returns the value
    string; meta is attached out-of-band via the last-meta cache for the artifact."""
    source = watch.get("source", "static_url")
    fn = ADAPTERS.get(source)
    if not fn:
        raise ValueError(f"unknown source adapter: {source!r} (have: {sorted(ADAPTERS)})")
    result = fn(watch)
    _LAST_META[watch.get("name") or watch.get("url") or source] = result.get("meta", {})
    return result["value"]


_LAST_META: dict = {}   # name -> meta from the most recent extract (for artifact enrichment)


# ---------------- snapshot store ----------------

def _snap_path(name: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    return os.path.join(SNAP_DIR, f"{safe}.json")


def _load_snap(name: str):
    try:
        return json.load(open(_snap_path(name)))
    except Exception:
        return None


def _save_snap(name: str, value: str):
    os.makedirs(SNAP_DIR, exist_ok=True)
    json.dump({"name": name, "value": value, "updated": NOW()},
              open(_snap_path(name), "w"), indent=2)


# ---------------- v2: poll-state (cadence) + run logs ----------------

def _load_pollstate() -> dict:
    try:
        return json.load(open(POLLSTATE))
    except Exception:
        return {}


def _save_pollstate(d: dict):
    json.dump(d, open(POLLSTATE, "w"), indent=2)


def _config() -> dict:
    """Optional `_config` block in watchlist.json for radar-wide defaults."""
    if not os.path.exists(WATCHLIST):
        return {}
    try:
        data = json.load(open(WATCHLIST))
        return data.get("_config", {}) if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_runlog(summary: dict):
    """Append one JSON line per poll cycle to logs/watch-YYYY-MM-DD.log. Observability only."""
    os.makedirs(LOG_DIR, exist_ok=True)
    day = time.strftime("%Y-%m-%d")
    with open(os.path.join(LOG_DIR, f"watch-{day}.log"), "a") as fh:
        fh.write(json.dumps(summary) + "\n")


# ---------------- artifact (review-only) ----------------

def _write_artifact(watch: dict, old: str, new: str) -> str:
    os.makedirs(ART_DIR, exist_ok=True)
    name = watch["name"]
    stamp = time.strftime("%Y%m%d_%H%M%S")
    path = os.path.join(ART_DIR, f"{name}_{stamp}.md")
    # for hash/text the raw value can be long — show a trimmed view in the artifact.
    def show(v):
        v = v or "(empty)"
        return v if len(v) <= 600 else v[:600] + " …[truncated]"
    # source-agnostic locator (v3): static_url has url; github_release has repo; pypi_version
    # has package. Show whichever exists, plus the source + any adapter meta.
    source = watch.get("source", "static_url")
    locator = watch.get("url") or watch.get("repo") or watch.get("package") or "(n/a)"
    meta = _LAST_META.get(name) or {}
    meta_lines = "".join(f"\n- **{k}:** {v}" for k, v in meta.items() if v not in (None, ""))
    md = f"""# PILOT Watch change — {name}

> **REVIEW ONLY** — PILOT detected a change. No action was taken. You decide what (if anything) to do.

- **watch:** {name}
- **source:** {source}
- **locator:** {locator}
- **detected:** {NOW()}{meta_lines}

## Old value
```
{show(old)}
```

## New value
```
{show(new)}
```
"""
    open(path, "w").write(md)
    return path


# ---------------- poll ----------------

def load_watchlist() -> list[dict]:
    if not os.path.exists(WATCHLIST):
        return []
    data = json.load(open(WATCHLIST))
    return data.get("watches", data) if isinstance(data, dict) else data


def poll_once(only: str | None = None, dry_run: bool = False, *, respect_cadence: bool = False) -> dict:
    """Fetch each watch, compare to snapshot, write a review-only artifact on change.
    Returns a summary. NEVER auto-acts; on dry_run writes nothing (no snapshot, no artifact).

    v2: skips watches with enabled:false; with respect_cadence=True (the --watch loop), skips
    a watch polled more recently than its min_interval_sec; rate-limits between fetches."""
    cfg = _config()
    rate = float(cfg.get("rate_limit_sec", DEFAULT_RATE_LIMIT_SEC))
    default_min = int(cfg.get("min_interval_sec", DEFAULT_MIN_INTERVAL_SEC))
    pollstate = _load_pollstate()
    watches = load_watchlist()
    summary = {"started_at": NOW(), "checked": 0, "changed": 0, "first_seen": 0,
               "unchanged": 0, "degraded": 0, "skipped_disabled": 0, "skipped_not_due": 0,
               "artifacts": [], "errors": []}
    fetched = 0
    for w in watches:
        if only and w.get("name") != only:
            continue
        name = w.get("name") or w.get("url")
        if w.get("enabled") is False:
            summary["skipped_disabled"] += 1
            continue
        # cadence: in the --watch loop, don't re-poll a watch sooner than its min interval.
        if respect_cadence and not only:
            min_iv = int(w.get("min_interval_sec", default_min))
            last = pollstate.get(name, 0)
            if last and (time.time() - last) < min_iv:
                summary["skipped_not_due"] += 1
                continue
        summary["checked"] += 1
        if fetched and rate > 0:
            time.sleep(rate)   # politeness gap between consecutive fetches
        fetched += 1
        # DEGRADED is a distinct signal (HARVEST lesson) — a fetch error is NOT "no change".
        try:
            new = extract_value(w)
        except Exception as e:
            summary["degraded"] += 1
            summary["errors"].append(f"{name}: {type(e).__name__}: {e}")
            print(f"  ⚠️  DEGRADED {name}: {type(e).__name__}: {e}")
            continue
        if not dry_run:
            pollstate[name] = time.time()
        prev = _load_snap(name)
        if prev is None:
            summary["first_seen"] += 1
            print(f"  first-seen {name}: {str(new)[:70]}")
            if not dry_run:
                _save_snap(name, new)
            continue
        if prev.get("value") == new:
            summary["unchanged"] += 1
            print(f"  unchanged  {name}")
            continue
        # CHANGE
        summary["changed"] += 1
        if dry_run:
            print(f"  [dry-run] CHANGED {name}: {str(prev.get('value'))[:40]} -> {str(new)[:40]}")
            continue
        art = _write_artifact(w, prev.get("value", ""), new)
        _save_snap(name, new)
        summary["artifacts"].append(art)
        print(f"  CHANGED    {name} -> artifact {os.path.basename(art)}")
    if not dry_run:
        _save_pollstate(pollstate)
        _write_runlog(summary)
    return summary


def watch_loop(interval: int, max_cycles: int | None, only: str | None = None) -> None:
    """v2 scheduled local radar — a MANUAL FOREGROUND loop. Runs poll_once every `interval`
    seconds while this process stays open. NOT a daemon: Ctrl-C stops it, closing the terminal
    stops it, and it adds NO LaunchAgent/cron/autostart (that needs separate approval). It only
    decides WHEN to poll; output stays review-only."""
    print(f"[pilot_watch] RADAR (foreground loop) — interval={interval}s, "
          f"max_cycles={max_cycles or '∞'}. Ctrl-C to stop. NOT a daemon.")
    cycle = 0
    try:
        while max_cycles is None or cycle < max_cycles:
            cycle += 1
            print(f"\n--- cycle {cycle} @ {NOW()} ---")
            s = poll_once(only=only, respect_cadence=True)
            print(f"  checked={s['checked']} changed={s['changed']} "
                  f"not_due={s['skipped_not_due']} disabled={s['skipped_disabled']} "
                  f"degraded={s['degraded']}")
            if max_cycles is not None and cycle >= max_cycles:
                break
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n[pilot_watch] radar stopped (Ctrl-C).")


def main():
    argv = sys.argv[1:]
    only = None
    if "--name" in argv:
        i = argv.index("--name")
        only = argv[i + 1] if i + 1 < len(argv) else None
    if "--list" in argv:
        for w in load_watchlist():
            src = w.get("source", "static_url")
            detail = w.get("url") or w.get("repo") or w.get("package") or ""
            extra = f" [{w.get('mode','hash')}]" if src == "static_url" else ""
            dis = "" if w.get("enabled", True) else "  (disabled)"
            print(f"  {w.get('name'):24s} <{src}>{extra}  {detail}{dis}")
        return
    if "--watch" in argv:   # v2 scheduled local radar (manual foreground loop)
        def _argval(flag, default):
            if flag in argv:
                j = argv.index(flag)
                if j + 1 < len(argv):
                    try:
                        return int(argv[j + 1])
                    except ValueError:
                        pass
            return default
        interval = _argval("--interval", DEFAULT_LOOP_INTERVAL_SEC)
        max_cycles = _argval("--max-cycles", None)
        watch_loop(interval=interval, max_cycles=max_cycles, only=only)
        return
    if "--poll-once" in argv or "--dry-run" in argv:
        dry = "--dry-run" in argv
        print(f"[pilot_watch] {'DRY-RUN (writes nothing)' if dry else 'poll-once'} "
              f"{'(watch: ' + only + ')' if only else ''}")
        s = poll_once(only=only, dry_run=dry)
        print(f"\nchecked={s['checked']} changed={s['changed']} first_seen={s['first_seen']} "
              f"unchanged={s['unchanged']} degraded={s['degraded']}")
        if s["artifacts"]:
            print("artifacts:", ", ".join(os.path.basename(a) for a in s["artifacts"]))
        if s["degraded"]:
            print(f"⚠️  {s['degraded']} watch(es) DEGRADED (fetch failed — NOT 'no change'): "
                  + "; ".join(s["errors"]))
        return
    print(__doc__)


if __name__ == "__main__":
    main()
