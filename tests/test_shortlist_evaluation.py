"""Only fictional vacancies and outcomes. No account or provider is involved."""

import json
import stat

import pytest

from scripts import evaluate_shortlist as study


def card(n, **overrides):
    return {
        "text": f"Fictieve functie {n}",
        "newest": f"2026-03-{n:02}",
        "rules": 100 - n,
        "full": (n * 7) % 100,
        "excluded": False,
        "unknown": False,
        **overrides,
    }


def save(path, data):
    path.write_text(json.dumps(data))
    return str(path)


def test_one_frozen_common_pool_with_blind_review_of_unknowns_and_missing_rows():
    rows = [card(i, unknown=i == 1) for i in range(1, 13)]
    snapshot = study.freeze([*rows, card(13, full=None), card(14, excluded=True)])
    assert len(snapshot["pool"]) == 12
    assert sorted(snapshot["order"]) == list(range(14))
    for arm in study.ARMS:
        observed = [snapshot["cards"][i]["text"] for i in snapshot["top"][arm]]
        expected = sorted(rows, key=lambda row: row[arm], reverse=True)
        assert observed == [r["text"] for r in expected[:10]]
    assert snapshot["order"][:10] == snapshot["top"][snapshot["arm"]]
    assert all(set(c) == {"text", "excluded", "unknown"} for c in snapshot["cards"])


def test_ties_share_one_order_across_all_rankers():
    snapshot = study.freeze([card(i, newest="2026-02-01", rules=42, full=42) for i in range(1, 14)])
    assert snapshot["top"]["newest"] == snapshot["top"]["rules"] == snapshot["top"]["full"]


@pytest.mark.parametrize(
    "row",
    [
        card(1, text="   "),
        card(1, text="A\x1b[34m"),
        card(1, text="user@example.invalid"),
        card(1, text="Matchscore 93"),
        card(1, vote=-1),
        card(1, name="PRIVATE"),
        card(1, full=float("nan")),
        card(1, newest="invalid"),
        card(1, rules=101),
        card(1, rules=True),
        card(1, excluded="no"),
        card(1, text=" fictieve  functie 2 "),
    ],
)
def test_bad_input_rejected_before_freezing(row):
    with pytest.raises(ValueError):
        study.freeze([row, card(2)])


def test_insufficient_consent_never_reads_or_creates_files(tmp_path, capsys, monkeypatch):
    folder = str(tmp_path / "session")
    monkeypatch.setattr(study.Path, "read_bytes", lambda *_: pytest.fail("read without consent"))
    with pytest.raises(SystemExit):
        study.main(["freeze", folder, "--pool", "PRIVATE"])
    assert study.main(["freeze", folder, "--demo", "--pool", "PRIVATE"]) == 1
    assert not (tmp_path / "session").exists()
    assert "PRIVATE" not in capsys.readouterr().err


def test_a_participant_can_decline_without_seeing_cards_or_saving_answers(
    tmp_path, monkeypatch, capsys
):
    folder = tmp_path / "session"
    path = save(tmp_path / "pool", [card(1)])
    assert study.main(["freeze", str(folder), "--consent", "--pool", path]) == 0
    monkeypatch.setattr("builtins.input", lambda _: "nee")
    assert study.main(["review", str(folder), "--consent"]) == 0
    assert not (folder / "answers.json").exists()
    assert "Fictieve" not in capsys.readouterr().out


def test_end_to_end_blind_session_and_aggregate_export(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "session"
    raw = tmp_path / "private"
    path = save(raw, [card(i, rules=98.37) for i in range(1, 6)])
    args = [str(folder), "--consent"]
    assert study.main(["freeze", *args, "--pool", path]) == 0
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    raw.unlink()
    assert study.main(["review", str(folder), "--demo"]) == 1
    choices = iter(["ja", "j", "ongeldig", "?", "j", "j", "q"])
    clock = iter([100, 120, 150, 190, 220])
    monkeypatch.setattr("builtins.input", lambda _: next(choices))
    monkeypatch.setattr(study, "time", type("Clock", (), {"monotonic": lambda: next(clock)}))
    assert study.main(["review", *args]) == 0
    showing = capsys.readouterr().out
    assert showing.count("Fictieve") == 5
    assert not any(token in showing for token in ("98.37", "2026", "private", *study.ARMS))
    assert study.main(["report", *args]) == 0
    output = capsys.readouterr().out
    assert "Fictieve" not in output and "98.37" not in output
    report = json.loads(output)
    assert report["timed"]["minutes_to_three"] == 2
    assert report["outcomes"] is None
    for top in report["first_ten"].values():
        assert top == {"size": 5, "useful": study.ratio(3, 3), "unsure": 1, "unanswered": 1}
    before = (folder / "answers.json").read_bytes()
    assert study.main(["review", *args]) == 1
    assert study.main(["freeze", *args, "--pool", save(raw, [card(2)])]) == 1
    assert (folder / "answers.json").read_bytes() == before


def test_demo_is_labelled_and_mismatched_response_sheet_is_rejected(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "demo"
    args = [str(folder), "--demo"]
    assert study.main(["freeze", *args]) == 0
    monkeypatch.setattr("builtins.input", lambda prompt: "ja" if "akkoord" in prompt else "n")
    assert study.main(["review", *args]) == 0
    capsys.readouterr()
    assert study.main(["report", *args]) == 0
    assert json.loads(capsys.readouterr().out)["synthetic"] is True
    with (folder / "snapshot.json").open("a") as f:
        f.write(" ")
    assert study.main(["report", *args]) == 1
    assert not capsys.readouterr().out


def test_false_exclusions_unknown_terms_and_actual_observation_window():
    snapshot = study.freeze(
        [card(i) for i in range(1, 11)]
        + [
            card(11, full=None, unknown=True),
            card(12, excluded=True, unknown=True),
            card(13, excluded=True),
        ]
    )
    answers = [["j" if i < 2 else "n", i] for i in range(10)]
    for index in snapshot["order"][10:]:
        answers.append(["j" if snapshot["cards"][index]["unknown"] else "?", 50])
    report = study.results(snapshot, answers)
    assert report["eligible_missing_inputs"] == 1 and report["common_pool"] == 10
    assert report["excluded"]["useful"] == study.ratio(1, 1)
    assert report["excluded"]["unsure"] == 1
    assert report["unknown"]["size"] == 2 and report["excluded_unknown"]["size"] == 1
    assert report["missed_share_of_useful"] == study.ratio(1, 4)
    assert not report["timed"]["reached_three"] and report["timed"]["minutes_to_three"] is None
    assert report["timed"]["observed_seconds"] == 9


def test_empty_denominators_are_undefined_and_invalid_timings_rejected():
    snapshot = study.freeze([card(1, excluded=True), card(2, newest=None)])
    report = study.results(snapshot, [])
    assert report["first_ten"]["newest"]["useful"] == study.ratio(0, 0)
    assert report["missed_share_of_useful"]["value"] is None
    for bad in ([["j", 3], ["n", 2]], [["j", -1]], [["j", 0]] * 3, [["wrong", 1]]):
        with pytest.raises(ValueError):
            study.results(snapshot, bad)


def test_documents_and_historical_interviews_have_distinct_denominators(
    tmp_path, monkeypatch, capsys
):
    data = {
        "drafts": [
            None,
            {"supported": 2, "unsupported": 1, "unchecked": 0, "seconds": 0},
            {"supported": 3, "unsupported": 2, "unchecked": 4, "seconds": None},
        ],
        "histories": [
            {
                "source": "daily",
                "stages": ["applied", "applied", "interview", "interview", "rejected"],
                "complete": True,
            },
            {"source": "daily", "stages": ["applied"], "complete": False},
            {"source": "daily", "stages": ["saved"], "complete": True},
            {"source": "unprompted", "stages": ["applied", "offer"], "complete": True},
        ],
    }
    args = [str(tmp_path / "session"), "--consent"]
    assert study.main(["freeze", *args, "--pool", save(tmp_path / "pool", [card(1)])]) == 0
    monkeypatch.setattr("builtins.input", lambda prompt: "ja" if "akkoord" in prompt else "j")
    assert study.main(["review", *args]) == 0
    capsys.readouterr()
    assert study.main(["report", *args, "--outcomes", save(tmp_path / "outcomes", data)]) == 0
    outcomes = json.loads(capsys.readouterr().out)["outcomes"]
    docs, history = outcomes["documents"], outcomes["history"]
    assert docs["supported_of_checked"] == study.ratio(5, 8)
    assert docs["unsupported_per_complete_draft"] == study.ratio(1, 1)
    assert docs["unreviewed"] == 1 and docs["unchecked"] == 4
    assert docs["correction_seconds_mean"] == study.ratio(0, 1) and docs["missing_times"] == 2
    assert history["daily"]["recorded_interviews_per_submission"] == study.ratio(1, 2)
    assert history["daily"]["interviews_of_known_outcomes"] == study.ratio(1, 1)
    assert history["unprompted"]["recorded_interviews_per_submission"] == study.ratio(0, 1)
    assert history["unknown"]["interviews_of_known_outcomes"]["value"] is None


@pytest.mark.parametrize(
    "draft",
    [
        {"supported": -1, "unsupported": 1, "unchecked": 0, "seconds": 1},
        {"supported": True, "unsupported": 0, "unchecked": 0, "seconds": 0},
        {"supported": 1, "unsupported": 0, "unchecked": 2, "seconds": -1},
    ],
)
def test_malformed_claim_counts_or_times_are_rejected(draft):
    with pytest.raises(ValueError):
        study.outcomes({"drafts": [draft], "histories": []})
