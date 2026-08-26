#!/usr/bin/env python3
"""PILOT Watch v4 — Observer routing + Discord wall.

Routes selected REVIEW-ONLY watch artifacts to the Observer: synthesizes a single Markdown
digest and (only on explicit --send) posts it to the Observer's Discord channel. Read-only /
review-only end to end — Observer REPORTS, it does NOT act. No auto-remediation.

SAFETY (matches WATCH_ROADMAP invariants):
  - Default is --dry-run: builds + prints the digest, sends NOTHING.
  - --send is a GATED outbound action (a Discord post leaves the machine). It uses the
    sanctioned `openclaw message send` path; it does not invent a channel.
  - No new background automation; this runs only when invoked.
  - Routing is config-driven (route_rules below); nothing auto-remediates.

Channels (from openclaw.json bindings, verified 2026-05-31):
  observer        -> discord channel <DISCORD_CHANNEL_OBSERVER>   (the observer wall)
  market-observer -> discord channel <DISCORD_CHANNEL_MARKET>

Usage:
  python observer_route.py --dry-run            # build digest from artifacts/, print it
  python observer_route.py --dry-run --since 24h
  python observer_route.py --send               # GATED: post the digest to the observer channel
  python observer_route.py --send --to market   # route to market-observer channel instead
"""
from __future__ import annotations

import os
import re
import sys
import glob
import time
import json
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
ART_DIR = os.path.join(HERE, "artifacts")
ROUTED_LOG = os.path.join(HERE, "logs", "routed.json")  # what we've already posted (dedupe)

# Observer destinations — verified from openclaw.json agent bindings.
CHANNELS = {
    "observer": "<DISCORD_CHANNEL_OBSERVER>",
    "market": "<DISCORD_CHANNEL_MARKET>",
    "geopolitical": "<DISCORD_CHANNEL_GEOPOLITICAL>",   # 🌍 OBSERVER / #geopolitical-watch
}

# Routing rules: which artifacts go to which observer. Simple, declarative, review-only.
# (match on watch-name substring; first matching rule wins; everything matched routes there.)
ROUTE_RULES = [
    {"to": "market", "name_contains": ["price", "stock", "ticker"]},
    {"to": "geopolitical", "name_contains": ["geopolitical", "world", "trump", "tariff", "breaking", "news"]},
    {"to": "observer", "name_contains": []},   # default: everything else -> observer
]


def _parse_artifact(path: str) -> dict:
    """Pull the structured header fields out of a PILOT Watch artifact .md."""
    txt = open(path).read()
    def field(k):
        m = re.search(rf"^- \*\*{re.escape(k)}:\*\* (.+)$", txt, re.M)
        return m.group(1).strip() if m else None
    def block(title):
        m = re.search(rf"## {re.escape(title)}\n```\n(.*?)\n```", txt, re.S)
        return m.group(1).strip() if m else None
    return {
        "path": path,
        "file": os.path.basename(path),
        "watch": field("watch"),
        "source": field("source"),
        "locator": field("locator") or field("url"),
        "title": field("title"),          # news feeds carry the headline here
        "detected": field("detected"),
        "old": block("Old value"),
        "new": block("New value"),
        "mtime": os.path.getmtime(path),
    }


def _since_cutoff(since: str | None) -> float:
    if not since:
        return 0.0
    m = re.match(r"(\d+)([hd])", since.strip())
    if not m:
        return 0.0
    n, unit = int(m.group(1)), m.group(2)
    return time.time() - n * (3600 if unit == "h" else 86400)


def _route_for(name: str) -> str:
    nm = (name or "").lower()
    for rule in ROUTE_RULES:
        kws = rule.get("name_contains", [])
        if not kws or any(k in nm for k in kws):
            return rule["to"]
    return "observer"


def collect(since: str | None = None, dest_filter: str | None = None) -> list[dict]:
    arts = [_parse_artifact(p) for p in sorted(glob.glob(os.path.join(ART_DIR, "*.md")))]
    cutoff = _since_cutoff(since)
    out = []
    for a in arts:
        if a["mtime"] < cutoff:
            continue
        a["dest"] = _route_for(a["watch"])
        if dest_filter and a["dest"] != dest_filter:
            continue
        out.append(a)
    return out


def synthesize(arts: list[dict], dest: str) -> str:
    """Build the Observer digest — a plain, review-only Markdown summary. Observer reports;
    it does not recommend actions."""
    ts = time.strftime("%Y-%m-%d %H:%M")
    if not arts:
        return f"**PILOT Watch — Observer digest ({ts})**\n_No change artifacts to report._"
    lines = [f"**PILOT Watch — Observer digest ({ts})** · {len(arts)} change(s) · _review only_", ""]
    for a in arts:
        if a.get("title"):  # news feeds: show the headline, not the opaque guid
            lines.append(f"• **{a['watch']}** ({a['source']}) — {a['title']}")
        else:
            lines.append(f"• **{a['watch']}** ({a['source']}) — `{a['old']}` → `{a['new']}`")
        if a.get("locator"):
            lines.append(f"   ↳ {a['locator']}  ·  detected {a['detected']}")
    lines += ["", "_PILOT observed these changes; no action taken. Human decides._"]
    return "\n".join(lines)


def _send_discord(channel_id: str, message: str) -> dict:
    """Post via the sanctioned openclaw message-send path. Returns parsed result."""
    proc = subprocess.run(
        ["openclaw", "message", "send", "--channel", "discord",
         "--target", channel_id, "--message", message, "--json"],
        capture_output=True, text=True, timeout=60,
    )
    if proc.returncode != 0:
        return {"ok": False, "error": proc.stderr.strip()[:300] or proc.stdout.strip()[:300]}
    try:
        return {"ok": True, "result": json.loads(proc.stdout.strip())}
    except Exception:
        return {"ok": True, "raw": proc.stdout.strip()[:300]}


def main():
    argv = sys.argv[1:]
    dest_key = "observer"
    if "--to" in argv:
        i = argv.index("--to")
        if i + 1 < len(argv):
            cand = argv[i + 1]
            dest_key = cand if cand in CHANNELS else ("market" if cand.startswith("market") else "observer")
    since = None
    if "--since" in argv:
        i = argv.index("--since")
        since = argv[i + 1] if i + 1 < len(argv) else None

    arts = collect(since=since, dest_filter=dest_key)
    digest = synthesize(arts, dest_key)
    channel = CHANNELS[dest_key]

    if "--send" in argv:
        print(f"[observer_route] SEND -> {dest_key} (channel {channel}), {len(arts)} artifact(s)")
        print("---- message ----\n" + digest + "\n-----------------")
        res = _send_discord(channel, digest)
        if res.get("ok"):
            print("✅ posted:", json.dumps(res.get("result") or res.get("raw")))
        else:
            print("❌ send failed:", res.get("error"))
        return
    # default: dry-run
    print(f"[observer_route] DRY-RUN -> {dest_key} (channel {channel}); sends nothing")
    print("---- digest preview ----\n" + digest + "\n------------------------")
    print(f"\n{len(arts)} artifact(s) would route to '{dest_key}'. Use --send to post (gated).")


if __name__ == "__main__":
    main()
