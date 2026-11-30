#!/usr/bin/env python3
"""Week 3 Parlay Locks helpers (paper only).

Sizing (fractional Kelly / tiers), thin-slate skip + 3-leg fallback,
market performance, dual-track P/L stats, app-line verify, and overrides.

CLI (also exposed as `pl size|stats|markets|verify|override`):
  analytics.py size --probs 0.58,0.57,0.56,0.55,0.55
  analytics.py size data/slips/2026-11-25-morning.json
  analytics.py size --build data/candidates/2026-12-01-morning.json
  analytics.py stats
  analytics.py markets
  analytics.py verify data/slips/2026-12-01-morning.json
  analytics.py override data/slips/RUN.json L2 --flag line_moved --swap L7 --dry-run
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
REPO = os.environ.get("PL_REPO", "/home/box/parlay-locks/repo")

START_BANKROLL = 20.0
SOLID_THRESH = 0.543          # shaded; 5-pick Flex BE is 54.25%
SIZE_AVG_THRESH = 0.550       # skip below this average
# Tiers are half-open on the right except the top: [0.550, 0.565) low, [0.565, 0.585) solid, 0.585+ high
TIER_SOLID = 0.565
TIER_HIGH = 0.585
LOW_STAKE = 0.50
SOLID_STAKE = 1.00
HIGH_STAKE_CAP = 2.00
KELLY_FRACTION = 0.25
BANKROLL_FRACTION_CAP = 0.05
FLAT_STAKE = 1.0
STAKE_STEP = 0.25

# Legal soft-correlation market groups (same event only).
# A pair from two different groups on the same game is a soft stack we may take
# at most once per 5-leg (Bryce must confirm the in-app multiplier is un-nerfed).
CORR_GROUPS = {
    "NFL": {
        "qb": {"pass yards", "pass attempts", "pass completions", "pass tds", "passing yards", "passing tds"},
        "pass_catcher": {"receptions", "receiving yards", "rec yds"},
    },
    "NBA": {
        "playmaker": {"assists", "ast", "asts"},
        "scorer": {"points", "pts", "3pm", "3-pt made", "3-pointers made", "three pointers", "threes"},
    },
    "NHL": {
        "setup": {"assists", "points", "hockey points", "ppp", "power play points"},
        "finisher": {"sog", "shots on goal", "shots", "goals", "points", "hockey points"},
    },
}

MARKET_NORM = {
    "shots on goal": "SOG", "sog": "SOG", "shots": "SOG",
    "assists": "Assists", "ast": "Assists", "asts": "Assists",
    "rebounds": "Rebounds", "reb": "Rebounds", "rebs": "Rebounds",
    "3-pt made": "3PM", "3-pointers made": "3PM", "3pm": "3PM",
    "threes": "3PM", "three pointers": "3PM", "three-pointers": "3PM",
    "3-pointers": "3PM", "3 pointers made": "3PM",
    "points": "Points", "pts": "Points",
    "pts+rebs+asts": "PRA", "pra": "PRA",
    "points + rebounds + assists": "PRA", "pts + rebs + asts": "PRA",
    "pts+rebs": "PR", "pr": "PR", "points + rebounds": "PR",
    "fg made": "FG Made", "field goals": "FG Made", "fg": "FG Made",
    "fg attempted": "FG Attempted", "field goals attempted": "FG Attempted",
    "turnovers": "Turnovers", "to": "Turnovers",
    "receptions": "Receptions", "rec": "Receptions",
    "receiving yards": "Receiving Yards", "receiving yds": "Receiving Yards",
    "rec yds": "Receiving Yards", "rec yards": "Receiving Yards",
    "rush attempts": "Rush Attempts", "carries": "Rush Attempts", "rush att": "Rush Attempts",
    "rushing yards": "Rushing Yards", "rush yards": "Rushing Yards", "rush yds": "Rushing Yards",
    "pass tds": "Pass TDs", "passing tds": "Pass TDs", "pass td": "Pass TDs",
    "pass yards": "Pass Yards", "passing yards": "Pass Yards", "pass yds": "Pass Yards",
    "pass attempts": "Pass Attempts",
    "pass completions": "Pass Completions", "completions": "Pass Completions",
    "blocks": "Blocks", "steals": "Steals",
    "goals": "Goals", "saves": "Saves", "blocked shots": "Blocked Shots",
}

# Payout multiple including stake, keyed by hits. Missing counts pay 0.
PAYOUTS = {
    ("PrizePicks", "flex", 5): {5: 10.0, 4: 2.0, 3: 0.4},
    ("PrizePicks", "power", 5): {5: 20.0},
    ("Underdog", "flex", 5): {5: 10.0, 4: 2.5},
    ("Underdog", "standard", 5): {5: 20.0},
    ("Underdog", "flex", 3): {3: 3.25, 2: 1.09},
    ("Underdog", "standard", 3): {3: 6.5},
    ("Underdog", "standard", 2): {2: 3.5},
    ("PrizePicks", "power", 2): {2: 3.0},
    ("PrizePicks", "power", 3): {3: 6.0},
}

OVERRIDE_FLAGS = ("goblin", "demon", "line_moved", "mismatch")


# --------------- io / time ---------------

def now_et_iso() -> str:
    return datetime.now(ET).isoformat(timespec="seconds")


def repo_path(p: str | None = None) -> Path:
    if not p:
        return Path(REPO)
    return Path(p) if os.path.isabs(p) else Path(REPO) / p


def load_json(path: str) -> tuple[dict, Path]:
    p = repo_path(path)
    return json.loads(p.read_text(encoding="utf-8")), p


def write_json(path: Path, obj: dict) -> None:
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def dump(obj) -> None:
    print(json.dumps(obj, indent=2, default=str, ensure_ascii=False))


def _norm(s: str) -> str:
    s = (s or "").strip().lower()
    s = s.replace("é", "e").replace("è", "e").replace("ö", "o")
    s = re.sub(r"[.']", "", s)
    s = re.sub(r"\s+", " ", s)
    return s


def norm_market(market: str) -> str:
    raw = _norm(market).replace("_", " ")
    raw = raw.replace("+", "+")  # keep
    raw2 = raw.replace(" + ", "+")
    return MARKET_NORM.get(raw) or MARKET_NORM.get(raw2) or (market or "").strip() or "Unknown"


def norm_dir(pick: str) -> str:
    p = (pick or "").strip().lower()
    if p in ("under", "less"):
        return "Under"
    return "Over"


def side_of(pick: str) -> str:
    return "under" if norm_dir(pick) == "Under" else "over"


# --------------- bankroll / results ---------------

def iter_json(subdir: str):
    d = repo_path(f"data/{subdir}")
    if not d.is_dir():
        return
    for p in sorted(d.glob("*.json")):
        try:
            yield p, json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue


def current_bankroll(start: float = START_BANKROLL) -> dict:
    """Sum graded (non-pending) result pnl onto the starting paper bankroll."""
    pnl = 0.0
    n = 0
    pending = 0
    for _, doc in iter_json("results"):
        for s in doc.get("slips") or []:
            if s.get("outcome") == "pending":
                pending += 1
                continue
            if s.get("pnl") is None:
                continue
            pnl += float(s["pnl"])
            n += 1
    return {
        "start": start,
        "pnl": round(pnl, 2),
        "bankroll": round(start + pnl, 2),
        "graded_slips": n,
        "pending_slips": pending,
    }


def payout_table(platform: str, play_type: str, size: int) -> dict[int, float]:
    key = ((platform or "PrizePicks"), (play_type or "flex").lower(), int(size))
    if key in PAYOUTS:
        return PAYOUTS[key]
    # sensible defaults by size
    if int(size) == 5:
        return PAYOUTS[("PrizePicks", "flex", 5)]
    if int(size) == 3:
        return PAYOUTS[("Underdog", "flex", 3)]
    return PAYOUTS[("Underdog", "standard", 2)]


def payout_multiple(hits: int, size: int, platform: str, play_type: str) -> float:
    table = payout_table(platform, play_type, size)
    return float(table.get(int(hits), 0.0))


# --------------- Kelly / sizing ---------------

def _outcome_probs(probs: list[float]) -> dict[int, float]:
    """Probability of exactly k hits assuming independent legs."""
    n = len(probs)
    out = {k: 0.0 for k in range(n + 1)}

    def rec(i, hits, p):
        if i == n:
            out[hits] += p
            return
        rec(i + 1, hits + 1, p * probs[i])
        rec(i + 1, hits, p * (1.0 - probs[i]))

    rec(0, 0, 1.0)
    return out


def expected_payout(probs: list[float], platform: str, play_type: str) -> float:
    size = len(probs)
    table = payout_table(platform, play_type, size)
    dist = _outcome_probs(probs)
    return sum(dist[k] * float(table.get(k, 0.0)) for k in dist)


def full_kelly_fraction(probs: list[float], platform: str, play_type: str) -> float:
    """Maximize E[log(1 + f*(R-1))] for Flex/Power payouts. Returns f* in [0, 0.99]."""
    size = len(probs)
    if size < 2 or any(p is None for p in probs):
        return 0.0
    table = payout_table(platform, play_type, size)
    dist = _outcome_probs([float(p) for p in probs])
    outcomes = []
    for k, pk in dist.items():
        if pk <= 0:
            continue
        r = float(table.get(k, 0.0))
        outcomes.append((pk, r - 1.0))
    if not outcomes:
        return 0.0

    def ev_log(f: float) -> float:
        s = 0.0
        for pk, profit in outcomes:
            wealth = 1.0 + f * profit
            if wealth <= 1e-12:
                return -1e12
            s += pk * math.log(wealth)
        return s

    # If even a tiny bet has non-positive log-EV vs f=0 (EV<=1), Kelly is 0.
    ev = sum(pk * (1.0 + profit) for pk, profit in outcomes)
    if ev <= 1.0:
        return 0.0
    lo, hi = 0.0, 0.99
    # tighten hi so 1+f*(R-1)>0 for the worst outcome (R=0 => f<1, already)
    for _ in range(60):
        m1 = lo + (hi - lo) / 3.0
        m2 = hi - (hi - lo) / 3.0
        if ev_log(m1) < ev_log(m2):
            lo = m1
        else:
            hi = m2
    f = (lo + hi) / 2.0
    return 0.0 if ev_log(f) <= ev_log(0.0) else round(f, 6)


def round_to_quarter(x: float, cap: float | None = None) -> float:
    if x <= 0:
        return 0.0
    stepped = round(x / STAKE_STEP) * STAKE_STEP
    # Python's banker's rounding on exact .125/.375 can go the wrong way; snap .xx5 up.
    if abs(stepped - x) == STAKE_STEP / 2 and stepped < x:
        stepped += STAKE_STEP
    stepped = round(stepped, 2)
    if cap is not None and stepped > cap + 1e-9:
        stepped = math.floor(cap / STAKE_STEP) * STAKE_STEP
        stepped = round(stepped, 2)
    return max(0.0, stepped)


def size_slip(
    probs: list[float],
    *,
    platform: str = "PrizePicks",
    play_type: str = "flex",
    bankroll: float | None = None,
    solid_thresh: float = SOLID_THRESH,
) -> dict:
    """Deterministic stake from shaded leg probabilities.

    Below threshold (<55.0% avg or <3 solid legs): $0 SKIP
    55.0–56.4%: $0.50
    56.5–58.4%: $1.00
    58.5%+: min($2.00, 1/4 Kelly, 5% of bankroll), rounded to $0.25
    """
    clean = [float(p) for p in probs if p is not None]
    n = len(clean)
    avg = (sum(clean) / n) if n else 0.0
    n_solid = sum(1 for p in clean if p > solid_thresh)
    br = current_bankroll()["bankroll"] if bankroll is None else float(bankroll)
    cap = BANKROLL_FRACTION_CAP * br
    kelly_full = full_kelly_fraction(clean, platform, play_type) if n >= 2 else 0.0
    kelly_q = kelly_full * KELLY_FRACTION
    ev = expected_payout(clean, platform, play_type) if n >= 2 else 0.0

    reason = ""
    tier = "skip"
    stake = 0.0
    if n < 3 or n_solid < 3 or avg < SIZE_AVG_THRESH:
        tier = "skip"
        stake = 0.0
        missing = []
        if n < 3:
            missing.append(f"only {n} priced legs")
        elif n_solid < 3:
            missing.append(f"only {n_solid} solid legs (>{solid_thresh:.1%} shaded)")
        if avg < SIZE_AVG_THRESH:
            missing.append(f"avg {avg:.1%} < {SIZE_AVG_THRESH:.1%} threshold")
        reason = "SKIP: " + "; ".join(missing) if missing else "SKIP"
    elif avg < TIER_SOLID:
        tier = "low"
        stake = LOW_STAKE
        reason = f"low edge ({avg:.1%} avg) → ${stake:.2f}"
    elif avg < TIER_HIGH:
        tier = "solid"
        stake = SOLID_STAKE
        reason = f"solid edge ({avg:.1%} avg) → ${stake:.2f}"
    else:
        tier = "high"
        raw = min(HIGH_STAKE_CAP, kelly_q * br if br > 0 else 0.0, cap)
        stake = round_to_quarter(raw, cap=min(HIGH_STAKE_CAP, cap))
        if stake < STAKE_STEP:
            # High-conviction but tiny bankroll cap — still take the low-tier floor if cap allows.
            stake = round_to_quarter(min(LOW_STAKE, cap), cap=cap) if cap >= STAKE_STEP / 2 else 0.0
        if stake <= 0:
            tier = "skip"
            reason = f"high conviction ({avg:.1%}) but bankroll cap ${cap:.2f} is below ${STAKE_STEP:.2f}"
        else:
            reason = (
                f"high conviction ({avg:.1%} avg) → ${stake:.2f} "
                f"(min of $2.00, 1/4 Kelly ${kelly_q * br:.2f}, 5% of ${br:.2f} = ${cap:.2f})"
            )

    return {
        "ok": True,
        "tier": tier,
        "stake": stake,
        "flat_stake": FLAT_STAKE,
        "avg_leg_prob": round(avg, 6),
        "n_legs": n,
        "n_solid": n_solid,
        "solid_thresh": solid_thresh,
        "size_avg_thresh": SIZE_AVG_THRESH,
        "bankroll": round(br, 2),
        "bankroll_cap": round(cap, 2),
        "kelly_full": round(kelly_full, 6),
        "kelly_quarter": round(kelly_q, 6),
        "expected_payout_per_dollar": round(ev, 6),
        "expected_value_per_dollar": round(ev - 1.0, 6) if ev else 0.0,
        "platform": platform,
        "play_type": play_type,
        "reason": reason,
        "probs": [round(p, 6) for p in clean],
    }


# --------------- slip construction (thin slate / fallback) ---------------

def _leg_prob(leg: dict) -> float | None:
    if leg.get("est_prob") is not None:
        try:
            return float(leg["est_prob"])
        except (TypeError, ValueError):
            return None
    return None


def _vetoed_ids(panel: dict | None) -> set[str]:
    out = set()
    if not panel:
        return out
    for c in panel.get("consensus") or []:
        veto = c.get("veto")
        if isinstance(veto, bool):
            if veto:
                out.add(c.get("leg_id"))
        elif (c.get("cut") or 0) >= 1:
            out.add(c.get("leg_id"))
    return {i for i in out if i}


def _corr_group(sport: str, market: str) -> str | None:
    groups = CORR_GROUPS.get((sport or "").upper()) or {}
    mk = _norm(market).replace("_", " ")
    hits = [name for name, aliases in groups.items() if mk in aliases]
    # "points" sits in both NHL groups; treat as finisher if that's the only hit besides setup
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        return hits[0]
    return None


def correlated_pairs(legs: list[dict]) -> list[dict]:
    """Soft same-game stacks (QB+WR, PG ast+teammate pts, C ast+winger SOG)."""
    by_event = defaultdict(list)
    for lg in legs:
        ev = _norm(lg.get("event") or "")
        if ev:
            by_event[ev].append(lg)
    pairs = []
    for ev, group in by_event.items():
        if len(group) < 2:
            continue
        for i, a in enumerate(group):
            ga = _corr_group(a.get("sport") or "", a.get("market") or "")
            if not ga:
                continue
            for b in group[i + 1 :]:
                gb = _corr_group(b.get("sport") or "", b.get("market") or "")
                if not gb or gb == ga:
                    continue
                # same sport implied by event grouping, but require it
                if (a.get("sport") or "").upper() != (b.get("sport") or "").upper():
                    continue
                pairs.append({
                    "event": a.get("event"),
                    "sport": a.get("sport"),
                    "a": {"id": a.get("id"), "player": a.get("player"), "market": a.get("market"), "group": ga},
                    "b": {"id": b.get("id"), "player": b.get("player"), "market": b.get("market"), "group": gb},
                    "note": "soft same-game correlation — confirm the in-app payout is not nerfed",
                })
    return pairs


def _distinct_events(legs: list[dict]) -> int:
    return len({_norm(l.get("event") or "") for l in legs if l.get("event")})


def recommend_slip(candidates: dict, panel: dict | None = None, *, bankroll: float | None = None) -> dict:
    """Week 3 construction: 5-leg PP Flex, else 3-leg UD Flex, else PASS."""
    legs = list(candidates.get("legs") or [])
    by_id = {l.get("id"): l for l in legs}
    vetoed = _vetoed_ids(panel)
    usable = [l for l in legs if l.get("id") not in vetoed and _leg_prob(l) is not None]
    solid = [l for l in usable if (_leg_prob(l) or 0) > SOLID_THRESH]
    solid.sort(key=lambda l: (_leg_prob(l) or 0), reverse=True)
    # Week 3 market rule: push historically weak markets to the back;
    # only use them in the top 3 when the shaded edge is exceptional (≥60%).
    try:
        weak_keys = {
            (m["sport"], m["market"], m["direction"])
            for m in market_report()["weak_markets"]
        }
    except Exception:
        weak_keys = set()

    def _is_weak(leg: dict) -> bool:
        return (
            (leg.get("sport") or "").upper(),
            norm_market(leg.get("market") or ""),
            norm_dir(leg.get("pick") or ""),
        ) in weak_keys

    preferred = [l for l in solid if not _is_weak(l)]
    exceptional_weak = [l for l in solid if _is_weak(l) and (_leg_prob(l) or 0) >= 0.60]
    # Rank non-weak first, then exceptional weak. A weak leg may never occupy slot 4 or 5.
    ranked = preferred + exceptional_weak
    if ranked:
        solid = ranked

    def pack(chosen: list[dict], size: int, platform: str, play_type: str, multiplier: float) -> dict:
        probs = [_leg_prob(l) for l in chosen]
        sizing = size_slip(probs, platform=platform, play_type=play_type, bankroll=bankroll)
        unused = [l for l in solid if l.get("id") not in {x.get("id") for x in chosen}]
        backups = unused[:2]
        pairs = correlated_pairs(chosen)
        too_many = len(pairs) > 1
        return {
            "action": "skip" if sizing["stake"] <= 0 else "play",
            "size": size,
            "platform": platform,
            "play_type": play_type,
            "payout_multiplier": multiplier,
            "legs": [l.get("id") for l in chosen],
            "leg_details": [
                {
                    "id": l.get("id"),
                    "player": l.get("player"),
                    "market": l.get("market"),
                    "line": l.get("line"),
                    "pick": l.get("pick"),
                    "sport": l.get("sport"),
                    "event": l.get("event"),
                    "est_prob": _leg_prob(l),
                }
                for l in chosen
            ],
            "backups": [l.get("id") for l in backups],
            "backup_details": [
                {
                    "id": l.get("id"),
                    "player": l.get("player"),
                    "market": l.get("market"),
                    "line": l.get("line"),
                    "pick": l.get("pick"),
                    "sport": l.get("sport"),
                    "event": l.get("event"),
                    "est_prob": _leg_prob(l),
                }
                for l in backups
            ],
            "correlated_pairs": pairs,
            "correlation_ok": (not too_many) and (
                size < 5 or _distinct_events(chosen) >= 4 or (size == 5 and _distinct_events(chosen) >= 4)
            ),
            "n_distinct_games": _distinct_events(chosen),
            "sizing": sizing,
            "vetoed": sorted(i for i in vetoed if i),
            "n_solid": len(solid),
            "n_usable": len(usable),
        }

    # Prefer a 5-leg when 5+ clean legs average at least 55%.
    best5 = []
    for l in solid:
        if len(best5) >= 5:
            break
        # never use a weak-market leg as #4 or #5
        if _is_weak(l) and len(best5) >= 3:
            continue
        best5.append(l)
    if len(best5) >= 5:
        avg5 = sum(_leg_prob(l) or 0 for l in best5) / 5
        if avg5 >= SIZE_AVG_THRESH:
            rec = pack(best5, 5, "PrizePicks", "flex", 10.0)
            if rec["sizing"]["stake"] > 0:
                rec["action"] = "play"
                rec["reason"] = (
                    f"5+ solid legs (n={len(solid)}), best-5 avg {avg5:.1%} ≥ 55% → "
                    f"PrizePicks 5-pick Flex, {rec['sizing']['reason']}"
                )
                return rec
        # Fall back to the best 3 if the 5-leg average is thin.
        pool3 = preferred or solid
        best3 = pool3[:3]
        avg3 = sum(_leg_prob(l) or 0 for l in best3) / 3 if best3 else 0.0
        if len(best3) >= 3 and avg3 >= SIZE_AVG_THRESH:
            rec = pack(best3, 3, "Underdog", "flex", 3.25)
            rec["reason"] = (
                f"Best-5 avg {avg5:.1%} < 55%; best-3 avg {avg3:.1%} → "
                f"Underdog 3-pick Flex fallback, {rec['sizing']['reason']}"
            )
            return rec
        return {
            "action": "pass",
            "size": 0,
            "platform": None,
            "play_type": None,
            "payout_multiplier": 0,
            "legs": [],
            "backups": [],
            "pass": True,
            "pass_reason": (
                f"Solid legs exist (n={len(solid)}) but averages are below the 55% play threshold "
                f"(best-5 {avg5:.1%}, best-3 {avg3:.1%}). $0 risked."
            ),
            "sizing": size_slip([_leg_prob(l) for l in best5], platform="PrizePicks", play_type="flex", bankroll=bankroll),
            "vetoed": sorted(i for i in vetoed if i),
            "n_solid": len(solid),
            "n_usable": len(usable),
            "stake": 0.0,
            "flat_stake": FLAT_STAKE,
        }

    if len(solid) >= 3:
        best3 = solid[:3]
        avg3 = sum(_leg_prob(l) or 0 for l in best3) / 3
        rec = pack(best3, 3, "Underdog", "flex", 3.25)
        if avg3 >= SIZE_AVG_THRESH and rec["sizing"]["stake"] > 0:
            rec["reason"] = (
                f"Only {len(solid)} solid legs (need 5+ for a 5-leg) → "
                f"Underdog 3-pick Flex, {rec['sizing']['reason']}"
            )
            return rec
        return {
            "action": "pass",
            "size": 0,
            "pass": True,
            "pass_reason": (
                f"Only {len(solid)} solid legs; best-3 avg {avg3:.1%} is below the 55% play threshold. $0 risked."
            ),
            "legs": [],
            "backups": [],
            "sizing": rec["sizing"],
            "vetoed": sorted(i for i in vetoed if i),
            "n_solid": len(solid),
            "n_usable": len(usable),
            "stake": 0.0,
            "flat_stake": FLAT_STAKE,
        }

    return {
        "action": "pass",
        "size": 0,
        "pass": True,
        "pass_reason": (
            f"Thin slate: {len(solid)} solid legs (shaded > {SOLID_THRESH:.1%}); need 3+ to play. $0 risked."
        ),
        "legs": [],
        "backups": [],
        "vetoed": sorted(i for i in vetoed if i),
        "n_solid": len(solid),
        "n_usable": len(usable),
        "stake": 0.0,
        "flat_stake": FLAT_STAKE,
    }


def pass_document(run: str, date: str, snapshot: str, reason: str, rec: dict | None = None) -> dict:
    doc = {
        "schema": "slips/v1",
        "run": run,
        "date": date,
        "snapshot": snapshot,
        "created_at": now_et_iso(),
        "author": "parlay-locks",
        "paper": True,
        "pass": True,
        "pass_reason": reason,
        "notes": reason,
        "slips": [],
    }
    if rec:
        if rec.get("backups"):
            doc["backups"] = rec["backups"]
        if rec.get("n_solid") is not None:
            doc["n_solid"] = rec["n_solid"]
    return doc


# --------------- markets / stats ---------------

def _load_all_runs() -> dict[str, dict]:
    """Join candidates, slips, results by run id."""
    runs: dict[str, dict] = {}

    def slot(run: str) -> dict:
        if run not in runs:
            date, _, snap = run.partition("-")
            # run is YYYY-MM-DD-morning|pregame
            m = re.match(r"^(\d{4}-\d{2}-\d{2})-(morning|pregame)$", run or "")
            runs[run] = {
                "id": run,
                "date": m.group(1) if m else date,
                "snapshot": m.group(2) if m else snap,
                "candidates": None,
                "slips": None,
                "results": None,
            }
        return runs[run]

    for _, doc in iter_json("candidates"):
        if doc.get("run"):
            slot(doc["run"])["candidates"] = doc
    for _, doc in iter_json("slips"):
        if doc.get("run"):
            slot(doc["run"])["slips"] = doc
    for _, doc in iter_json("results"):
        if doc.get("run"):
            slot(doc["run"])["results"] = doc
    return dict(sorted(runs.items()))


def _week_of(date: str) -> str:
    if not date:
        return "unknown"
    if date <= "2026-11-18":
        return "week1"
    if date <= "2026-11-25":
        return "week2"
    if date <= "2026-12-07":
        return "week3"
    return "later"


def lock_raw_prob(lock_entry: dict | None, cand: dict | None) -> float | None:
    """Market-raw (unshaded) probability of our side at lock, for CLV."""
    src = lock_entry or {}
    if src.get("est_prob_raw") is not None:
        try:
            return float(src["est_prob_raw"])
        except (TypeError, ValueError):
            pass
    if cand and cand.get("est_prob_raw") is not None:
        try:
            return float(cand["est_prob_raw"])
        except (TypeError, ValueError):
            pass
    # Infer: unders were shaded −3 pts into est_prob.
    pick = (src.get("pick") or (cand or {}).get("pick") or "")
    est = src.get("est_prob")
    if est is None and cand:
        est = cand.get("est_prob")
    if est is None:
        return None
    try:
        est = float(est)
    except (TypeError, ValueError):
        return None
    if side_of(pick) == "under":
        return min(1.0, est + 0.03)
    return est


def _flat_from_result(res: dict, slip: dict | None) -> tuple[float, float, float]:
    """Return (flat_stake, flat_payout, flat_pnl)."""
    if res.get("flat_pnl") is not None and res.get("flat_stake") is not None:
        return (
            float(res.get("flat_stake") or FLAT_STAKE),
            float(res.get("flat_payout") or 0.0),
            float(res["flat_pnl"]),
        )
    flat = float((slip or {}).get("flat_stake") or res.get("flat_stake") or FLAT_STAKE)
    stake = float(res.get("stake") or 0.0)
    payout = float(res.get("payout") or 0.0)
    pnl = float(res.get("pnl") or 0.0)
    if stake > 0:
        ratio = flat / stake
        return flat, round(payout * ratio, 4), round(pnl * ratio, 4)
    # $0 skip has no flat comparison
    return flat, 0.0, 0.0


def collect_legs(*, slip_only: bool = False) -> list[dict]:
    """Graded candidate (or slip-only) legs with sport/market/dir, est, outcome, CLV."""
    rows = []
    runs = _load_all_runs()
    for run in runs.values():
        cand = run.get("candidates") or {}
        slips = run.get("slips") or {}
        results = run.get("results") or {}
        by_id = {l.get("id"): l for l in (cand.get("legs") or [])}
        res_by = {l.get("leg_id"): l for l in (results.get("legs") or [])}
        slip_leg_ids = set()
        for s in slips.get("slips") or []:
            for lid in s.get("legs") or []:
                slip_leg_ids.add(lid)
        close = slips.get("close_prices") or {}
        lock = slips.get("lock_prices") or {}
        ids = slip_leg_ids if slip_only else set(by_id) | set(res_by)
        # If asking for all candidates, iterate candidate order; include graded-only if no cand
        order = [l.get("id") for l in (cand.get("legs") or [])]
        for lid in res_by:
            if lid not in order:
                order.append(lid)
        for lid in order:
            if lid not in ids and not slip_only:
                continue
            if slip_only and lid not in slip_leg_ids:
                continue
            if not slip_only and lid not in by_id and lid not in res_by:
                continue
            lg = by_id.get(lid) or {}
            rs = res_by.get(lid) or {}
            outcome = rs.get("outcome")
            if outcome not in ("hit", "miss"):
                continue
            close_row = close.get(lid) or {}
            clv = close_row.get("clv_pp")
            try:
                clv = float(clv) if clv is not None else None
            except (TypeError, ValueError):
                clv = None
            rows.append({
                "run": run["id"],
                "date": run["date"],
                "snapshot": run["snapshot"],
                "week": _week_of(run["date"]),
                "leg_id": lid,
                "on_slip": lid in slip_leg_ids,
                "sport": (lg.get("sport") or "UNK").upper(),
                "market": norm_market(lg.get("market") or close_row.get("market") or lock.get(lid, {}).get("market") or "?"),
                "market_raw": lg.get("market"),
                "direction": norm_dir(lg.get("pick") or lock.get(lid, {}).get("pick") or ""),
                "pick": lg.get("pick"),
                "player": lg.get("player"),
                "line": lg.get("line"),
                "est_prob": _leg_prob(lg),
                "outcome": outcome,
                "hit": outcome == "hit",
                "clv_pp": clv,
            })
    return rows


def _agg_markets(rows: list[dict]) -> list[dict]:
    buckets: dict[tuple, dict] = {}
    for r in rows:
        key = (r["sport"], r["market"], r["direction"])
        b = buckets.setdefault(key, {
            "sport": r["sport"], "market": r["market"], "direction": r["direction"],
            "hits": 0, "misses": 0, "est_sum": 0.0, "est_n": 0,
            "clv_sum": 0.0, "clv_n": 0, "slip_n": 0, "slip_hits": 0,
        })
        if r["hit"]:
            b["hits"] += 1
        else:
            b["misses"] += 1
        if r.get("est_prob") is not None:
            b["est_sum"] += r["est_prob"]
            b["est_n"] += 1
        if r.get("clv_pp") is not None:
            b["clv_sum"] += r["clv_pp"]
            b["clv_n"] += 1
        if r.get("on_slip"):
            b["slip_n"] += 1
            if r["hit"]:
                b["slip_hits"] += 1
    out = []
    for b in buckets.values():
        n = b["hits"] + b["misses"]
        hit_pct = b["hits"] / n if n else None
        avg_est = b["est_sum"] / b["est_n"] if b["est_n"] else None
        cal = (hit_pct - avg_est) if (hit_pct is not None and avg_est is not None) else None
        weak = bool(n >= 8 and hit_pct is not None and hit_pct < 0.50)
        hot = bool(n >= 8 and hit_pct is not None and hit_pct >= 0.58)
        caution = bool(
            (not weak) and n >= 12 and cal is not None and cal <= -0.08
        )
        out.append({
            "sport": b["sport"],
            "market": b["market"],
            "direction": b["direction"],
            "n": n,
            "wins": b["hits"],
            "losses": b["misses"],
            "record": f"{b['hits']}-{b['misses']}",
            "hit_pct": round(hit_pct, 4) if hit_pct is not None else None,
            "avg_est_prob": round(avg_est, 4) if avg_est is not None else None,
            "calibration": round(cal, 4) if cal is not None else None,
            "avg_clv_pp": round(b["clv_sum"] / b["clv_n"], 2) if b["clv_n"] else None,
            "n_clv": b["clv_n"],
            "slip_n": b["slip_n"],
            "slip_hit_pct": round(b["slip_hits"] / b["slip_n"], 4) if b["slip_n"] else None,
            "flag": "weak" if weak else ("caution" if caution else ("hot" if hot else "")),
            "rule": (
                "DOWNWEIGHT/SKIP unless shaded edge is exceptional (≥60% and 4+ books)"
                if weak else (
                    "caution — prefer other markets; do not use as legs 4–5"
                    if caution else ("preferred" if hot else "")
                )
            ),
        })
    out.sort(key=lambda r: (-r["n"], r["sport"], r["market"], r["direction"]))
    return out


def market_report() -> dict:
    all_rows = collect_legs(slip_only=False)
    slip_rows = [r for r in all_rows if r["on_slip"]]
    return {
        "generated_at": now_et_iso(),
        "scope": "graded candidate legs Nov 12 onward (hit/miss only; pushes/voids/pending excluded)",
        "n_candidate_legs": len(all_rows),
        "n_slip_legs": len(slip_rows),
        "candidate_hit_pct": round(sum(1 for r in all_rows if r["hit"]) / len(all_rows), 4) if all_rows else None,
        "slip_hit_pct": round(sum(1 for r in slip_rows if r["hit"]) / len(slip_rows), 4) if slip_rows else None,
        "markets": _agg_markets(all_rows),
        "weak_markets": [m for m in _agg_markets(all_rows) if m["flag"] == "weak"],
        "hot_markets": [m for m in _agg_markets(all_rows) if m["flag"] == "hot"],
        "week3_rule": (
            "Downweight or skip any (sport, market, direction) with hit rate <50% on at least 8 "
            "graded candidate legs, unless that day's shaded edge is exceptional (≥60% with 4+ books "
            "and a clean role/injury picture). Never use a weak-market leg as #4 or #5 on a 5-leg."
        ),
    }


def stats_report() -> dict:
    runs = _load_all_runs()
    br = current_bankroll()
    slip_rows = []
    clv_vals = []
    for run in runs.values():
        slips_doc = run.get("slips") or {}
        results = run.get("results") or {}
        slip_by = {s.get("id"): s for s in (slips_doc.get("slips") or [])}
        close = slips_doc.get("close_prices") or {}
        for lid, row in close.items():
            if row.get("clv_pp") is not None:
                try:
                    clv_vals.append(float(row["clv_pp"]))
                except (TypeError, ValueError):
                    pass
        for res in results.get("slips") or []:
            if res.get("outcome") == "pending":
                continue
            slip = slip_by.get(res.get("id")) or {}
            flat_stake, flat_payout, flat_pnl = _flat_from_result(res, slip)
            slip_rows.append({
                "id": res.get("id"),
                "run": run["id"],
                "date": run["date"],
                "snapshot": run["snapshot"],
                "week": _week_of(run["date"]),
                "size": res.get("size"),
                "platform": slip.get("platform") or res.get("platform"),
                "play_type": slip.get("play_type") or res.get("play_type"),
                "stake": float(res.get("stake") or 0),
                "payout": float(res.get("payout") or 0),
                "pnl": float(res.get("pnl") or 0),
                "flat_stake": flat_stake,
                "flat_payout": flat_payout,
                "flat_pnl": flat_pnl,
                "outcome": res.get("outcome"),
                "cashed": res.get("outcome") in ("win", "partial"),
            })

    def summarize(rows: list[dict], key: str, *, with_bankroll: bool = False) -> dict:
        pnl = sum(r[key] for r in rows)
        staked = sum(r["stake"] if key == "pnl" else r["flat_stake"] for r in rows)
        wins = sum(1 for r in rows if r["cashed"])
        out = {
            "n": len(rows),
            "cashed": wins,
            "staked": round(staked, 2),
            "pnl": round(pnl, 2),
            "roi": round(pnl / staked, 4) if staked else None,
        }
        if with_bankroll:
            out["bankroll"] = round(START_BANKROLL + pnl, 2)
        return out

    cand_rows = collect_legs(slip_only=False)
    slip_legs = [r for r in cand_rows if r["on_slip"]]

    def leg_sum(rows):
        n = len(rows)
        hits = sum(1 for r in rows if r["hit"])
        ests = [r["est_prob"] for r in rows if r["est_prob"] is not None]
        clvs = [r["clv_pp"] for r in rows if r["clv_pp"] is not None]
        return {
            "n": n,
            "hits": hits,
            "hit_pct": round(hits / n, 4) if n else None,
            "avg_est_prob": round(sum(ests) / len(ests), 4) if ests else None,
            "calibration": round((hits / n) - (sum(ests) / len(ests)), 4) if n and ests else None,
            "avg_clv_pp": round(sum(clvs) / len(clvs), 2) if clvs else None,
            "n_clv": len(clvs),
        }

    by_size = {str(sz): summarize([r for r in slip_rows if r["size"] == sz], "pnl") for sz in (2, 3, 5)}
    by_size_flat = {str(sz): summarize([r for r in slip_rows if r["size"] == sz], "flat_pnl") for sz in (2, 3, 5)}
    by_week = {}
    for w in ("week1", "week2", "week3"):
        rr = [r for r in slip_rows if r["week"] == w]
        if rr:
            by_week[w] = {
                "scaled": summarize(rr, "pnl"),
                "flat": summarize(rr, "flat_pnl"),
                "legs": leg_sum([x for x in cand_rows if x["week"] == w]),
            }

    pass_days = []
    for run in runs.values():
        s = run.get("slips")
        if not s:
            continue
        if s.get("pass") or (s.get("slips") == [] and s.get("pass_reason")):
            pass_days.append({"run": run["id"], "reason": s.get("pass_reason") or s.get("notes")})

    return {
        "generated_at": now_et_iso(),
        "start_bankroll": START_BANKROLL,
        "scaled": summarize(slip_rows, "pnl", with_bankroll=True),
        "flat": summarize(slip_rows, "flat_pnl", with_bankroll=True),
        "current_bankroll": br,
        "candidate_legs": leg_sum(cand_rows),
        "slip_legs": leg_sum(slip_legs),
        "avg_clv_pp": round(sum(clv_vals) / len(clv_vals), 2) if clv_vals else None,
        "n_clv": len(clv_vals),
        "by_size_scaled": by_size,
        "by_size_flat": by_size_flat,
        "by_week": by_week,
        "by_snapshot": {
            "morning": summarize([r for r in slip_rows if r["snapshot"] == "morning"], "pnl"),
            "pregame": summarize([r for r in slip_rows if r["snapshot"] == "pregame"], "pnl"),
        },
        "pass_days": pass_days,
        "n_slips": len(slip_rows),
    }


# --------------- verify / override ---------------

def _resolve_slips_arg(path: str) -> tuple[dict, Path]:
    raw = path
    if re.match(r"^\d{4}-\d{2}-\d{2}$", path):
        # prefer morning, else pregame
        for snap in ("morning", "pregame"):
            p = repo_path(f"data/slips/{path}-{snap}.json")
            if p.exists():
                return load_json(str(p))
        raise SystemExit(f"no slips file for {path}")
    if re.match(r"^\d{4}-\d{2}-\d{2}-(morning|pregame)$", path):
        return load_json(f"data/slips/{path}.json")
    return load_json(path)


def _candidates_for(slips: dict, slips_path: Path) -> tuple[dict | None, Path | None]:
    run = slips.get("run")
    hinted = slips.get("lock_candidates")
    for cand in (hinted, f"data/candidates/{run}.json" if run else None):
        if not cand:
            continue
        p = repo_path(cand)
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8")), p
    return None, None


def unused_backups(slips: dict, cands: dict | None, limit: int = 2) -> list[dict]:
    if slips.get("backup_details"):
        return list(slips["backup_details"])[:limit]
    used = set()
    for s in slips.get("slips") or []:
        used.update(s.get("legs") or [])
    explicit = slips.get("backups") or []
    out = []
    by_id = {l.get("id"): l for l in ((cands or {}).get("legs") or [])}
    for lid in explicit:
        if lid in by_id:
            out.append(by_id[lid])
    if len(out) >= limit:
        return out[:limit]
    extras = [
        l for l in ((cands or {}).get("legs") or [])
        if l.get("id") not in used and l.get("id") not in {x.get("id") for x in out}
        and (_leg_prob(l) or 0) > SOLID_THRESH
    ]
    extras.sort(key=lambda l: (_leg_prob(l) or 0), reverse=True)
    out.extend(extras)
    return out[:limit]


def verify_slip(slips: dict, cands: dict | None = None) -> dict:
    by_id = {l.get("id"): l for l in ((cands or {}).get("legs") or [])}
    close = slips.get("close_prices") or {}
    lock = slips.get("lock_prices") or {}
    flags = {o.get("leg_id"): o for o in (slips.get("overrides") or [])}
    cards = []
    for s in slips.get("slips") or []:
        lines = []
        for i, lid in enumerate(s.get("legs") or [], 1):
            lg = by_id.get(lid) or {}
            lk = lock.get(lid) or {}
            player = lg.get("player") or lk.get("player") or lid
            market = lg.get("market") or lk.get("market") or "?"
            line = lg.get("line") if lg.get("line") is not None else lk.get("line")
            pick = (lg.get("pick") or lk.get("pick") or "?").upper()
            event = lg.get("event") or ""
            sport = lg.get("sport") or ""
            est = _leg_prob(lg) or lk.get("est_prob")
            flag = flags.get(lid)
            clv = (close.get(lid) or {}).get("clv_pp")
            lines.append({
                "n": i,
                "id": lid,
                "player": player,
                "market": market,
                "line": line,
                "pick": pick,
                "sport": sport,
                "event": event,
                "est_prob": est,
                "flag": (flag or {}).get("flag"),
                "clv_pp": clv,
                "text": f"{i}. [{lid}] {player}  {market}  {pick} {line}     ({sport} · {event})"
                + (f"   FLAG={flag['flag']}" if flag else ""),
            })
        cards.append({
            "id": s.get("id"),
            "size": s.get("size"),
            "platform": s.get("platform"),
            "play_type": s.get("play_type"),
            "stake": s.get("stake"),
            "flat_stake": s.get("flat_stake", FLAT_STAKE),
            "payout_multiplier": s.get("payout_multiplier"),
            "legs": lines,
            "pairs": correlated_pairs([by_id[l] for l in (s.get("legs") or []) if l in by_id]),
        })
    backups = unused_backups(slips, cands)
    backup_lines = [
        {
            "id": b.get("id"),
            "player": b.get("player"),
            "market": b.get("market"),
            "line": b.get("line"),
            "pick": (b.get("pick") or "").upper(),
            "est_prob": _leg_prob(b),
            "sport": b.get("sport"),
            "event": b.get("event"),
            "text": (
                f"B{i}. [{b.get('id')}] {b.get('player')}  {b.get('market')}  {(b.get('pick') or '').upper()} {b.get('line')}     "
                f"({b.get('sport')} · {b.get('event')})"
                + (f"   {(_leg_prob(b) or 0):.1%}" if _leg_prob(b) is not None else "")
            ),
        }
        for i, b in enumerate(backups, 1)
    ]
    return {
        "run": slips.get("run"),
        "pass": bool(slips.get("pass") or not (slips.get("slips") or [])),
        "pass_reason": slips.get("pass_reason") or (slips.get("notes") if not (slips.get("slips") or []) else None),
        "slips": cards,
        "backups": backup_lines,
        "overrides": slips.get("overrides") or [],
    }


def format_verify(doc: dict) -> str:
    lines = []
    run = doc.get("run") or ""
    if doc.get("pass") and not doc.get("slips"):
        lines.append(f"APP CHECK  {run}  PASS  $0 risked")
        if doc.get("pass_reason"):
            lines.append(f"  {doc['pass_reason']}")
    for s in doc.get("slips") or []:
        stake = s.get("stake")
        flat = s.get("flat_stake", 1)
        lines.append(
            f"APP CHECK  {s.get('id') or run}  {s.get('platform')} {s.get('size')}-{s.get('play_type')}  "
            f"${float(stake or 0):.2f} (flat ${float(flat or 1):.2f})  {s.get('payout_multiplier')}x"
        )
        for lg in s.get("legs") or []:
            lines.append("  " + lg["text"])
        for p in s.get("pairs") or []:
            lines.append(
                f"  CORR  {p['a']['player']} {p['a']['market']} + {p['b']['player']} {p['b']['market']} "
                f"({p['event']}) — check the in-app multiplier is not nerfed"
            )
    if doc.get("backups"):
        lines.append("BACKUPS (unused):")
        for b in doc["backups"]:
            lines.append("  " + b["text"])
    platform = ""
    if doc.get("slips"):
        platform = doc["slips"][0].get("platform") or "the app"
    lines.append(f"Confirm in the {platform} app: skip Goblin, Demon, or mismatched lines.")
    if run:
        swap = (doc.get("backups") or [{}])[0].get("id") or "L#"
        first = None
        if doc.get("slips") and doc["slips"][0].get("legs"):
            first = doc["slips"][0]["legs"][0]["id"]
        if first:
            lines.append(
                f"If a line moved:  pl override {run} {first} --flag line_moved --swap {swap}"
            )
    return "\n".join(lines)


def apply_override(
    slips: dict,
    cands: dict | None,
    *,
    leg_id: str,
    flag: str,
    swap: str | None = None,
    note: str | None = None,
    bankroll: float | None = None,
) -> dict:
    flag = (flag or "").strip().lower()
    if flag not in OVERRIDE_FLAGS:
        raise SystemExit(f"flag must be one of {OVERRIDE_FLAGS}")
    by_id = {l.get("id"): l for l in ((cands or {}).get("legs") or [])}
    found = False
    swapped = False
    target_slip = None
    already_used = set()
    for s in slips.get("slips") or []:
        already_used.update(s.get("legs") or [])
    for s in slips.get("slips") or []:
        legs = list(s.get("legs") or [])
        if leg_id not in legs:
            continue
        found = True
        target_slip = s
        if swap:
            if swap not in by_id and cands:
                raise SystemExit(f"swap target {swap} is not in the candidates file")
            if swap in already_used:
                raise SystemExit(f"{swap} is already on a slip in this file")
            legs = [swap if x == leg_id else x for x in legs]
            s["legs"] = legs
            swapped = True
            # drop the swapped-in id from backups; add the pulled leg as a backup
            backups = [b for b in (slips.get("backups") or []) if b != swap]
            if leg_id not in backups:
                backups.append(leg_id)
            slips["backups"] = backups
            # recompute stake from candidate probs when possible
            probs = [_leg_prob(by_id[i]) for i in legs if i in by_id]
            if probs and all(p is not None for p in probs) and len(probs) == len(legs):
                sizing = size_slip(
                    probs,
                    platform=s.get("platform") or "PrizePicks",
                    play_type=(s.get("play_type") or "flex"),
                    bankroll=bankroll,
                )
                s["stake"] = sizing["stake"]
                s["flat_stake"] = FLAT_STAKE
                s["size_tier"] = sizing["tier"]
                s["avg_leg_prob"] = sizing["avg_leg_prob"]
        break
    if not found:
        raise SystemExit(f"leg {leg_id} is not on any slip in this file")
    rec = {
        "ts": now_et_iso(),
        "leg_id": leg_id,
        "flag": flag,
        "swap_in": swap,
        "note": note,
    }
    slips.setdefault("overrides", []).append(rec)
    # refresh lock_prices for the new leg from candidates (no API)
    if swapped and cands and slips.get("lock_prices") is not None:
        lg = by_id.get(swap) or {}
        slips["lock_prices"][swap] = {
            "player": lg.get("player"),
            "market": lg.get("market"),
            "line": lg.get("line"),
            "pick": lg.get("pick"),
            "est_prob": lg.get("est_prob"),
            "est_prob_raw": lg.get("est_prob_raw"),
            "price_ts": lg.get("price_ts"),
            "n_books": lg.get("n_books"),
            "price_books": lg.get("price_books"),
            "price_method": lg.get("price_method"),
            "source": "override-candidates",
        }
        slips["lock_prices"].pop(leg_id, None)
    slip_summary = None
    if target_slip:
        slip_summary = {
            "id": target_slip.get("id"),
            "legs": target_slip.get("legs"),
            "stake": target_slip.get("stake"),
            "size_tier": target_slip.get("size_tier"),
            "avg_leg_prob": target_slip.get("avg_leg_prob"),
        }
    return {"override": rec, "swapped": swapped, "slips": slips, "slip": slip_summary}


# --------------- CLI ---------------

def _probs_from_args(a) -> tuple[list[float], str, str]:
    if getattr(a, "probs", None):
        probs = [float(x) for x in str(a.probs).split(",") if x.strip()]
        return probs, a.platform or "PrizePicks", a.play_type or "flex"
    if not a.path:
        raise SystemExit("pass --probs 0.58,0.57,... or a slips/candidates path")
    doc, _ = _resolve_slips_arg(a.path) if "slips" in a.path or re.search(r"\d{4}-\d{2}-\d{2}", a.path) else load_json(a.path)
    # If it's a slips file, size the first slip (or a named id)
    if doc.get("schema") == "slips/v1":
        cands, _ = _candidates_for(doc, repo_path("."))
        by_id = {l.get("id"): l for l in ((cands or {}).get("legs") or [])}
        slips = doc.get("slips") or []
        if a.slip_id:
            slips = [s for s in slips if s.get("id") == a.slip_id]
        if not slips:
            return [], "PrizePicks", "flex"
        s = slips[0]
        probs = []
        lock = doc.get("lock_prices") or {}
        for lid in s.get("legs") or []:
            p = _leg_prob(by_id.get(lid) or {})
            if p is None and lock.get(lid, {}).get("est_prob") is not None:
                p = float(lock[lid]["est_prob"])
            if p is not None:
                probs.append(p)
        return probs, s.get("platform") or "PrizePicks", s.get("play_type") or "flex"
    if doc.get("schema") == "candidates/v1":
        probs = [_leg_prob(l) for l in (doc.get("legs") or [])]
        probs = [p for p in probs if p is not None]
        return probs, a.platform or "PrizePicks", a.play_type or "flex"
    raise SystemExit("unrecognized file (need slips/v1, candidates/v1, or --probs)")


def cmd_size(a) -> int:
    bankroll = a.bankroll
    if getattr(a, "build", False):
        path = a.path
        if not path:
            raise SystemExit("pl size --build needs a candidates file (or run id)")
        if re.match(r"^\d{4}-\d{2}-\d{2}-(morning|pregame)$", path):
            path = f"data/candidates/{path}.json"
        elif re.match(r"^\d{4}-\d{2}-\d{2}$", path):
            path = f"data/candidates/{path}-morning.json"
        cands, _ = load_json(path)
        panel = None
        ppath = a.panel
        if not ppath:
            run = cands.get("run")
            guess = repo_path(f"data/votes/{run}/_panel.json")
            if guess.exists():
                ppath = str(guess)
        if ppath:
            panel, _ = load_json(ppath)
        rec = recommend_slip(cands, panel, bankroll=bankroll)
        dump(rec)
        return 0 if rec.get("action") in ("play", "pass", "skip") else 1
    probs, platform, play_type = _probs_from_args(a)
    if not probs:
        dump({"ok": False, "error": "no probabilities found (pass day or missing est_prob)", "stake": 0, "tier": "skip"})
        return 0
    out = size_slip(probs, platform=platform, play_type=play_type, bankroll=bankroll)
    dump(out)
    return 0


def cmd_stats(a) -> int:
    dump(stats_report())
    return 0


def cmd_markets(a) -> int:
    dump(market_report())
    return 0


def cmd_verify(a) -> int:
    slips, _ = _resolve_slips_arg(a.path)
    cands, _ = _candidates_for(slips, repo_path("."))
    doc = verify_slip(slips, cands)
    if a.json:
        dump(doc)
    else:
        print(format_verify(doc))
    return 0


def cmd_override(a) -> int:
    slips, sp = _resolve_slips_arg(a.path)
    cands, _ = _candidates_for(slips, sp)
    out = apply_override(
        slips, cands,
        leg_id=a.leg_id,
        flag=a.flag,
        swap=a.swap,
        note=a.note,
        bankroll=a.bankroll,
    )
    if not a.dry_run:
        write_json(sp, out["slips"])
        out["wrote"] = str(sp)
    else:
        out["wrote"] = None
    # don't dump the whole slips file in the summary
    summary = {"override": out["override"], "swapped": out["swapped"], "wrote": out.get("wrote"), "slip": out.get("slip")}
    dump(summary)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="analytics.py", description="Parlay Locks week-3 sizing, stats, verify (paper only)")
    sp = ap.add_subparsers(dest="cmd", required=True)

    s = sp.add_parser("size", help="fractional-Kelly / tiered stake, or --build a week-3 slip")
    s.add_argument("path", nargs="?", help="slips or candidates path, run id, or date")
    s.add_argument("--probs", help="comma-separated shaded probabilities")
    s.add_argument("--platform", default=None)
    s.add_argument("--play-type", dest="play_type", default=None)
    s.add_argument("--slip-id")
    s.add_argument("--bankroll", type=float)
    s.add_argument("--build", action="store_true", help="recommend 5-leg Flex, 3-leg Flex, or PASS from candidates")
    s.add_argument("--panel", help="optional _panel.json (vetoes)")
    s.set_defaults(fn=cmd_size)

    st = sp.add_parser("stats", help="scaled vs flat P/L, hit rate, average CLV")
    st.set_defaults(fn=cmd_stats)

    mk = sp.add_parser("markets", help="hit rate and calibration by sport / market / direction")
    mk.set_defaults(fn=cmd_markets)

    v = sp.add_parser("verify", help="printable app-line checklist plus backups")
    v.add_argument("path", help="slips path, run id, or date")
    v.add_argument("--json", action="store_true")
    v.set_defaults(fn=cmd_verify)

    o = sp.add_parser("override", help="flag a Goblin/Demon/moved line and optionally swap a backup")
    o.add_argument("path", help="slips path, run id, or date")
    o.add_argument("leg_id")
    o.add_argument("--flag", required=True, choices=list(OVERRIDE_FLAGS))
    o.add_argument("--swap", help="backup leg id to put in its place")
    o.add_argument("--note")
    o.add_argument("--bankroll", type=float)
    o.add_argument("--dry-run", action="store_true")
    o.set_defaults(fn=cmd_override)
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    a = ap.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
