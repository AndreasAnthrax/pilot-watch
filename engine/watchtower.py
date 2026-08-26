#!/usr/bin/env python3
"""PILOT Watch v5 — full watchtower: scoring, dedupe, confidence, memory, routing, approval queue.

The capstone. Where v4 routed artifacts straight to a (gated) post, v5 inserts an OPERATOR
APPROVAL QUEUE between detection and any outbound action, and adds importance scoring,
cross-source dedupe, confidence, and a memory of past signals. The pipeline of record:

    Radar observes  →  Observer synthesizes  →  PILOT drafts  →  HUMAN APPROVES  →  act

Nothing posts/acts without an explicit per-entry approval. Pure stdlib; review-only; no daemon.

Stages:
  1. ingest   — parse review-only artifacts (reuses observer_route's parser) into signals
  2. score    — importance 0..100 (source weight + semver bump magnitude + keyword bumps)
  3. dedupe   — collapse same-signal across sources; skip anything already in memory
  4. confidence — how sure we are this is a real, meaningful change (corroboration + source trust)
  5. memory   — record every seen signal (watch/memory.json) so it never re-queues
  6. queue    — write NEW, scored, deduped signals to the approval queue (pending), review-only
  7. approve/reject — operator decisions; only APPROVED entries are eligible to post
  8. post-approved — GATED outbound: route approved entries to observer/market + Discord send

Usage:
  python watchtower.py --ingest                 # artifacts -> score/dedupe/memory -> approval queue
  python watchtower.py --list-queue             # show pending (and recently decided) entries
  python watchtower.py --approve <id>           # mark a queue entry approved (no send yet)
  python watchtower.py --reject  <id> [reason]  # mark rejected (drops out of the pipeline)
  python watchtower.py --post-approved --dry-run   # preview what would post (default-safe)
  python watchtower.py --post-approved --send      # GATED: post approved entries, mark posted
"""
from __future__ import annotations

import os
import re
import sys
import json
import time
import hashlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import observer_route as obs   # reuse v4: artifact parser, routing, Discord send

MEMORY = os.path.join(HERE, "memory.json")        # every signal ever seen (dedupe + history)
QUEUE = os.path.join(HERE, "approval_queue.json")  # operator approval queue (the gate)
NOW = lambda: time.strftime("%Y-%m-%dT%H:%M:%S")

# Source trust (0..1) — structured APIs are more trustworthy than scraped HTML.
SOURCE_TRUST = {
    "github_release": 1.0, "pypi_version": 1.0, "rss": 0.85,
    "harvests": 0.8, "static_url": 0.7,
}
# Keywords that raise importance when seen in the watch name / values.
HOT_KEYWORDS = {"security": 30, "cve": 35, "breaking": 25, "deprecat": 20,
                "major": 15, "release": 5, "price": 15, "stock": 15}


# ---------------- helpers ----------------

def _load(path, default):
    try:
        return json.load(open(path))
    except Exception:
        return default


def _save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    json.dump(obj, open(path, "w"), indent=2)


def _signal_key(art: dict) -> str:
    """Stable identity for a change: watch + new value. Same change from two sources collapses
    only if watch+new match; cross-source dedupe also keys on (locator,new) below."""
    return hashlib.sha256(f"{art.get('watch')}|{art.get('new')}".encode()).hexdigest()[:16]


def _semver_bump(old: str, new: str) -> tuple[str, int]:
    """Classify a version bump. Returns (kind, score_bump). Major>minor>patch>none."""
    def nums(s):
        m = re.findall(r"\d+", s or "")
        return [int(x) for x in m[:3]] + [0] * (3 - min(len(m), 3))
    o, n = nums(old), nums(new)
    if o == n:
        return ("none", 0)
    if n[0] != o[0]:
        return ("major", 40)
    if n[1] != o[1]:
        return ("minor", 20)
    if n[2] != o[2]:
        return ("patch", 10)
    return ("other", 8)


def score_signal(art: dict) -> dict:
    """Importance 0..100 + confidence 0..1, deterministic. No ML."""
    src = art.get("source", "static_url")
    trust = SOURCE_TRUST.get(src, 0.6)
    base = int(trust * 20)  # 12..20 baseline by source
    kind, bump = _semver_bump(art.get("old"), art.get("new"))
    score = base + bump
    hay = f"{art.get('watch','')} {art.get('old','')} {art.get('new','')}".lower()
    hits = [(k, v) for k, v in HOT_KEYWORDS.items() if k in hay]
    score += sum(v for _, v in hits)
    score = max(0, min(100, score))
    # confidence: structured source + a recognizable version bump = high; vague hash diff = low.
    conf = trust
    if kind in ("major", "minor", "patch"):
        conf = min(1.0, conf + 0.1)
    if art.get("new", "").startswith("sha256:"):
        conf = max(0.3, conf - 0.3)  # opaque hash change — we know SOMETHING changed, not what
    return {"importance": score, "bump": kind,
            "keywords": [k for k, _ in hits], "confidence": round(conf, 2)}


# ---------------- stage 1-6: ingest -> queue ----------------

def ingest(since: str | None = None) -> dict:
    arts = obs.collect(since=since)  # v4 parser + routing already attached as art["dest"]
    memory = _load(MEMORY, {})
    queue = _load(QUEUE, {"pending": [], "decided": []})
    pending_keys = {e["key"] for e in queue["pending"]}
    summary = {"seen": len(arts), "new": 0, "deduped": 0, "already_known": 0, "queued": 0}

    # cross-source dedupe within this batch: collapse (locator,new) seen from >1 source.
    by_change: dict[str, list] = {}
    for a in arts:
        by_change.setdefault(f"{a.get('locator')}|{a.get('new')}", []).append(a)

    for change_key, group in by_change.items():
        # pick the most-trusted source as the representative; note corroboration.
        group.sort(key=lambda a: SOURCE_TRUST.get(a.get("source", ""), 0), reverse=True)
        rep = group[0]
        corroboration = len(group)
        if corroboration > 1:
            summary["deduped"] += corroboration - 1
        key = _signal_key(rep)
        if key in memory:
            summary["already_known"] += 1
            memory[key]["last_seen"] = NOW()
            memory[key]["times_seen"] = memory[key].get("times_seen", 1) + 1
            continue
        if key in pending_keys:
            summary["already_known"] += 1
            continue
        # NEW signal — score it, record memory, queue for approval.
        sc = score_signal(rep)
        if corroboration > 1:
            sc["confidence"] = round(min(1.0, sc["confidence"] + 0.1), 2)  # corroborated
        summary["new"] += 1
        memory[key] = {"key": key, "watch": rep.get("watch"), "first_seen": NOW(),
                       "last_seen": NOW(), "times_seen": 1, "new_value": rep.get("new")}
        queue["pending"].append({
            "id": key, "key": key, "watch": rep.get("watch"), "source": rep.get("source"),
            "dest": rep.get("dest"), "old": rep.get("old"), "new": rep.get("new"),
            "locator": rep.get("locator"), "detected": rep.get("detected"),
            "importance": sc["importance"], "confidence": sc["confidence"],
            "bump": sc["bump"], "keywords": sc["keywords"],
            "corroboration": corroboration, "status": "pending", "queued_at": NOW(),
        })
        summary["queued"] += 1

    # highest-importance first
    queue["pending"].sort(key=lambda e: e["importance"], reverse=True)
    _save(MEMORY, memory)
    _save(QUEUE, queue)
    return summary


# ---------------- stage 7: operator decisions ----------------

def _find(queue, qid, bucket="pending"):
    for e in queue[bucket]:
        if e["id"] == qid or e["id"].startswith(qid):
            return e
    return None


def decide(qid: str, decision: str, reason: str = "") -> bool:
    queue = _load(QUEUE, {"pending": [], "decided": []})
    e = _find(queue, qid, "pending")
    if not e:
        # allow re-approving an already-decided entry (e.g. approve after reject)
        e = _find(queue, qid, "decided")
        if not e:
            return False
        queue["decided"].remove(e)
    else:
        queue["pending"].remove(e)
    e["status"] = decision
    e["decided_at"] = NOW()
    if reason:
        e["reason"] = reason
    queue["decided"].append(e)
    _save(QUEUE, queue)
    return True


# ---------------- stage 8: post approved (GATED) ----------------

def post_approved(send: bool = False) -> dict:
    queue = _load(QUEUE, {"pending": [], "decided": []})
    approved = [e for e in queue["decided"] if e["status"] == "approved" and not e.get("posted")]
    out = {"approved_unposted": len(approved), "posted": 0, "by_dest": {}}
    if not approved:
        print("[watchtower] no approved-unposted entries.")
        return out
    # group by destination, build one digest per dest from the approved entries
    by_dest: dict[str, list] = {}
    for e in approved:
        by_dest.setdefault(e.get("dest", "observer"), []).append(e)
    for dest, entries in by_dest.items():
        ts = time.strftime("%Y-%m-%d %H:%M")
        lines = [f"**PILOT Watchtower — approved digest ({ts})** · {len(entries)} signal(s) · _human-approved_", ""]
        for e in sorted(entries, key=lambda x: x["importance"], reverse=True):
            kw = f" · {', '.join(e['keywords'])}" if e.get("keywords") else ""
            lines.append(f"• **{e['watch']}** ({e['source']}) `{e['old']}` → `{e['new']}`  "
                         f"[imp {e['importance']} · conf {e['confidence']} · {e['bump']}{kw}]")
            if e.get("locator"):
                lines.append(f"   ↳ {e['locator']}")
        lines += ["", "_Approved by operator. PILOT reports; agents act only after their own approval._"]
        digest = "\n".join(lines)
        channel = obs.CHANNELS.get(dest, obs.CHANNELS["observer"])
        print(f"\n---- dest={dest} (channel {channel}) ----\n{digest}\n----")
        if send:
            res = obs._send_discord(channel, digest)
            if res.get("ok"):
                mid = (res.get("result") or {}).get("payload", {}).get("result", {}).get("messageId")
                print(f"✅ posted to {dest}: {json.dumps(res.get('result') or res.get('raw'))}")
                for e in entries:
                    e["posted"] = True
                    e["posted_at"] = NOW()
                out["posted"] += len(entries)
            else:
                print(f"❌ send failed ({dest}): {res.get('error')}")
        out["by_dest"][dest] = len(entries)
    if send:
        _save(QUEUE, queue)
    return out


# ---------------- CLI ----------------

def _list_queue():
    queue = _load(QUEUE, {"pending": [], "decided": []})
    print(f"PENDING ({len(queue['pending'])}) — awaiting approval:")
    for e in queue["pending"]:
        print(f"  [{e['id']}] imp={e['importance']:>3} conf={e['confidence']} {e['bump']:<5} "
              f"{e['watch']} : {e['old']} -> {e['new']}  (dest={e['dest']})")
    decided = queue["decided"][-10:]
    if decided:
        print(f"\nDECIDED (last {len(decided)}):")
        for e in decided:
            post = " posted" if e.get("posted") else ""
            print(f"  [{e['id']}] {e['status']}{post}: {e['watch']} -> {e['new']}")


def main():
    argv = sys.argv[1:]
    def val(flag):
        if flag in argv:
            i = argv.index(flag)
            return argv[i + 1] if i + 1 < len(argv) else None
        return None

    if "--ingest" in argv:
        s = ingest(since=val("--since"))
        print(f"[watchtower] ingest: seen={s['seen']} new={s['new']} queued={s['queued']} "
              f"deduped={s['deduped']} already_known={s['already_known']}")
        return
    if "--list-queue" in argv:
        _list_queue(); return
    if "--approve" in argv:
        qid = val("--approve")
        print("approved" if decide(qid, "approved") else f"not found: {qid}")
        return
    if "--reject" in argv:
        qid = val("--reject")
        # reason = any trailing non-flag token after the id
        idx = argv.index("--reject")
        reason = argv[idx + 2] if idx + 2 < len(argv) and not argv[idx + 2].startswith("--") else ""
        print("rejected" if decide(qid, "rejected", reason) else f"not found: {qid}")
        return
    if "--post-approved" in argv:
        post_approved(send=("--send" in argv))
        return
    print(__doc__)


if __name__ == "__main__":
    main()
