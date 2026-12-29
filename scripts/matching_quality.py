#!/usr/bin/env python
"""Measure how well the cheap rankers agree with the LLM verdicts.

Usage:
    uv run python scripts/matching_quality.py                 # the legacy account
    uv run python scripts/matching_quality.py --user test-user

Compare stored rule scores and raw Jev fit separately with paired LLM
verdicts. The blended rank contains the verdict itself, so evaluate it only
against later human answers using the recorded pre-vote rank.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from statistics import StatisticsError, correlation

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import ranking, store, systemone, tenancy
from app.scoring import freshness
from app.scoring.digests import current_digest
from app.taste import POSITIVE_STATUSES


def spearman(rows, left: str, right: str) -> float | None:
    """Pearson correlation of average ranks, giving ties the same position."""
    try:
        return correlation([row[left] for row in rows], [row[right] for row in rows], method="ranked")
    except StatisticsError:
        return None


def paired_report(rows, name: str) -> None:
    print(f"\njobs with both {name} and LLM verdict: {len(rows)}")
    if not rows:
        return
    by_score = sorted(rows, key=lambda row: (-row["score"], row["id"]))
    by_llm = sorted(rows, key=lambda row: (-row["llm"], row["id"]))
    for top_n in (20, 50, 100):
        size = min(top_n, len(rows))
        overlap = len({r["id"] for r in by_score[:size]} & {r["id"] for r in by_llm[:size]})
        note = " (entire sample)" if size == len(rows) else ""
        print(f"  top-{size:<3} overlap: {overlap:3d}/{size} ({overlap / size * 100:.0f}%){note}")
        if size == len(rows):
            break
    rho = spearman(rows, "score", "llm")
    print(f"  rank correlation ({name} vs LLM): " + (f"{rho:.3f}" if rho is not None else "undefined"))


def _object(raw: str | None) -> dict:
    try:
        data = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def resolve_owner(username: str | None) -> tuple[str, str]:
    """Map a username to its opaque owner id; no username means the legacy account."""
    if not username:
        return tenancy.LEGACY_ID, "Legacy account"
    try:
        with store.connect() as con:
            row = con.execute(
                "SELECT id, username, display_name FROM users WHERE username=? COLLATE NOCASE",
                (username,),
            ).fetchone()
    except sqlite3.OperationalError:
        row = None
    if row is None:
        raise SystemExit(f"Onbekende gebruiker: {username}")
    return row["id"], row["display_name"] or row["username"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--user",
        help="gebruikersnaam van het account (standaard: bestaande legacy-werkruimte)",
    )
    args = parser.parse_args(argv)
    owner, label = resolve_owner(args.user)
    print(f"account: {label}")
    with tenancy.scope({"id": owner}):
        digest, signal_digest = current_digest(), systemone.signals_digest()
        parts = _object(store.meta_get(ranking.PARTS_KEY))
    rows = store.list_scored_jobs(owner)
    rules, fits = [], []
    stale_verdicts = stale_signals = stale_rules = 0
    for row in rows:
        if not freshness.verdict_is_fresh(row, digest):
            stale_verdicts += 1
            continue
        if row["typed_signals"] and not freshness.signals_current(row, signal_digest):
            # A stale signal can also have contributed to the hard-filter portion of the rule.
            stale_signals += 1
            continue
        base = {"id": row["id"], "llm": row["match_score"]}
        # The cached parts are [rule, calibrated_fit, verdict]. Calibration
        # itself uses LLM verdicts, so compare raw Jev fit instead.
        cached = parts.get(str(row["id"]))
        if isinstance(cached, list) and len(cached) == 3 and isinstance(cached[0], (int, float)):
            if cached[2] == row["match_score"] and (cached[1] is None or row["typed_signals"]):
                rules.append({**base, "score": cached[0]})
            else:
                stale_rules += 1
        fit = _object(row["typed_signals"]).get("fit")
        if isinstance(fit, (int, float)):
            fits.append({**base, "score": fit})
    print(f"jobs with an LLM verdict: {len(rows) - stale_verdicts} current of {len(rows)} stored")
    print(f"  excluded stale verdicts: {stale_verdicts}, stale Jev signals: {stale_signals}, stale rule parts: {stale_rules}")
    judged_report(owner, digest, signal_digest)
    if not rows:
        return 0
    paired_report(rules, "rules")
    paired_report(fits, "raw Jev fit")
    route_report(owner)
    return 0


def route_report(owner: str) -> None:
    """What the route decides for every vacancy now, and how often a sure Jev spares the LLM."""
    from app.scoring import route as routing

    with tenancy.scope({"id": owner}):
        decisions = ranking.routes(current_digest())
    outcomes: dict[str, int] = {}
    codes: dict[str, int] = {}
    for decision in decisions:
        outcomes[decision.outcome] = outcomes.get(decision.outcome, 0) + 1
        codes[decision.code] = codes.get(decision.code, 0) + 1
    print(f"\nroutes now over {len(decisions)} vacancies:")
    for key in routing.OUTCOMES:
        if outcomes.get(key):
            print(f"  {outcomes[key]:4d} {key:<9} {routing.LABELS[key]}")
    sure, unsure = codes.get("sure", 0), codes.get("unsure", 0)
    if sure + unsure:
        print(
            f"  above the rank floor with a quick assessment: {sure} sure, {unsure} unsure; "
            f"{sure / (sure + unsure) * 100:.0f}% skip the LLM"
        )
    else:
        print("  no vacancy above the rank floor has a quick assessment yet")
    if codes.get("low_rank"):
        print(f"  {codes['low_rank']} below the rank floor, never worth a verdict")


ENOUGH, ENOUGH_GOOD = 40, 10


def auc(rows, key: str) -> float | None:
    """The chance a vacancy the person wanted scores above one they turned down."""
    good = [row[key] for row in rows if row[key] is not None and row["good"]]
    bad = [row[key] for row in rows if row[key] is not None and not row["good"]]
    if not good or not bad:
        return None
    wins = sum((g > b) + 0.5 * (g == b) for g in good for b in bad)
    return wins / (len(good) * len(bad))


def judged_report(owner: str, digest: str | None = None, signal_digest: str | None = None) -> None:
    """The person's own judgements as the yardstick: votes, saved/applied and ignored."""
    with tenancy.scope({"id": owner}):
        digest = digest or current_digest()
        signal_digest = signal_digest or systemone.signals_digest()
        statuses = (*POSITIVE_STATUSES, "ignored")
        with store.connect() as con:
            rows = con.execute(
                f"SELECT vote, status, {store.jobs.ASSESSMENT_COLUMNS} FROM ("
                + store.jobs._job_select(owner)
                + ") WHERE vote != 0 OR status IN (" + ",".join("?" for _ in statuses) + ")",
                (owner, *statuses),
            ).fetchall()
            ranked = con.execute(
                "SELECT id FROM (" + store.jobs._job_select(owner) + ") WHERE rank_score IS NOT NULL "
                "ORDER BY rank_score DESC LIMIT 10",
                (owner,),
            ).fetchall()
            reasons = con.execute(
                "SELECT value FROM user_meta WHERE owner=? AND key LIKE 'judgement:%'", (owner,)
            ).fetchall()
        judged = []
        for stored in rows:
            row = freshness.for_display(stored, digest, signal_digest)
            signals = _object(row["typed_signals"])
            judged.append({
                "id": row["id"],
                "good": row["vote"] > 0 or row["status"] in POSITIVE_STATUSES,
                "matcher": row["match_score"],
                "jev": signals.get("fit"),
                "sure": signals.get("fit") is not None and not signals.get("escalate", True),
            })
    good = sum(row["good"] for row in judged)
    print(f"\njudged by the person: {len(judged)} ({good} good, {len(judged) - good} not)")
    if len(judged) < ENOUGH or good < ENOUGH_GOOD:
        print(f"  too few to tune on: wait for {ENOUGH} judgements with at least {ENOUGH_GOOD} good")
    records = [_object(value) for (value,) in reasons]
    # The stored rank already holds the vote, so measure the rank from before the answer.
    before = [
        {"rank_before": item["rank_before"], "good": item.get("answer") == "ja"}
        for item in records
        if item.get("answer") in ("ja", "nee") and item.get("rank_before") is not None
    ]
    value = auc(before, "rank_before")
    print(f"  rank when asked AUC {value:.2f} over {len(before)}" if value is not None else "  rank when asked AUC -")
    matched = [
        {**r, "good": r.get("answer") == "ja"}
        for r in records if r.get("asked") and r.get("answer") in ("ja", "nee")
        and all(r.get(key) is not None for key in ("date_before", "rule_before", "rank_before"))
    ]
    if matched:
        print(f"  same daily sample ({len(matched)}, selected for learning):")
        for key, label in (("date_before", "newest"), ("rule_before", "rules only"), ("rank_before", "full rank")):
            value = auc(matched, key)
            print(f"    {label} AUC {value:.2f}" if value is not None else f"    {label} AUC -")
    for key, name in (("jev", "Jev fit"), ("matcher", "matcher")):
        value = auc(judged, key)
        scored = sum(row[key] is not None for row in judged)
        print(f"  {name:<10} AUC {value:.2f} over {scored}" if value is not None else f"  {name:<10} AUC -")
    by_id = {row["id"]: row for row in judged}
    top = [by_id[row["id"]] for row in ranked if row["id"] in by_id]
    print(f"  top 10 now: {len(top)} judged, {sum(row['good'] for row in top)} of those good (votes move the rank)")
    hidden = sum(row["good"] and row["sure"] and row["jev"] <= 50 for row in judged)
    print(f"  wanted, but Jev was sure it did not fit: {hidden}")
    counts: dict[str, int] = {}
    for item in records:
        if item.get("reason"):
            counts[item["reason"]] = counts.get(item["reason"], 0) + 1
    if counts:
        print("  reasons for a no: " + ", ".join(f"{key} {n}" for key, n in sorted(counts.items(), key=lambda item: -item[1])))


if __name__ == "__main__":
    raise SystemExit(main())
