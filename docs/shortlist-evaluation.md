# Evaluate the first ten vacancies

Use `scripts/evaluate_shortlist.py` for one participant and one frozen pool per session.
It runs offline with Python 3.12 or later. It reads only the files supplied to it,
makes no provider calls and never updates Jobcraft. No participant results are included.

## Rehearse on invented cards

Run from the repository root in a private terminal. Each freeze needs a new directory.

```sh
umask 077
study_root=$(mktemp -d)
python3 scripts/evaluate_shortlist.py freeze "$study_root/demo" --demo
python3 scripts/evaluate_shortlist.py review "$study_root/demo" --demo
python3 scripts/evaluate_shortlist.py report "$study_root/demo" --demo
```

The Dutch prompt asks whether the reader would seriously consider applying. Type
`ja` to begin, then `j` for yes, `n` for no or `?` for unsure. Use `q` to finish early
and save prior responses. Declining at the start or interrupting the interview
with Ctrl+C saves no answers. Demo reports carry `synthetic: true`.

## Prepare an opted-in study

Before collecting anything, agree on the purpose, time window, who can see the
results, retention period and withdrawal procedure. Include document review and
application follow-up only with permission for those activities. Keep consent
records separately. The operator's `--consent` flag confirms permission for each
step. The participant also agrees at the terminal before seeing a card.

Use a private working directory **outside the repository**, with no cloud sync or
terminal recording. Show only the review step to the participant. Keep the input,
snapshot, responses and report away from the participant until review ends.
Remove the session, source copies and reports at the agreed deadline or on
withdrawal. Treat small aggregate reports as sensitive.

Prepare a UTF-8 JSON array in `pool.json`. These invented rows show all fields.

```json
[
  {"text":"Planner · 28 uur · dagdienst","excluded":false,"unknown":false,"newest":"2026-03-05","rules":72,"full":65},
  {"text":"Tuinwerk · uren onbekend","excluded":false,"unknown":true,"newest":"2026-03-04","rules":54,"full":78},
  {"text":"Kok · 40 uur · loon onbekend","excluded":true,"unknown":true,"newest":"2026-03-06","rules":null,"full":null}
]
```

- Preselect one account, cutoff and held-out set before any study answers. Use
  one row per distinct vacancy. Include filtered-out jobs from the same sampling
  frame. Prefer a complete small frame. If sampling exclusions separately,
  report the sampling fractions and avoid population estimates from these counts.
- Write equivalent, neutral card summaries. Include relevant duties and terms.
  Remove names, IDs, contacts, URLs, scores, dates and ranking explanations.
  The script rejects duplicate text, extra fields and some obvious leaks.
  A human must still check every summary.
- Set `excluded` from the actual search decision. Set `unknown` independently
  for missing relevant terms. Missing hours alone should stay eligible. A vacancy
  can have missing pay and a known hours conflict at the same time.
- Supply the posting date in `newest` and two contemporaneous scores from 0 to
  100. Use the deterministic rule score and the full rank frozen before feedback
  on the held-out jobs. Use JSON `null` for unavailable inputs. Never fill gaps
  with zeros or buy new assessments for this study.

Set `study_root` to the private directory containing the input. Run the first
command once and the second in a clean terminal, with the participant present.

```sh
umask 077
python3 scripts/evaluate_shortlist.py freeze "$study_root/session" --consent --pool "$study_root/pool.json"
python3 scripts/evaluate_shortlist.py review "$study_root/session" --consent
python3 scripts/evaluate_shortlist.py report "$study_root/session" --consent > "$study_root/report.json"
```

Freeze uses the same eligible rows with all three inputs for each ordering.
It shuffles once to break ties, saves all three top tens and randomly chooses
one to show first. The remaining cards, including excluded and incomplete rows,
follow in shuffled order. Each card appears once. The snapshot omits scores
and dates. Answers bind to the exact snapshot. Existing sessions and answer
files cannot be overwritten by a rerun.

## Optional follow-up

Create `outcomes.json` in the same private directory. Use one entry per draft
and one history per distinct application, with no free text or identifiers.

```json
{
  "drafts": [null, {"supported":4,"unsupported":1,"unchecked":0,"seconds":95}],
  "histories": [
    {"source":"daily","stages":["applied","interview","rejected"],"complete":true},
    {"source":"unprompted","stages":["applied"],"complete":false}
  ]
}
```

Count factual claims against applicant evidence, never against job requirements.
Use `unchecked` for claims awaiting verification and a null row for a wholly
unreviewed draft. Measure active correction seconds through approval. A measured
zero differs from `null` for missing time. Classify histories by initial contact
through a solicited daily judgement, an unprompted action or `unknown`. Preserve
all recorded stages. Mark `complete` only when follow-up through the agreed
window is verified. Record each person’s history once across study sessions.

```sh
python3 scripts/evaluate_shortlist.py report "$study_root/session" --consent --outcomes "$study_root/outcomes.json" > "$study_root/follow-up.json"
```

## Read the denominators

Every ratio exports numerator, denominator and value. Zero denominators give
`null`. Keep incomplete sessions visible.

| Output | Interpretation |
| --- | --- |
| `first_ten` | Each list has at most ten picks. Useful is yes divided by yes plus no. Report list size, unsure and unanswered alongside it. The comparison shares labels across lists and may reflect presentation order. |
| `timed` | Minutes from consent to the third yes within the assigned first list only. A null time means the target was not observed. Report successes over attempts and time through the last response. Compare timing across randomized sessions only. |
| `excluded`, `unknown`, `excluded_unknown` | Inspect useful roles among resolved exclusions and among missing-term cases. `missed_share_of_useful` counts excluded yes answers over all yes answers. Missing ranking inputs are counted separately from exclusions. |
| `documents` | Supported claims over checked claims, unsupported claims per fully checked draft and mean correction seconds over measured drafts. Report unchecked claims, unreviewed drafts and missing times. |
| `history` | Count each recorded submission once and retain an interview even after rejection. Offers alone imply no recorded interview. Compare recorded interviews over all submissions with the rate among known outcomes. Report missing follow-up by source. |

Use the same frozen files for repeat analysis. Keep the number of participants,
sample selection, missing data and follow-up window alongside any summary.
Historical outcomes are observational. This workflow alone cannot establish
that ranking or generated documents improve hiring outcomes.
