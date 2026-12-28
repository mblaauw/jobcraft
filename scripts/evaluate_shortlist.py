"""One local, blinded shortlist session. See docs/shortlist-evaluation.md."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import sys
import time
from datetime import date
from pathlib import Path

ARMS = ("newest", "rules", "full")
SOURCES = ("daily", "unprompted", "unknown")
FIELDS = {"text", "excluded", "unknown", *ARMS}


def require(ok):
    if not ok:
        raise ValueError


def number(value):
    return type(value) in (float, int) and math.isfinite(value) and value >= 0


def example():
    jobs = (
        "Tuinman",
        "Docent",
        "Planner",
        "Bakker",
        "Beheerder",
        "Koerier",
        "Schilder",
        "Kok",
        "Gids",
        "Monteur",
        "Ontwerper",
        "Verkoper",
        "Redacteur",
        "Trainer",
        "Adviseur",
    )
    rows = []
    for i, job in enumerate(jobs):
        hours = (24, 28, 32, 40, None)[i % 5]
        hours_label = f"{hours} uur" if hours else "uren onbekend"
        rows.append(
            {
                "text": f"{job} · {hours_label}",
                "excluded": hours == 40,
                "unknown": hours is None,
                "newest": f"2026-01-{i + 1:02d}",
                "rules": i * 7 % 100,
                "full": (93 - i * 13) % 100,
            }
        )
    return rows


def freeze(rows, demo=False):
    """Shuffle before sorting so ties use one neutral order in all three rankings."""
    require(isinstance(rows, list) and rows)
    seen = set()
    for row in rows:
        require(isinstance(row, dict) and row.keys() == FIELDS)
        require(type(row["excluded"]) is bool and type(row["unknown"]) is bool)
        text = row["text"]
        require(isinstance(text, str) and text.isprintable() and text.strip())
        require(
            not re.search(
                r"@|://|\b(?:matchscore|score|ranking|rank|job_id|id)\s*[:=]?\s*\d", text, re.I
            )
        )
        key = " ".join(text.casefold().split())
        require(key not in seen)
        seen.add(key)
        if row["newest"] is not None:
            require(date.fromisoformat(row["newest"]).isoformat() == row["newest"])
        for field in ("rules", "full"):
            value = row[field]
            require(value is None or (number(value) and value <= 100))
    rng = random.SystemRandom()
    rows = rows.copy()
    rng.shuffle(rows)
    pool = [
        i
        for i, row in enumerate(rows)
        if not row["excluded"] and all(row[k] is not None for k in ARMS)
    ]
    top = {}
    for field in ARMS:
        top[field] = sorted(pool, key=lambda i: rows[i][field], reverse=True)[:10]
    arm = rng.choice(ARMS)
    # After the timed list, assess all remaining cards once, including exclusions.
    order = top[arm] + [i for i in range(len(rows)) if i not in top[arm]]
    return {
        "demo": demo,
        "cards": [{k: row[k] for k in ("text", "excluded", "unknown")} for row in rows],
        "pool": pool,
        "top": top,
        "arm": arm,
        "order": order,
    }


def review(study):
    """Only vetted card text is shown. No labels, scores, study arm or system IDs."""
    print("Zou je serieus overwegen om op deze vacature te reageren?")
    print("Kies j voor ja, n voor nee, ? bij twijfel of q om te stoppen.")
    print("We bewaren je antwoorden en de verstreken tijd alleen op deze computer.")
    if input("Ga je akkoord? Typ ja om te starten. ").strip().lower() != "ja":
        return None
    answers = []
    start = time.monotonic()
    for i in study["order"]:
        print("\n" + study["cards"][i]["text"])
        choice = ""
        while choice not in ("j", "n", "?", "q"):
            choice = input("j / n / ? / q   ").strip().lower()
        if choice == "q":
            break
        answers.append([choice, round(time.monotonic() - start, 3)])
    return answers


def ratio(n, total):
    return {"numerator": n, "denominator": total, "value": n / total if total else None}


def results(study, answers):
    order = study["order"]
    require(isinstance(answers, list) and len(answers) <= len(order))
    votes = {}
    last = 0
    for i, (choice, elapsed) in zip(order[: len(answers)], answers, strict=True):
        require(choice in ("j", "n", "?") and number(elapsed) and elapsed >= last)
        votes[i] = choice
        last = elapsed

    def tally(indices):
        yes = sum(votes.get(i) == "j" for i in indices)
        no = sum(votes.get(i) == "n" for i in indices)
        unsure = sum(votes.get(i) == "?" for i in indices)
        return {
            "size": len(indices),
            "useful": ratio(yes, yes + no),
            "unsure": unsure,
            "unanswered": len(indices) - yes - no - unsure,
        }

    cards = study["cards"]
    excluded = [i for i, card in enumerate(cards) if card["excluded"]]
    unknown = [i for i, card in enumerate(cards) if card["unknown"]]
    timed = answers[: len(study["top"][study["arm"]])]
    hits = [elapsed for choice, elapsed in timed if choice == "j"]
    reached = len(hits) >= 3
    return {
        "synthetic": study["demo"],
        "eligible": len(cards) - len(excluded),
        "eligible_missing_inputs": len(cards) - len(excluded) - len(study["pool"]),
        "common_pool": len(study["pool"]),
        "all_cards": tally(order),
        "first_ten": {k: tally(top) for k, top in study["top"].items()},
        "timed": {
            "arm": study["arm"],
            "reviewed": len(timed),
            "reached_three": reached,
            "minutes_to_three": hits[2] / 60 if reached else None,
            "observed_seconds": timed[-1][1] if timed else 0,
        },
        "excluded": tally(excluded),
        "unknown": tally(unknown),
        "excluded_unknown": tally([i for i in excluded if cards[i]["unknown"]]),
        "missed_share_of_useful": ratio(
            sum(votes.get(i) == "j" for i in excluded), sum(v == "j" for v in votes.values())
        ),
    }


def outcomes(data):
    """Draft reviews and application histories are separate observational cohorts."""
    require(isinstance(data, dict) and data.keys() == {"drafts", "histories"})
    drafts, histories = data["drafts"], data["histories"]
    require(isinstance(drafts, list) and isinstance(histories, list))
    reviewed = [draft for draft in drafts if draft is not None]
    for draft in reviewed:
        require(
            isinstance(draft, dict)
            and draft.keys() == {"supported", "unsupported", "unchecked", "seconds"}
        )
        require(
            all(
                type(draft[k]) is int and draft[k] >= 0
                for k in ("supported", "unsupported", "unchecked")
            )
        )
        require(draft["seconds"] is None or number(draft["seconds"]))
    times = [d["seconds"] for d in reviewed if d["seconds"] is not None]
    supported, unsupported, unchecked = (
        sum(d[k] for d in reviewed) for k in ("supported", "unsupported", "unchecked")
    )
    checked = [d for d in reviewed if not d["unchecked"]]
    documents = {
        "drafts": len(drafts),
        "unreviewed": len(drafts) - len(reviewed),
        "supported_of_checked": ratio(supported, supported + unsupported),
        "unchecked": unchecked,
        "unsupported_of_checked": unsupported,
        "unsupported_per_complete_draft": ratio(
            sum(d["unsupported"] for d in checked), len(checked)
        ),
        "correction_seconds_mean": ratio(sum(times), len(times)),
        "missing_times": len(drafts) - len(times),
    }
    by_source = {}
    for history in histories:
        require(isinstance(history, dict) and history.keys() == {"source", "stages", "complete"})
        require(history["source"] in SOURCES and type(history["complete"]) is bool)
        require(
            isinstance(history["stages"], list)
            and set(history["stages"])
            <= {
                "saved",
                "applied",
                "interview",
                "offer",
                "rejected",
                "accepted",
                "declined",
                "withdrawn",
            }
        )
    for source in SOURCES:
        records = [h for h in histories if h["source"] == source]
        submitted = [h for h in records if "applied" in h["stages"]]
        talks = sum("interview" in h["stages"] for h in submitted)
        missing = sum(not h["complete"] and "interview" not in h["stages"] for h in submitted)
        by_source[source] = {
            "records": len(records),
            "missing_outcomes": missing,
            "recorded_interviews_per_submission": ratio(talks, len(submitted)),
            "interviews_of_known_outcomes": ratio(talks, len(submitted) - missing),
        }
    return {"documents": documents, "history": by_source}


def write_new(path, data):
    with path.open("x", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, allow_nan=False)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid study arguments. See --help.\n")


def main(argv=None):
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("step", choices=("freeze", "review", "report"))
    parser.add_argument("directory", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--demo", action="store_true", help="Use invented cards only")
    mode.add_argument(
        "--consent", action="store_true", help="Confirm explicit informed opt-in for local use"
    )
    parser.add_argument("--pool", type=Path, help="Local JSON for freeze only")
    parser.add_argument("--outcomes", type=Path, help="Optional separate JSON for report only")
    args = parser.parse_args(argv)
    snapshot = args.directory / "snapshot.json"
    responses = args.directory / "answers.json"
    try:
        require(bool(args.pool) == (args.step == "freeze" and args.consent))
        require(not args.outcomes or (args.step == "report" and args.consent))
        if args.step == "freeze":
            study = freeze(
                example() if args.demo else json.loads(args.pool.read_bytes()), args.demo
            )
            args.directory.mkdir(mode=0o700)
            write_new(snapshot, study)
            return 0
        raw = snapshot.read_bytes()
        study = json.loads(raw)
        require(study["demo"] is args.demo)
        require(study["arm"] in ARMS and set(study["top"]) == set(ARMS))
        fingerprint = hashlib.sha256(raw).hexdigest()
        if args.step == "review":
            require(not responses.exists())
            answers = review(study)
            if answers is not None:
                write_new(responses, {"snapshot": fingerprint, "answers": answers})
            return 0
        saved = json.loads(responses.read_bytes())
        require(saved["snapshot"] == fingerprint)
        report = results(study, saved["answers"])
        report["outcomes"] = (
            outcomes(json.loads(args.outcomes.read_bytes())) if args.outcomes else None
        )
        print(json.dumps(report, indent=2, allow_nan=False))
        return 0
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        OverflowError,
        EOFError,
        KeyboardInterrupt,
    ):
        print("Study stopped. Check consent, input format and session files.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
