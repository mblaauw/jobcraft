# Jobcraft implementation plan

**Delivery history.** Everything below is finished work, kept for its measurements and decisions. Notes such as "resume" or "continue" describe the state at that time; open work is tracked in the GitHub issues.

## December 28 follow-up · #167

Starting at `6ea3325` on `fix/december-28-followup`. #162 remains deferred.
Work in priority order, checking #181 for prior fixes.

1. Account isolation and deployment (#168–169), document privacy and grounding (#170–171), reservation and worker behavior (#172).
2. Matching and source reliability (#173–174), data integrity and retention (#176).
3. First use and accessibility (#175, #179), maintenance and operator guidance (#177–178).

Use synthetic fixtures and mocked providers. No live cleanup, paid comparisons or deployment.
Acceptance includes regression tests, frozen diff review, full checks, browser and container smoke tests.

### Implementation and verification checkpoint

The #167 inventory overlaps earlier items that landed in #181. This follow-up
keeps the existing self-delete, contact confirmation, back-off and task recovery.
#162 remains an owner decision. No live data or service configuration changes.

| Issues | Implementation and decisions |
| --- | --- |
| #168–169 | Pin proxy trust, isolate conversion, protect sign-in logs, add reset links, invitation withdrawal, contact editing and expiry warnings. Profile-owning admins land on Today. |
| #170–171 | Check applicant claims against public evidence. Keep additional doubts as local warnings to avoid further paid retries. Mark external data in prompts and keep private sections, notes, plan answers and stories local. No paid comparison. |
| #172 | Worker queue for questions and legacy rewrites, prompt margin, local size refusal retry and round accounting. Retain unverified charges and require both words when employer identity is uncertain. |
| #173 | Owner chose new vacancies only for each of D18, D19, D38, D40, D14 and F20. No backfill. Each change updates 0 stored vacancies and adds $0 of reassessment at rollout. Future source edits still follow normal matching. |
| #174 | Bound fetches, preserve partial scans, repair local imports and wait for scheduled collection. Keep Meesterbaan, EURES, Omring and Radboudumc configured as before with review flags. No private DNS exception. |
| #175 | All travel times until chosen. Voting stays free. Explain which jobs receive AI explanations and when email is available. |
| #176 | Database-authoritative profiles, atomic counters, shared visibility, secure deletion and off-loop endpoints. All SQLite connections now open inside the store, including worker, account and learning transactions. Editable profile roles keep provenance, generated CV roles retain the immutable version format. Preview retention by default. Explicit offline opt-in covers expired unreferenced public jobs after 180 days and settled usage after 365 days. |
| #177–178 | Update operator guidance and archive past proposals. Pin Python image and uv, declare embedding dependencies, retire unused task endpoints and rename regression suites. |
| #179 | Preserve active forms during polling, guard changed controls, add back links and single-swipe undo, clarify terms and test narrow and intermediate Studio layouts. |

Verification uses the frozen tree, independent review, Ruff, JavaScript syntax,
pytest, browser regression, disposable container smoke and a synthetic matching check.

## December 5 issue backlog

Baseline `d2db719`. The current delivery covers #139–143, #145–161 and #163–164.
The existing import fix closed #144. The owner deferred #162. The later
[December 28 tracker](https://github.com/mblaauw/jobcraft/issues/167) is separate.

1. Protect edits and data. Bound provider retries, preserve draft text, validate
   form input, keep delivery retryable and report actual worker outcomes.
2. Bound catalogue work. Reuse one duplicate selection, cache public facts,
   scope database connections per request and limit concurrent decisions.
   The owner approved creating the two missing SQLite indexes at startup.
3. Finish the application flow. Keep edits in the studio, show progress and
   failures in context, support keyboard and phone use and split admin controls.
4. Remove obsolete chat paths, consolidate settings and fixtures, refresh the
   local demo and run the container check on runtime changes.

Acceptance uses `scripts/check.sh`, the browser regression script, a clean
container smoke run, and the offline catalogue and vote benchmarks. Use
synthetic accounts and stub responses. No live cleanup or paid checks.

Earlier phase statuses below describe their original review dates.

## Previous delivery · full rerank and follow-up audit (PR #166)

### Priority and acceptance

- **P0.** Preserve account isolation, voting authority and paid work. A late Jev
  answer keeps the current vote's rank. The studio binds retries to the failed
  attempt and submits only the missing document. Backups filter member folders
  against the copied user registry, including inactive accounts and excluding
  deleted accounts. No live cleanup or database migration is needed.
- **P1.** Rank and record routes from one snapshot. Reuse eligibility and
  commute inputs, bound the top 200 queue calculation, stream labels and skip
  unchanged score writes. Normalize index batches before half-precision
  transfer and keep reading existing Unicode-key caches.
- **P1.** Publish CV, insight and career tasks with their initial state.
  Preserve edits through slow imports, recheck changed CVs before provider
  use and before saving, and keep queued work visible. Clear stranded match
  and consolidation flags on terminal failure or cancellation. A missing fit
  can be retried on a later match run without buying the shared facts again.
- **P1.** Clear removed roles from public profile input. Reject stale commute
  forms and drop old coordinates after a move to an unknown location.
- **P2.** Rotate capped sitemap reads so an unusable first page cannot
  monopolize the source's detail allowance.

### Offline comparison against effbaa4

Run the current `scripts/bench_vote.py` on both trees in separate processes.
Use `--route --repeat 4 --labels 1500 --model /path/to/potion-multilingual-128M`
with `--jobs 25000` and `--jobs 60000`. The 256-dimensional model runs locally
on synthetic vacancies. The POST column is a median of four votes. Each worker
time is one coalesced queued task after those votes, excluding queue delay.

| Jobs | Version | Vote POST | Full rank and route | Vote worker | Index peak | Parent peak | Model child peak |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 25,000 | effbaa4 | 8.0 ms | 3.02 s | 3.12 s | 189 MiB | 228 MiB | 828 MiB |
| 25,000 | Updated | 6.6 ms | 1.36 s | 1.40 s | 154 MiB | 180 MiB | 828 MiB |
| 60,000 | effbaa4 | 6.9 ms | 7.89 s | 7.53 s | 262 MiB | 266 MiB | 835 MiB |
| 60,000 | Updated | 6.5 ms | 3.65 s | 3.10 s | 198 MiB | 216 MiB | 833 MiB |

Final rank and ordered route history checksums, match counts, coverage and
top-of-list wait counts matched at each size. Index peak measures parent RSS
through the first reuse check. Parent and child peaks occur at different
times. Tokenizer loading still dominates the disposable model process.
A second run alongside the test suite also matched both baseline checksums.
With that concurrent load, the 60,000-job task took 3.86 s at 235 MiB parent
peak and the 25,000-job task took 1.75 s at 188 MiB.
Regression tests enforce work bounds and output equivalence independently
of timings. Local gates use fake providers and isolated application data.

### Review corrections

- Preserve the original personal question snapshot for partial answers.
  Retry eligibility depends on the presence of a usable score. A new quick
  answer refreshes hard-filter penalties before checking the paid threshold.
- Count every provider attempt against its batch before sending it. A timeout
  or invalid response cannot reopen that slot. Ignore unrequested fields,
  reject boolean scores and preserve a legitimate zero.
- Keep slow work visible, release cancelled document attempts immediately
  and distinguish repeated budget failures. A retry sent through CV preview
  still belongs to the same failed import.
- Consolidate duplicate role sections without dropping nested private text.
  Detect changes to every saved commute setting. Rebuild invalid cached
  travel objects on demand.

## Previous delivery · vote latency, model memory and queue recovery

- Large catalogues now persist a provisional score, the vote and one owner-scoped
  rerank together. The existing web walk limit is 400 vacancies. Small selections
  still reblend immediately. A click never needs to generate a wish vector.
- The worker compares all neighbours, recalculates feedback and routes the full
  selection. Each vote or rejection reason advances an account revision. A
  stale pass cannot overwrite a newer score. Overlapping votes request one
  follow-up and an interrupted rerank can resume once after restart.
- The embedding child maps dense tables read-only, keeps one tokenizer and
  streams batches of at most 256 vectors. The index stays in float16 between
  comparisons. The ranker still uses float32 for the actual matrix products.
  The original library loader handles weighted and alternate model formats.
- The [offline guide](docs/privacy-migration.md) covers an abandoned retry of
  a shared scan. Reporting stays read-only. The optional cancellation command
  rechecks eligibility under both locks and preserves queue history.

### Paired synthetic benchmark

Use the updated `scripts/bench_vote.py` on both revisions. Alternate baseline
and updated runs at each size in fresh processes. Use `--route --repeat 4
--labels 1500 --model /path/to/potion-multilingual-128M` with `--jobs 25000`
and `--jobs 60000`. The real offline model has 256 dimensions. POST times
include persistence and queueing. The worker column times the coalesced pass
after the four votes, excluding any wait for a busy worker.

| Jobs | Revision | Median POST | Slowest POST | Cold index | Full rank and route | Vote worker | Parent peak | Model child peak |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 25,000 | 8acaff6 | 399.4 ms | 411.8 ms | 4.46 s | 3.26 s | 2.95 s | 268 MiB | 1795 MiB |
| 25,000 | Updated | 7.1 ms | 7.2 ms | 2.76 s | 3.03 s | 3.07 s | 225 MiB | 828 MiB |
| 60,000 | 8acaff6 | 918.8 ms | 1093.8 ms | 5.79 s | 7.65 s | 7.25 s | 408 MiB | 1815 MiB |
| 60,000 | Updated | 7.1 ms | 7.6 ms | 4.94 s | 7.39 s | 7.18 s | 265 MiB | 833 MiB |
| 25,000 | After review | 10.0 ms | 10.8 ms | 3.79 s | 3.55 s | 3.72 s | 216 MiB | 829 MiB |
| 60,000 | After review | 7.2 ms | 10.5 ms | 5.35 s | 7.93 s | 8.66 s | 269 MiB | 834 MiB |

After the review corrections both sizes ran again. All final score digests matched within each size, as did the preview counts
and both full route totals. The original model and the mapped encoder also
agreed exactly on 320 inputs including multilingual, empty and truncated text.
These timings vary with host load. Single-pass measurements describe this run.
The two RSS peaks are measured separately. The parent includes setup, the
index build, test client and worker. Production runs web and worker separately.

`test_vote_latency.py` checks the HTTP and daily flows, queue failure rollback,
late votes, reason changes, account isolation, restart and eventual scores.
`test_embedding_privacy.py` checks encoder parity, model layouts, bounded
writes and benchmark completion. `test_privacy_migration.py` exercises both
successful recovery and refusal cases on synthetic workspaces.

### Review corrections

- Commit daily answers, reasons, history, round state and their required queue
  work atomically. Inject queue failures on both sides of the web walk limit.
- A refresh during a pending worker pass must avoid rebuilding stale feedback.
  Show the update in progress. Exercise this with a paused worker in both
  request and Chromium tests.

## Previous delivery · historical privacy and indexed ranking

This pass follows `ea14f40`. See [the offline migration guide](docs/privacy-migration.md)
for inventory, rehearsal, cutover and rollback. The audit never needs real
provider requests. Keep private inventory results out of source control.

| Priority | Finding and change | Regression coverage |
| --- | --- | --- |
| P0 | A shared fact lookup could read a private import, and historical foreign overlays contributed to derived scores. Match by exact job and owner and filter exports. | `test_store_privacy.py` |
| P0 | Restored pointers depended on the old directory. PDF previews trusted arbitrary data-root files and reused stale PNGs. Bind history, downloads and previews to owner-relative, unlinked files. Render previews in memory. | `test_history_privacy.py` |
| P0 | Unverified shared readings, diagnostics and session records survived in backups. Build a verified, compacted copy under both process locks. Migrate legacy fields and facts transactionally, invalidate derived artifacts and reject ambiguous or busy inputs. | `test_privacy_migration.py`, restore and repeat at schema 8 and 9 |
| P0 | Recursive deployment could upload an old restore alongside code. Use a committed source archive and require a new destination for first-install data. | `test_historical_caches.py`, isolated Git repository and inert transports |
| P1 | Failed proposals left raw replies on disk. Historical log links and old diagnostic text remained readable. Restrict reads, stop saving failed replies and default new runtime files to owner-only. | `test_history_privacy.py`, `test_historical_caches.py`, `test_privacy_migration.py` |
| P1 | Mixed models, changes in word frequency, corrupt vectors and stale wishes could break ranking or reuse unrelated inputs. Validate the index, recheck content and publish atomically. | `test_embedding_privacy.py`, including a tiny offline model2vec end-to-end run |
| P2 | Vector normalization duplicated a full matrix. Normalize in chunks of at most 2,048 rows. | Bounded allocation and score tests in `test_embedding_privacy.py` |

### Review corrections

- Verify original and member accounts before migrating. Refuse foreign plans
  and linked profile inputs. Keep archived databases, credentials and nested
  archives out of individual exports and recovery copies.
- Interrupt active tasks only in regular backup copies. Clean migrations
  still require an idle queue. Run first-install cleanup from the same
  committed source as the deployment and check host file ownership.
- Restrict exported job files to registered versions. Reject unassigned
  profile rows and linked seed CVs before importing or replacing a template.
- Reject mixed-case private source changes and incompatible vector widths.
  Tests exercise these cases alongside the privacy and restore checks above.

### Offline benchmark with a local model

Use a fresh process for each row. Run `uv run python scripts/bench_vote.py --jobs
25000 --labels 1500 --repeat 4 --route` with and without `--model` pointing to
the pinned 256-dimensional multilingual model from the image. Repeat at 60,000.
Both sizes use ten synthetic job families, one wish and 1,500 historical votes.
The preview counts were 7,050 and 17,550 respectively with either setting.
All jobs were ranked and routed. Cold and full passes are single observations.
Votes are medians of four alternating HTTP submissions including persistence,
feedback, reblending and queueing. The queued work does not run inside the request.

| Jobs | Embeddings | Cold index | Unchanged refresh | Full rank and route | HTTP vote | Parent peak RSS | Model child peak RSS |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 25,000 | Off | — | — | 2.76 s | 89 ms | 149 MiB | — |
| 25,000 | On | 3.93 s | 60 ms | 3.06 s | 380 ms | 280 MiB | 1,795 MiB |
| 60,000 | Off | — | — | 7.10 s | 132 ms | 148 MiB | — |
| 60,000 | On | 6.15 s | 177 ms | 7.98 s | 788 ms | 408 MiB | 1,805 MiB |

A cold wish took another 2.07 s and 2.15 s respectively. Parent peak RSS
includes setup, indexing and earlier operations in the same process. Child
peaks are measured separately. Neither gives simultaneous container usage.
Before bounded normalization the equivalent 60,000-job run peaked at 467 MiB
in the parent. Warm vote latency still rises with the number of labelled rows.
Timing varies with host load. These measurements do not measure ranking quality.

## Previous delivery · performance and re-audit

The follow-up to `9adc918` addresses the full-ranking memory regression first.
Keep the same local feature branch and synthetic-only acceptance process. The
audit covers the web and worker entry points, SQLite, catalogue and ranking,
account boundaries, imported data, documents, profile editing, application
states, interface and operational scripts. Live sources, real provider billing,
production restore and applicant outcomes require separate verification.

### Measurements on 25,000 vacancies

Run `uv run python scripts/bench_vote.py --jobs 25000 --repeat 4` in a fresh
process per revision. Repeat with `--route` to include worker routing and writing
route history. Use the same updated harness on both revisions. Each preview returned
7,500 matches and both routed passes recorded 25,000 decisions. The list, preview
and local vote measurements are medians. Travel and ranking are single passes.

| Operation | 9adc918 | Re-audit |
| --- | ---: | ---: |
| Peak RSS through the web pass | 256 MiB | 137 MiB |
| Peak RSS including full rank | 405 MiB | 146 MiB |
| Full rank, all 25,000 | 1,183 ms | 899 ms |
| Separate run with routing, peak RSS | 414 MiB | 145 MiB |
| Full rank with routing | 2,482 ms | 1,639 ms |
| Interactive rank, same 400 jobs | 132 ms | 53 ms |
| List | 601 ms | 503 ms |
| Proposed preferences | 792 ms | 762 ms |
| Local vote reblend | 87 ms | 23 ms |
| Travel refresh | 584 ms | 579 ms |

The earlier pre-regression comparison measured 386 MiB through full rank.
RSS includes setup, synthetic text, SQLite, the test client and all preceding
operations. Results vary between runs. The benchmark disables embeddings,
network access and paid AI. The indexed path has separate numerical and batch
size tests. A vote here measures reblending after persistence, excluding HTTP,
feedback rebuild and the queued full pass. Do not extrapolate to production.

### Findings and regression coverage

| Priority and location | Observed failure | Implemented correction and check |
| --- | --- | --- |
| P0 · `app/ranking.py:175`, `app/store/job_walk.py:81` | Full copies of all vacancy texts, then another copy for routing | Sort IDs, stream score inputs from a consistent snapshot, batch route bodies and shared facts, keep only the best paid candidates. `test_ranking_consistency.py` checks traced allocations, snapshot, calibration, order and limits. |
| P0 · `app/profile_sections.py:37`, `app/application_plan.py:211` | Pasted headings escaped private sections. Generated questions established experience never claimed. | Keep headings nested in section edits and use answer text alone as evidence. Test private POSTs, outbound inputs, current and remembered answers for letters and CVs. |
| P0 · `app/feedback.py:226`, `app/job_index.py:151`, `app/vacancy_reader.py:66` | Private text influenced public statistics or another account's cached reading. | Stream public-only statistics and index inputs, retire earlier cache keys, isolate private readings by workspace and employer. Verify deletion and counts across accounts. |
| P0 · `app/account_data.py:95`, `app/auth/security.py:213` | Live requests or workers could recreate an erased workspace. | Coordinate deletion across processes, recheck sessions and active task owners, and return 409 while busy. Exercise paused workers, stale sessions and late scan dispatch. |
| P1 · `app/store/recovery.py:9` | Restart incorrectly marked queued work interrupted, permitting duplicate generation. | Keep pending work by owner, job and task kind. Repair abandoned status separately. See `test_account_and_worker_races.py` and `test_scan_tasks.py`. |
| P1 · `app/profile_drafts.py:16` | A stale tab could accept an unseen proposal, overwrite preferences or consume newer answers. | Check proposal and source revisions under the edit lock, capture the answer boundary, retain invalid editor input. See `test_profile_revision_safety.py`. |
| P1 · `app/job_import.py:142` | Fragment links and boilerplate could merge distinct applications. Reimport could reset progress. | Preserve source links and original stages, disambiguate pasted jobs and refuse cross-owner updates. See `test_import_and_evidence.py`. |
| P1 · `app/static/ui.js:135`, `app/templates/_studio_document.html:91` | A delayed assessment could replace another job's score. Applying a style could discard edits. | Verify attached job identity and require explicit confirmation before dropping unsaved edits. Chromium exercises cancellation and successful updates. |
| P1 · `app/insights.py:98`, `app/static/job-drawer.js:149` | Comparisons remained current after profile edits. Drawer progress could stall. | Fingerprint the actual public prompt, offer an explicit refresh and monitor the active drawer. See `test_form_navigation.py` and the browser suite. |
| P2 · `app/taste.py`, `app/matching.py:114` | Tied vectors received different scores. Stale wishes affected ranking and memory rose with labels. Offline matching ranked twice. | Average ties, skip stale wish vectors, bound vector batches and skip redundant work. Test score parity, vote changes and offline route publication. |
| P2 · `app/digest.py:26` | Older listings could crowd all new arrivals out of the email. | Filter before the result limit and test fifty higher-ranked older jobs. |

### Review corrections and additional regression gates

- `app/store/task_submission.py` publishes initial status and queued work atomically.
  `test_account_and_worker_races.py` restarts recovery at the enqueue boundary and forces
  a status failure to verify rollback. It also deletes an account during password
  verification and checks that login creates neither a session nor activity.
- `app/vacancy_reader.py` deduplicates syndicated copies by owner, cache location
  and employer-specific content. Private sources and their local link identifiers
  stay out of `app/matching.py` prompts. See `test_import_and_evidence.py`.
- `app/profile_sections.py` uses the same visibility rules for public output
  and local preservation. `test_profile_revision_safety.py` covers nested and flattened
  notes through proposal creation and acceptance.

### Upgrade considerations

- Review existing profiles for unintended headings. Old documents and historical
  inputs are unchanged. Earlier proposals lacking source snapshots are viewable
  and discardable. Generate a new proposal before accepting changes.
- Old insight comparisons lack verifiable inputs. Request fresh results only
  when needed. The public embedding index rebuilds locally. Legacy derived files
  are ignored in place. Check them and historical backups separately.
- Local acceptance uses the same gates below. No release, live data cleanup,
  schema change, external write or new provider spend is included.

## Previous delivery · audit remediation

The original audit covered `cb036fd`. The first remediation pass landed locally at
`5364216` with 1,139 tests. The follow-up on `fix/audit-trust-and-usability` starts
with strict spending controls and catalogue performance, then closes the engineering
items below. Synthetic data only. No paid calls, migration, deployment or release.

### Execution order and acceptance

1. **P0.1 · Protect private inputs.** Trace upload → review → public projection → provider →
   logs and separately contact suggestions → rendered header. Remove raw-note and digest fallbacks,
   redact uploaded names even with an alias, defer suggestions until confirmation and surface
   the AI boundary. Verify private-only markers absent from actual DOCX and outbound inputs.
2. **P0.2 · Immutable publication.** Coordinate both document writers across web and worker.
   Reserve versions by owner, job and kind before writing, stage output and publish without
   replacement. Test simultaneous processes, abandoned files, failed rendering and metadata parity.
3. **P0.3 · Recovery.** Include original-account outputs in backups and exports without exposing
   member files. Validate archive entries against database paths and a content manifest. Test
   both layouts, a missing or corrupted file and an actual restore into an empty directory.
4. **P0.4 · CV state.** Make the profile authoritative on upload, restore and manual edit.
   Prevent a stale structured CV, coach or draft overwriting newer sections. Test language-only
   edits after replacement and preserve history. Keep direct edits usable without AI.
5. **P0.5 · Evidence.** Separate applicant claims from vacancy facts across draft, rewrite and
   tone. Remove deleted stories from future briefs, invalidate derived strategies, keep old
   documents. Never attach a previous draft's review to a rewrite or predict an invitation.
   Exercise invented experience, removed evidence and exhausted budget.
6. **P1.1 · Search.** Share parsed intervals, pay and eligibility across count, swipe, list
   and recommendations. Keep unknowns, support onsite, preview travel without writes. Test
   salary vs reimbursement, response time vs hours, odd hours and conflicting requirements.
7. **P1.2 · Ranking.** Share freshness across stamp, reason, task and rank. Fingerprint actual
   job inputs without votes. Correct grade confidence and distinguish user votes from independent
   fit. Limit learning from reason-specific rejection. Compare before-vote human outcomes,
   avoid circular agreement and fix tiny or empty quality samples.
8. **P1.3 · Applications.** Preserve historical interview milestones after rejection and
   distinguish active offers. Put same-day deadlines ahead of optional training. Separate
   bookmarks from commitments, allow finishing and deferring tasks, and handle terminal outcomes.
   Test five undated interviews vs a deadline and post-interview rejection.
9. **P1.4 · Interface.** F1 focused shortcuts, F2 consistent vote/hide language, F3 active tabs,
   F4 sticky feedback, F5 honest AI availability and no failed-plan side effects, F11 urgency.
   Use actual browser interaction and regression assertions, including no-provider and empty states.
10. **P1.5 · Operations.** Task failures must agree across queue and UI. Require worker readiness
    at deployment, check budgets per call, expire inactive logs and prevent deletion logging
    from recreating workspaces. Exercise errors and retention offline with fixture clocks.
11. **P2 · Interaction and access.** F6–10 counts, return paths, board targets and privacy copy.
    F12–20 score explanation, multiple choice indicators, document readiness, duplicate focus
    stops, mobile reading order, weekly spacing, stale counters, format disclosure and visible
    accessible names. Cover 375/1024/1440, light/dark and narrow keyboard paths.
12. **P2 · Product and maintenance.** Clarify local setup, capabilities, real resource limits,
    source quality and duplicate detection. Reduce onboarding work. Improve ownership and typed
    boundaries without replacing the stack. Compare chronological, rules-only and full rankings
    on the same eligible sample. Measure time to shortlist, false exclusions, supported claims,
    correction time and historical interviews per submission with consent before claiming benefit.

### Acceptance and handoff

Run focused tests per change, then freeze the diff, run `scripts/check.sh`, synthetic
`scripts/matching_quality.py`, UI checks and independent review. Repeat on changed bytes.
Use container smoke for image/startup changes. Archive verification must precede rollout.
Roll back code via the local feature branch, retaining immutable files and data. Never roll
back a database or regenerate old documents implicitly.

### Regression map and remaining decisions

| Priority | Coverage | Failure that blocks acceptance |
| --- | --- | --- |
| P0.1–2, P0.4–5 | `tests/test_document_privacy.py`, `tests/test_studio_privacy.py`, `test_cv.py`, `test_studio.py` | Private marker in DOCX or provider request, stale edit overwrites, collision, unsupported evidence reused |
| P0.3 | `tests/test_backup_integrity.py`, `test_backup.py` | Missing, changed or misowned output verifies, or either restored layout cannot open |
| P1.1 | `tests/test_matching_eligibility.py` | Count writes preferences, known conflicts leak into pools, unknown data or distinct postings disappear |
| P1.2 | `tests/test_assessment_freshness.py`, `test_vote_learning.py` | Stale score shown as current, extra calls from votes, unrelated negative training or invalid denominator |
| P1.3 | `tests/test_application_deadlines.py`, `test_today.py` | Missing interview, wrong urgency, dead target or task cannot be completed |
| P1.4 and P2 | `tests/test_seeker_guidance.py`, `scripts/browser_regression.cjs` | Wrong focused job, dead return link, hidden controls or false claim of AI availability |
| P1.5 | `tests/test_worker_failures.py`, `test_auth_events.py` | False success, unbound owner, dormant log retention, deletion residue or web-only readiness |

### Follow-up implementation and regression gates

1. **Spending · release gate.** Reserve maximum dollars and LLM tokens or one
   System One attempt in a SQLite write transaction before every HTTP attempt.
   Release the lock before network I/O. Use independent settlement for known fields,
   retain uncertain charges and stop on provider overruns. Show pending holds in
   admin and disable unbounded providers. See [settings and rollout](README.md#spending-limits).
   `tests/test_strict_spend.py` covers process races, abandonment, owner and UTC
   boundaries, precise totals, retries, fallbacks, interrupted streams, independent
   allowances and admin probes. Provider mocks exercise the actual HTTP adapters.
2. **Catalogue performance · interactive paths.** Share one filtered selection
   across list controls. Fetch bodies only as needed. Keep the pre-save count
   read-only and coalesce overlapping requests. Bound interactive ranking to 400
   jobs and defer full ranking to the owner’s worker. Compute travel in resumable
   batches and reuse equivalent routes. Protect selection, eligibility, missing
   estimates, preview, foreign rows and worker completion with
   `tests/test_catalogue_performance.py`, `tests/test_catalogue_limits.py`,
   `tests/test_geo.py` and the browser suite. No persistent cache migration.
3. **Source clarity.** Show safe alternate posting links within visible duplicate
   groups. Distinguish extraction gaps such as missing text or hours from known
   facts. Exercise absent links, conflicting evidence and visibility in
   `tests/test_catalogue_performance.py`.
4. **Account ownership and maintenance.** Require explicit scope for personal
   operations. Bind startup, worker jobs and maintenance scripts to an account.
   Check absent contexts, cross-owner access, public routes and the original
   account in `tests/test_explicit_ownership.py`. Use typed CV, task and ranking
   contracts at their producers and check returned fields in `tests/test_catalogue_limits.py`.
5. **Product evidence.** The [offline study](docs/shortlist-evaluation.md)
   freezes a single eligible pool, hides scores during review and compares first-ten
   usefulness, exclusions, unknowns, time to three roles, claim support, correction
   time and interview outcomes. Test consent, frozen inputs, missing observations
   and denominators in `tests/test_shortlist_evaluation.py`. Keep weights unchanged
   pending held-out results. Solicited votes alone cannot establish user benefit.

### Reproducible performance comparison

Run the current `scripts/bench_vote.py` against each revision in a fresh process
with `--jobs 10000 --repeat 4`. Jobs have about 2,200 characters each. List, preview
and vote are warm medians. Travel and ranking are single passes. These are local
synthetic observations, unsuitable as production guarantees or CI time thresholds.

| Operation | Baseline 5364216 | Follow-up |
| --- | ---: | ---: |
| Vacancy list | 1,362 ms | 251 ms |
| Proposed preferences, 3,000 matches on both | 1,175 ms | 364 ms |
| Refresh travel, all jobs | 1,089 ms | 227 ms |
| Interactive rank, 10,000 then 400 jobs | 684 ms | 86 ms |
| Full rank, all 10,000 jobs, routing off | 685 ms | 489 ms |
| Apply a vote | 41 ms | 38 ms |
| Peak RSS through interactive rank | 252 MiB | 182 MiB |
| Peak RSS including full rank | 252 MiB | 245 MiB |

At 1,000 jobs, list time fell from 172 to 51 ms and preview from 120 to 35 ms
with 300 matches each. Peak memory including full rank stayed near 138 MiB.
Full ranking still scales with catalogue size. Recheck with representative workload
and concurrent accounts before sizing a deployment.

### Operational and research work outside local acceptance

- Before rollout, verify a fresh backup and isolated restore on the target filesystem,
  including hard links. Check worker readiness. Inspect historical documents for
  unintended contacts separately. Never silently replace immutable outputs.
- Verify provider-enforced ceilings across every enabled route and drain old workers
  at a UTC boundary. Upgrading cannot recover unreported prior charges. Cache changes
  can cause assessments to refresh when normal paid work resumes.
- With consent, measure unaided task completion and run the shortlist study on a
  held-out sample. Inspect names and unsupported claims manually. Synthetic tests
  establish calculation and isolation only.

### Review corrections

The first full run passed 1,234 tests. Independent review identified missing
provider readiness checks, partial reports hiding overruns, unchecked commutes
in swipe queues and an unbound stale-score projection. The next run passed 1,243
tests. The final regression cases cover a usage report arriving just before a
stream disconnect, a second report contradicting the first and a stalled count
followed by an edit. The browser check allows time for the request to expire.

---

The sections below preserve earlier project history. Their dates, open items and
authorizations apply to those past milestones only.

## Historical checkpoint · P6

- **Current milestone: whole P6**, authorized 2026-10-24. Start 09:51 UTC;
  delivery window through 11:21 UTC (90 minutes). Branch `phase-6-web-structure`
  from `6f61220`. Fresh baseline: 305 tests passed and Ruff passed.
- Execute P6.1 web/runtime/routers, P6.2 authorization dependencies/inventory,
  P6.3 scoring package/cycle removal/configurable weights, P6.4 store connections,
  grouping/allowlists/FK preflight, P6.5 adapter registry then separately reviewed
  HTTP/ingestion improvements, P6.6 lint/type hints and size/import acceptance.
- Publication authorized: feature branches, independent frozen review/verifier,
  required current green quality CI and protected PR merges; never bypass rules.
  Spend cap $0; no private directories/environment files, paid providers, production
  migration/deployment or remote environment changes. Synthetic SQLite only.
- Preserve route and document contracts, account isolation, public prompt projection,
  usage accounting, immutable documents and feedback-free paid caches. P7 and
  earlier-phase behavior gaps remain excluded. No additional type checker (D8).
- Done: P6.1 merged #31 (`a771929`), 307 tests + three independent AST probes;
  P6.2 merged #32 (`6dcfa90`), 308 tests, full 43-endpoint dependency inventory,
  auth modules <=305 lines. Both independently reviewed, Docker/Ruff and required
  current quality CI passed; no publication bypass.
- P6.3 merged #33 (`88e583c`): 317 tests, independent scoring parity probes;
  missing compatibility export and large-finite-weight overflow findings resolved.
- P6.4a merged #34 (`22deb27`): 74 function/module-assignment AST parity checks,
  317 tests; table-group extraction separate from integrity behavior.
- P6.4b merged #35 (`8c5ff5f`): 323 tests and 14 independent integrity probes;
  connection closure (including commit failure), busy timeout, allowlists and
  orphan-checked transactional foreign keys, sequence/index/ID preservation.
- P6.5a merged #36 (`bdcff10`): 327 tests, 27 helper ASTs plus inline WP parity;
  registry, job/adapter interfaces and one-file adapter discovery.
- P6.5b merged #37 (`7c1e7f7`): 341 tests plus 107 adversarial HTTP/recency probes.
  All confirmed findings resolved: Rijk detail timestamps, gzip 304 metadata and
  malformed cache mappings. Public cookie-free HTTP, robots checks, bounded
  retries/pacing/conditional cache, nonempty merge and nonrolling detail recency.
- P6.6 final source frozen at tree `bfd94216e47f5a79c0b302f22f07e12609753081`:
  public interface annotations; shared prompt-version authority; B/SIM/RUF lint;
  pure CV-template/conversion and preference-model extraction. All application
  Python files <=400 lines (largest 393), main <100; fresh-process imports and
  public annotation guards added. Primary full suite: 344 passed; strict Ruff,
  all three JavaScript syntax checks and Docker image `a2019b69` passed.
- Matching quality command exercised with 100 synthetic scored vacancies: all
  top-N overlaps 100%, rank/fit correlations 1.000. This is command/fixture
  correctness, **not** evidence of real-world matching quality; no private data
  or provider calls were used. Final independent verification completed: **344
  tests**, **72 focused acceptance tests**, strict Ruff passed on the exact frozen
  source. No unresolved findings. Container smoke check also passed with networking
  disabled: imports, renderer singleton, all ten adapter kinds and synthetic schema
  version 6/FK enforcement. P6.1–P6.6 accepted; final publication remains gated on
  current quality CI and protected merge (recorded in the final PR receipt).
- Final static review `ses_e926211b9ffeAGbc3bcAIB6xoq`: complete, all 37 changed
  files inspected, no material findings. Final verifier
  `ses_e9261e3ddffeVgB49OCRVVz0M1` completed on the same frozen source tree.
- All earlier P6 PRs passed independent review/verifier, Docker and required
  quality checks before merge. No production migration/deployment or new spend.
- Read-only architecture advice `ses_e92a7849fffefBfUy5eqSOxT31` and adapter
  discovery `ses_e92a71d1cffeanQP2vtCC2t35P` inspected. Implementation stays primary.

### Completed P5 checkpoint

- **Current approved milestone (08:12 UTC, 2026-10-24):** commit, push and merge
  the prepared stack, then complete all P5.1–P5.5. Deadline 09:42 UTC (90 minutes).
- Publication completed: #26 `3c210ef`, #27 `add36e1`, #28 `fc7dfac`, #29
  `95054f0`; required quality green for each current merge head. Each snapshot
  Docker build passed. Latest independent verification: 233 tests, Ruff and real
  blocked-tick/flock probe passed; primary checked all three JavaScript files.
- Current branch: `phase-5-per-user-domain`, based on `origin/main` / `95054f0`.
- User authorized GPT-6.1 Sol read-only subagents after Go quota failure. OrbStack
  was started successfully. Prior provider/Docker/publication blockers below are
  historical, not current authority or blockers.
- Authorized: source/config changes and synthetic checks for all Phase 5, commit,
  push, PR and protected merge. No paid app-provider calls, production deployment,
  real-data migration, personal-directory/environment-file access or new packages.
- D6 default: ship the existing 68 places as authoritative CSV plus manual
  coordinates; no national dataset acquisition required. D7: propose a neutral
  roughly ten-category YAML catalogue. Existing scoring weights remain unchanged.
- Implementation order: P5.1 neutral travel/cache correctness; P5.2 shared regional
  metadata and coherent per-owner defaults; P5.3/P5.4 effective question snapshots,
  public-preference projection and neutral text; P5.5 exact-count CV contracts and
  owner/session-bound inspect-confirm upload. One work item per commit, one P5 PR.
- Acceptance: all requested regressions, full isolated pytest, Ruff, all changed
  JS syntax, Docker build, independent frozen-revision review and verification,
  synthetic rendered DOCX/PDF and upload/source UI evidence, required green CI.
- **P5.1–P5.5 implemented and accepted under the brief's defaults:** authoritative 68-place
  catalogue plus district data; neutral defaults and correct home-snapshot cache;
  coherent regional/owner source policy; per-account category snapshots and
  private-preference projection; common neutral standards; exact 3–8 CV contracts,
  owner/session-bound inspect-confirm flow and conservative DOCX-resource policy.
- Final source commit: `0f122623b50e9c25ecff23750c326e1e011216f6`; tracked tree
  `18579e38e3cfc6fd8a83ead0cdb9260b64a3246b`, identical to independently reviewed
  and verified source. Five work-item commits plus one confirmed-review-fix commit.
- Final checks: **305 tests passed**, Ruff clean, all three JS syntax checks
  passed, Docker image `b6258d64` built successfully. No dependencies or schema
  migrations added. Publication: **PR #30**, protected merge requires green quality
  on the final documentation-inclusive head; no bypass or direct push to main.
- Independent review: domain `ses_e92d23268ffezxfQGYTA1pqZxy`, CV/upload
  `ses_e92d23259ffe4Xk06l3zJddsUc`; independent verifier
  `ses_e92d23257ffekwv9w7bowUMmgl` repeated full305, Ruff and 18 adversarial probes.
  All confirmed findings resolved: consolidation privacy/local preservation,
  matcher cache version, interview boundaries, original JSON array validation,
  encoding-independent DTD rejection, template snapshot regression and scoped
  employer-transport negation (advisor `ses_e92bbada8ffe9CrLPosggmXXVQ`).
- Synthetic PDF evidence: numbered 3/5/8-point CVs each rendered as **one A4 page**
  inside Docker. Browser: eight-point preview preceded canonical save; confirmation
  succeeded and removed the upload input; Eindhoven regional-source defaults off.
  Narrow rendered frame (~375 px) had no horizontal overflow, focusable 44 px-high
  confirmation button. Screenshot/contrast inspection was unavailable (tab not
  visible to screenshot tool); no pixel-perfect claim. Owned UI server stopped.
- Remaining after P5: full P2 structured-client contract, P3 settings/workspace and
  legacy migration, P4 residual UI/results/budget/coalescing work, then P6/P7 as
  listed in the historical audit. D6 national expansion, legacy CV replacement,
  general Dutch NLP and LibreOffice sandboxing are not part of this P5 default.
- Architecture advice `ses_e92fe5c3bffen1L83taQNLZnf9`
  and upload UX specification `ses_e92fe5c35ffeNqBYj0dnEvFAPj` inspected; no source
  work delegated. Car ownership is kept distinct from employer-provided transport;
  no invented driving budget or automatic travel veto bypass.
- Upload security advice `ses_e92de52a6ffewxf0TMtpSBmrPe`: DOCX policy rejects
  external loaded resources, active objects/fields and ambiguous packages while
  allowing ordinary web/mail hyperlinks. This is **not** a LibreOffice sandbox;
  general converter confinement remains P7. Existing unsafe templates fail closed.
- Domain-code grep has no region/category/taste literals left; remaining
  `Europe/Amsterdam` references are scheduler/display timezones required by P4,
  not home-region defaults. The brief's literal grep must account for this conflict.

### Historical delivery checkpoint (through 08:03 UTC)

- Objective: audit the October 19 brief against code, then finish successive ready
  items in phase order without mixing refactors and behavior changes.
- Session: 2026-10-24, started 07:21 UTC; deadline 08:36 UTC (75 minutes).
- Baseline: `main` / `origin/main` at `1ee1dd3`; clean worktree baseline:
  **195 tests passed**, Ruff passed. Docker daemon is unavailable locally.
- Active branch: `phase-4-scheduler-shutdown`, stacked on reviewed lifecycle work,
  in a clean
  temporary worktree. No personal
  directories, environment files, paid providers or remote services are used.
- Spend cap: $0. Publication, deployments and real-data migrations are prohibited
  by agent policy; owner performs those after reviewing prepared commits.
- Acceptance: focused regressions, full isolated pytest, Ruff, changed JavaScript
  syntax, Docker build when available, independent review and verification of the
  same frozen revision. Do not treat historical green CI as current verification.
- Current action: fix confirmed earlier-phase safety defects before P5.5.
- Audit checkpoint commit: `d22520f`; backup safety commit: `9fae7f7` on
  `phase-3-backup-safety` (unpublished).
- Queue safety branch `phase-4-queue-safety` ends at `1538c27`, containing
  `0183121` (atomic/owner-safe queue), `890d9a3` (scan dispatch), `a941eb5`
  (Amsterdam scheduler). These branches are stacked, not merged into main.
- Lifecycle branch `phase-4-worker-lifecycle` ends at `29934d9`, with code commit
  `3e314d9`. Main remains unchanged at `1ee1dd3`.

## Branch audit (2026-10-24)

- GitHub reports **no open PRs**. Remote branches are `main` and
  `chore/sustained-delivery` only (fresh fetch with pruning).
- `chore/sustained-delivery` at `a8e8bfc` is patch-equivalent to squash merge
  `5abad7b` (PR #19); all four non-CSV files match the squash result and
  `git cherry main origin/chore/sustained-delivery` marks its commit `-`.
  No unique work needs another merge. Preserve the branch; do not delete it.
- Local `phase-4-match-task` at `6b8c583` is already an ancestor of main.
- Main requires the `quality` check and an up-to-date branch, with admin
  enforcement. Its latest CI run (40071843808) passed at `1ee1dd3`.
- No push, PR creation or merge was performed. These actions are policy-blocked.

## Implementation audit (baseline `1ee1dd3`)

The October 19 brief in the owner's request is the acceptance contract. The old
handoff's "completed" labels overstate completion. Independent discovery reports
were partial and used inconsistent item numbering; the IDs below are reconciled
to the actual brief. This is static evidence plus the baseline 195-test run, not
acceptance of every feature. "Present" means implemented code exists; missing
proof and owner-only gates remain open.

### Phase 0 — present, clean-suite check passed

| Item | Status / evidence | Remaining |
| --- | --- | --- |
| P0.1 | Temporary paths before imports, autouse schema setup, HTTP transport network block, workspace guard in `tests/conftest.py`; baseline suite passed in clean worktree without creating private directories | Guard does not block arbitrary raw sockets or every non-httpx library; existing DB guard misses deletion, WAL-only changes and unrelated private files |
| P0.2 | Feedback tests pass with isolated initialized DB | None found in this slice |
| P0.3 | `tests/factories.py` has job/fake LLM/decision helpers | Some legacy fakes remain duplicated |

### Phase 1 — fixes present, acceptance evidence incomplete

| ID | Code / tests | Remaining |
| --- | --- | --- |
| B1 | Eligible-before-batch and shared exclusion in `matching.match_jobs`, `ranking.excluded_from_matching`; starvation regression in `test_match_rounds.py` | None identified |
| B2 | Ingest/date normalization, fallback ordering and data fix in `sources.py`, `store.py`; date regressions | Data fix still outside numbered migrations (P3.3) |
| B3 | Raw verdict storage, blend and recovery regression in `test_match_rounds.py` | Recovery outside numbered migrations; malformed rows are skipped |
| B4 | Public account context in per-request system message; legacy digest test remains | Obsolete compatibility facade still present (P2.6) |
| B5 | Stale filters plus saved/failed-scan exceptions in `store.py`; regression | Full UI/filter acceptance not independently exercised |
| B6 | Per-owner/job/kind locks in `docs.py`; concurrency regression | Template creation is shared per owner and not yet versioned |
| B7 | Token DF, travel, search-text and queue caches; `scripts/bench_vote.py` | Benchmark targets and exact cached/uncached rank parity not proven this session |
| B8 | Open topics injected; plan-file writes removed | Dead path constants remain; explicit fresh-workspace absence test missing |
| B9 | Unknown topic maps to 400; regression | Test calls handler directly rather than authenticated HTTP route |
| B10 | Detail GET no longer clears doc status | Explicit two-GET no-mutation regression not found |
| B11 | Single errors continue; three consecutive failures stop | Existing regressions present; summary/error behavior needs fuller audit |
| B12 | Named dead helpers removed in earlier phase | Dead compatibility/path code still exists elsewhere; do not conflate with named B12 scope |

### Phase 2 — partial, not accepted

| Item | Status / evidence | Remaining |
| --- | --- | --- |
| P2.1 | Direct HTTP client and fake in `llm_client.py` | Requested protocol/accessor/package/error contracts not implemented; `ServerManager` compatibility facade still owns callers |
| P2.2 | Env-configured URL/key/models, timeout/retries, pricing, user agent | Reasoning controls, json_object mode/fallback, cache-read usage, provider-only session header, admin model/error visibility incomplete |
| P2.3 | Plain prompt files and loader exist | Tool-related wording still in prompts; audit gender-neutral wording |
| P2.4 | Pydantic classes declared in `llm_schemas.py` | **Not used by production calls**; no local schema retry/usage ledger contract, consolidation schema missing, no schema fallback |
| P2.5 | UUID sessions, local history and account system context | History kickoff/truncation/cost accumulation acceptance not fully verified |
| P2.6 | Production no longer starts OpenCode child process | `ServerManager`, legacy helpers/fakes and runtime compatibility remain; owner provider smoke test outstanding |

### Phase 3 — foundation only, not accepted

| Item | Status / evidence | Remaining |
| --- | --- | --- |
| P3.1 | `settings.py` frozen dataclass has tests | **Unused at runtime**; module-level `config.py` paths still authoritative |
| P3.2 | `workspace.py` has tests | **Unused at runtime**; legacy layout and `config.user_path` still used |
| P3.3 | Version runner and backup API exist | Baseline migration is no-op; schema/auth/one-off fixes remain outside version chain; original SQL/tree fixture absent; **backup skipped upgrades from v1+ and occurred after mutations** (active fix) |
| P3.4 | State tables and SQLite-first reads exist | File dual-writes/fallbacks remain; message column rename, failed-draft storage and import/export tools incomplete |
| P3.5 | Synthetic file import regression exists | Full two-account historical fixture, byte-offset/history completeness and crash acceptance missing |
| P3.6 | Not implemented | Legacy branches/binaries/jobs columns/bootstrap rename remain; needs reviewed resumable migration, owner-run copy rehearsal |

### Phase 4 — partial, confirmed operational defects

| Item | Status / evidence | Remaining |
| --- | --- | --- |
| P4.1 | Task table, dedupe/index, API primitives in `tasks.py` | **Non-atomic enqueue and SELECT-then-UPDATE claim races**; key-specific `latest` lacks owner check |
| P4.2 | Worker threads, handler registry, stale recovery | No process flock, periodic long-task heartbeat, owner scope centrally enforced or finish-current-task shutdown; real handler integration tests missing |
| P4.3 | Scan/match/consolidate/document/rerank enqueued; task API exists | **Scan handler signature incompatible with worker**; legacy status flag can wedge retry; handlers swallow failures; meta status still UI truth; JSON polling missing |
| P4.4 | Scheduler and pre-round budget check exist | **UTC rather than Amsterdam; earliest instead of latest due slot**; budget not enforced between LLM calls; restart/timing integration proof missing |

### Phase 5 — partial, earlier-phase dependencies incomplete

| Item | Status / evidence | Remaining |
| --- | --- | --- |
| P5.1 | Home/travel form, manual coordinates, word boundaries, 68-place CSV | Built-in Amsterdam fallback/district model remain; national expansion blocked on D6 dataset/licence, not mandatory under brief default |
| P5.2 | Owner source toggles, table, list/matching filters | Regional/national source metadata, 40-km default policy and corresponding tests missing |
| P5.3 | Signal-based hard filters present | Per-owner category questions/neutral taxonomy and effective-question hash not implemented |
| P5.4 | Neutral consolidation/topic text and threshold 3 | Verify remaining skill text and full keyword cleanup |
| P5.5 | Heading aliases present | Still exactly five bullets; numbered bullets, dynamic schema/parser/render and upload preview absent |

### Phase 6 — completed (baseline audit retained below)

All six items are now implemented and accepted; see the current delivery checkpoint
and separate PRs #31–#38. The table below records the original gaps, not open work.

| Item | Remaining |
| --- | --- |
| P6.1 | Routers/services/web helpers; `main.py` is 1181 lines |
| P6.2 | Authorization dependencies and route inventory guard |
| P6.3 | Scoring package, import-cycle removal and configurable weights |
| P6.4 | Connection closure/busy timeout/FKs, store package/allowlists/orphan migration; `store.py` is 1089 baseline lines |
| P6.5 | Adapter registry, polite robots-aware cached HTTP, known-job detail skip, preserve nonempty fields; dedupe optional |
| P6.6 | B/SIM/RUF rule expansion and public interface type hints; no additional type checker per D8 |

### Phase 7 — not implemented / not accepted

| Item | Remaining |
| --- | --- |
| P7.1 | Explicit proxy trust setting and trusted/untrusted forwarded-IP tests; per-IP limiter |
| P7.2 | Auto secure-cookie mode, security headers/CSP and inline script/style cleanup; keep cookie name |
| P7.3 | Subdomain nginx example without HTML rewriting; no remote beta changes |
| P7.4 | Non-root UID, pinned base/uv, direct venv entrypoint, healthcheck, isolated LibreOffice profiles/no Docker fallback |
| P7.5 | Data-sync guard, predeploy backup, image rollback and retained backup script; remote acceptance owner-only |
| P7.6 | Provider-specific privacy/retention docs and log audit; provider choice remains owner-controlled |

All twelve invariants remain acceptance requirements. The current green suite is
not proof of missing migration, concurrency, paid-attempt accounting or real VPS
acceptance coverage.

## Ordered ready work

1. P3.3 safety slice: back up every existing pending upgrade before schema/data
   changes, fail closed, never overwrite, retain five. Five new regressions first
   failed, then full suite passed (**200 tests**). Review found no blocking defect;
   added WAL snapshot, exact retention and partial-file cleanup coverage:
   **12 migration tests passed**, independently verified; final review found no
   blocking issue. Backup safety slice accepted locally, except Docker gate.
2. P4.1–4.4 safety slices: atomic task enqueue/claim; working scan dispatch/retry
   with durable errors/results; Amsterdam scheduler and latest-slot semantics.
   Implemented regressions failed first; frozen revision now has **218 tests
   passed**, Ruff and all three JavaScript syntax checks passed. Independent
   stress verification confirmed atomic claims/dedupe. Verification found a
   cross-midnight scheduler omission; fixed with a regression. Review requested
   stronger race synchronization and nonvacuous no-fanout coverage; both added.
   **24 affected tests passed**, independently verified; verifier full suite:
   **219 passed**, Ruff clean, seven adversarial probes passed. Correction review
   found no blocking issues. Safety slices accepted locally except Docker gate.
   Quick-restart orphan recovery remains a separate P4.2 lifecycle item.
   Lifecycle implementation now frozen for review: exclusive process lock before
   initialization; central owner scope and inactive-owner rejection; recent
   orphan recovery; periodic heartbeat; client-before-workers startup and
   finish-current-task shutdown; safe queued-only cancellation and terminal
   transition guards. Thirteen regression cases pass; full suite **232 passed**,
   Ruff clean, independently repeated. Static review completed with no blocking
   findings; six adversarial lifecycle probes passed, including second-process
   flock and recovery after a real six-second SQLite write lock. No publication
   or deployment. Remaining lifecycle edge cases are listed below.
3. P5.5: detect 3–8 styled or numbered CV bullets; preserve heading aliases and
   existing five-point templates; propagate exact count through metadata, prompt,
   schema, parser and renderer. Synthetic fixtures only.
4. P5.5: validate uploads and show detected headings/count before saving.
5. Resolve unmet earlier-phase
   prerequisites before claiming Phase 5 accepted or beginning Phase 6.
6. Phase 6 pure refactors, one sub-phase branch at a time, after prerequisites.
7. Phase 7 hardening; deployment acceptance and real-data checks remain owner-run.

## Known gates

- Docker daemon unavailable: container build/parity not yet verified.
- Owner-only: real-provider smoke test, migration rehearsal on copied real data,
  VPS behavior, provider retention choice, publication and deployment.
- D6: full national gazetteer needs an owner-approved licensed dataset; the brief
  explicitly permits the shipped small CSV plus manual coordinates meanwhile.
- No new dependencies, schema migration execution on real data, source recon or
  external provider calls are authorized by this delivery.
- Backup predicate covers released-version upgrades and missing data-fix markers,
  not manually corrupted current-version schemas with all markers intact. P3.3's
  baseline-schema migration remains necessary. Concurrency during multiprocess
  startup is not accepted until the P4 process lock lands.

## Review and verification receipts

- Audit: `ses_e933656deffeWJkFSrBwaxsnyD` (Phases 0–3, partial coverage),
  `ses_e933656d8ffe3zBuAOOlfs5jnl` (Phases 4–7, partial coverage). Numbering was
  reconciled to the supplied brief above; reports are evidence, not acceptance.
- Backup advice: `ses_e9333fcacffe7o7DaqcBaXRExV`.
- Backup review: `ses_e93309f86ffej5K4yAmCN3UQpN`; verification:
  `ses_e93309f85ffeeOBQnToN68JKbx` (200 tests + five scratch adversarial probes).
- Backup production bytes: SHA-256
  `f6f8cec7a363e81c0af601adf9acfbf043647cfc6dfd0ec335c20701c246f663`.
- Docker build attempted; failed to connect to the absent OrbStack daemon.
- No JavaScript changed in the backup slice; node syntax checks not applicable.
- Phase 4 review: `ses_e9326ac68ffeFTjfKJGB1Timtp`; verification:
  `ses_e9326ac63fferYGsYOBBxWCo8P` (complete, including correction round).
- Synthetic 2000-job benchmark (no providers): feedback rebuild 215 ms, full
  rerank 2203 ms, cached queue depth 0 ms, single-job rerank 1 ms. These are
  component timings, **not** proof of the brief's HTTP latency targets. Vote
  still calls feedback rebuild synchronously; move it into the rerank task.
- Scheduler catch-up is intentional: an empty last-fire marker causes the latest
  prior slot to fire on first startup, including yesterday before today's first
  slot. Scheduled scanning remains provider-free; configured match-after-scan may
  enqueue paid work at runtime (never enabled against providers in these checks).
- Lifecycle advice: `ses_e93238395ffeaRi8eQCwLeUBMc`; review:
  `ses_e931a3845ffez34w7vVrYaxJkp` (partial static report), completed independent
  static review `ses_e9316ec48ffeWNKQXt6TlLSAE3`; verification:
  `ses_e931a3840ffefDijkH9TXlTYkY` (complete; source hashes checked unchanged).
- Lifecycle scope is Unix/macOS/Linux only (`fcntl`), matching the supported host
  and Docker platform. Forced container termination may still interrupt tasks;
  deployment grace is an owner-controlled deployment setting, not changed here.
- Matching quality script ran successfully on three synthetic scored jobs with
  rank correlation 1.000. This verifies script execution, not real match quality.

## Current blockers and exact continuation

- At 08:00 UTC the next advisor dispatch (`ses_e93135952ffe2zBWGV8KSz3xWy`)
  failed with **"Go usage limit exceeded"**. This is a subagent-provider quota
  blocker, not exhaustion of primary tools. Do not bypass it or claim an
  unreviewed implementation accepted. Existing lifecycle review/verification
  completed; no new architectural work has started.
- Next ready P4.3 item: move feedback rebuilding to the rerank task, keeping vote
  persistence/single-job rerank instant and $0. Before doing so, resolve durable
  coalescing: a vote arriving while rerank is running currently dedupes to the
  active task and can be missed after its feedback snapshot. Proposed payload
  revision + atomic requeue-on-finish needs advisor review; do not implement a
  naive asynchronous move that loses votes.
- Then enforce the daily budget between LLM escalations (not only at round start),
  propagate document/match/consolidation failures/results into durable task rows,
  and replace meta status/UI polling with tasks.
- Scheduler shutdown follow-up is now implemented in its own branch: removed the
  five-second timed join and clear the completed thread reference. A new failing
  regression reproduced the old timed join before the fix. Final local checks:
  **233 tests passed**, Ruff passed, all three JavaScript syntax checks passed,
  diff whitespace check passed. **Independent review/verification of this final
  two-file follow-up remains pending because of the provider quota blocker.**
  Do not conflate earlier lifecycle reviews with these newer bytes.
- Other lifecycle edges remain: a DB failure in
  both terminal update and error recording may leave a running row until restart;
  a worker may claim one last task in the stop-check race; unbounded handler join
  requires deployment grace. Real resolver integration coverage can be stronger.
- Docker remains unavailable, so **no branch satisfies the complete PR definition
  of done yet**. No phase is being presented as wholly finished.

## Final evidence / handoff

Status: **partial / blocked**, stopped for subagent-provider quota and unavailable
Docker, not a claimed primary runtime limit. No pending background writers or
servers. Child sessions finished; scratch probes remain untracked and are not
part of any commit.

Prepared branch stack (publish/review in this dependency order, owner only):

| Branch | Base | Work IDs / acceptance |
| --- | --- | --- |
| `phase-3-backup-safety` | `main` (`1ee1dd3`) | Audit + P3.3 backup safety; reviewed and independently verified; Docker gate open |
| `phase-4-queue-safety` | `phase-3-backup-safety` | P4.1/P4.3/P4.4 safety slices; reviewed and verified after corrections; Docker gate open |
| `phase-4-worker-lifecycle` | `phase-4-queue-safety` | P4.2/I2/I3 lifecycle safety; static review complete, verifier full232 + six probes; documented residuals and Docker gate open |
| `phase-4-scheduler-shutdown` | `phase-4-worker-lifecycle` | Final scheduler stop safety; local233/Ruff/JS pass; independent review and Docker pending |

Final follow-up bytes:
- `app/scheduler.py` SHA-256
  `b36d23ff45930a0e185bf83a4ee92d005aa5afb35850df88d28d2c14039b3ea5`.
- `tests/test_scheduler.py` SHA-256
  `aa6c3076084415cb393703a3bf9c28f940e91961b68d36240c80c106268fba9e`.

No dependencies added; no real-data migration, destructive cleanup, provider
smoke call, remote environment change, push, PR creation, merge or deploy was
performed. The work was done in a clean temporary worktree outside the repository;
the original checkout stayed on unchanged `main`.

Resume: review the final scheduler follow-up, run Docker when the owner makes its
daemon available, then obtain advisor input on durable rerank coalescing before
moving feedback rebuilding out of the vote route. Continue the unmet earlier
phase contracts listed above; do not skip directly to Phase 6 or claim P5 done.
