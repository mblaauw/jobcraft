<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="./art/small-dark.png">
  <source media="(max-width: 600px)" srcset="./art/small-light.png">
  <source media="(prefers-color-scheme: dark)" srcset="./art/dark.png">
  <img alt="Jobcraft — Would my own algorithm hire me?" src="./art/light.png" width="100%">
</picture>

# Jobcraft

**I’ve run an IT department.** My CV thinks I’d like to do it again. I’d rather write code.

Jobcraft ranks Dutch vacancies against your CV, your preferences and your votes. Pass on a job and its score drops to 10 or less. Like it and the score goes to at least 80. You get the last word.

[Try it on my shortlist](https://michel.blaauw.fyi/jobcraft/) · [Quick start](#quick-start) · [How matching works](#matching)

## Start with one vacancy

Paste a vacancy or add your CV and rate up to five examples. You can search, vote and track applications locally without an AI provider key. Connect a provider for detailed assessments, tailored CVs and letters.

The interface is in Dutch. FastAPI, Jinja and SQLite run locally or on your own server.

| Capability | What it uses |
| --- | --- |
| Paste a vacancy, edit a profile, filter, vote and manage the board | Local files and SQLite |
| Scheduled collection and reading employer pages | Network access to configured sites |
| Similarity ranking | Optional local embedding model, bundled with the image |
| Quick assessment | System One endpoint, key and verified cost ceiling |
| CV conversion, coaching, detailed assessments and writing | OpenAI-compatible provider with verified cost and token ceilings |
| PDF conversion | LibreOffice, bundled with the image |
| Optional email | Configured SMTP server |

Without provider keys, search, filters, saving, the board and voting work locally.
New accounts see all travel distances until they choose a limit. A match score
orders vacancies. Detailed AI explanations appear only for selected jobs. A vote
never buys one. Check Vacancies for updates unless you configured email delivery.

## Quick start

Install Python 3.12+ and `uv`. Use a new directory for the first run. Provider keys are optional.
`scripts/check.sh` also needs Node, which syntax-checks the page scripts. PDF output needs
LibreOffice (`SOFFICE_BIN`) or the Docker image (`DOC_PDF_IMAGE`); without either you get Word files only.

```sh
uv sync
test -e .env.local || (umask 077 && cp -n .env.example .env.local)
# edit .env.local: APP_USER and a unique APP_PASSWORD. Leave unused provider keys empty.
uv run uvicorn app.main:app --env-file .env.local --host 127.0.0.1 --port 8080 --no-access-log
```

Open <http://127.0.0.1:8080/login>. On first startup the app creates the first
account from `APP_USER` / `APP_PASSWORD`, plus a local `admin` account. The
admin password is generated and written once to `.runtime/bootstrap-accounts.json`
(mode 0600, git-ignored; in the container it is `data/runtime/bootstrap-accounts.json`).
Change passwords through **Account** afterwards.

`APP_USER` / `APP_PASSWORD` only seed the first account. They are not consulted
for later logins. In an existing workspace, keep the current `APP_USER` value:
changing it renames the legacy account (its password is unchanged); other
accounts are unaffected.

### Worker lifecycle

Use a single combined process locally. Compose runs one web process and one
worker sharing the data directory. Each role holds its own file lock and the
combined process holds both. Do not remove locks to start another instance.

`TASK_WORKERS` (default `4` in the app) controls the in-process task worker threads, not
uvicorn workers. Tasks restore their persisted owner's scope; inactive or missing
owners fail closed. Active tasks receive a heartbeat every 30 seconds. After a
restart, tasks left running are marked interrupted so they can be retried.

Shutdown stops scheduling and waits for current handlers before closing the LLM
client and releasing the process lock. Allow enough termination grace for long
provider calls; an external forced kill can still interrupt work. Only queued
tasks can be cancelled; running handlers finish before their concurrency slot is
released. This queue does not promise exactly-once external side effects after a
crash; inspect immutable document versions before retrying interrupted work.

## Code boundaries

`app/main.py` composes the application; `routers/`, `runtime.py`, `workflows.py`
and `web_helpers.py` own HTTP, lifecycle, queued work and presentation respectively.
`web.py` owns the shared renderer. `auth/` separates credentials, sessions, security,
bootstrap and account/admin routes. Every endpoint has an inventoried permission.

`scoring/` contains acyclic rules, signals/travel, cache digest primitives and blend
configuration. `MATCH_WEIGHT_RULE`, `MATCH_WEIGHT_FIT`, `MATCH_WEIGHT_LLM`,
`MATCH_WEIGHT_TASTE` default to `0.10`, `0.30`, `0.25`, `0.35`; missing components are
renormalized and an all-unavailable configured blend falls back to rules. Feedback
never enters paid verdict keys. Your own vote wins: a thumbs down caps that vacancy
at 10, a thumbs up lifts it to at least 80.

The taste score uses a local meaning index (`job_index.py`). After each scan the
worker turns new public vacancies into vectors with a static model2vec model on the CPU
(`EMBED_MODEL`, baked into the image as float16 by `docker/fetch_model.py`), using only
the words that set it apart. `taste.py` scores each vacancy by closeness to the
functions sought and to the vacancies the account voted on, saved, ignored or had
judged by the AI. Votes trigger a local rerank without a new provider judgement.
Above the web limit (400 visible vacancies), the click saves the vote, a
provisional score for that vacancy and the request to rerank in one transaction.
The provisional score uses rules and current assessments. The worker applies
feedback, calibration and semantic neighbours to the full selection. Repeated
votes share one queued pass, with one follow-up if votes arrive during a pass.
Smaller selections also reblend immediately using cached vectors.
Private imports stay out of shared token statistics and embeddings. On upgrade,
the worker rebuilds the public index when a local model is available. The old
index and old vacancy reading files are ignored. They can still contain material
derived from earlier imports, so include them in your local privacy review.

`store/` groups persistence by tables. Each context commits or rolls back its own
transaction. A request can reuse a connection between completed transactions.
Nested queries use separate handles. The request closes its idle connection on exit.
Outside a request each context closes its connection. SQLite uses foreign keys,
WAL and a 5000 ms busy timeout. Migration 6
backs up through the existing upgrade path, refuses orphan/cross-owner references
before rebuilding child tables, and never fabricates parents or deletes orphans.
An integrity failure needs owner investigation; no production migration was part
of Phase 6 acceptance.

Adapters are discovered from `app/adapters/`: add one module declaring `KINDS` and
`scan(client, source, entry, summary, limit_per_source=None)` plus configuration.
`JobItem` and transport/adapter protocols live in `adapters/interfaces.py`.
Public scans use cookie-free HTTP with robots checks, host pacing, bounded retries
and conditional caching. Robots 404 permits fetching; a robots redirect is followed up to
five times; denied, unavailable or endlessly redirected policies fail closed. Authenticated clients/requests are unsupported.
Only public responses are cached (64 files, at most 2 MiB each) under the runtime
directory. Known rich job details are skipped for 3 days from the last real
detail fetch (the EURES and Exenzo adapters use their own periods); empty updates cannot erase existing fields, and a feed's short text
cannot replace a full text whose page was read in the last month. A vacancy is only
marked as seen without a new read when its last read kept it, so a page that closed
expires by itself.

Ruff includes `B`, `SIM`, `RUF`. Public scoring/store/LLM/task interfaces are hinted;
dynamic provider JSON remains explicit dictionaries. No extra type checker is
required. Synthetic import/size/interface guards run in pytest.

## Data and privacy

The following local state is private and git-ignored.

```
data/
  app.db                 SQLite database (accounts, sessions, jobs, matches, usage)
  jobs/                  original account documents and metadata
  profile/               legacy profile, preferences, answer log, history
  users/<id>/            per-account profile, jobs, templates and seed files
  templates/             CV template + identity derived from the account's CV
  sources.yaml           first-run import for the shared source configuration
seed/                    optional local bootstrap material (never committed)
.runtime/                local runtime logs and one-time account bootstrap
```

Never commit `data/`, `seed/`, `.runtime/` or environment files. The repository
also ignores databases, generated documents and common secret files.

Matching can send a public profile excerpt, search preferences, approximate travel
information and vacancy details. Document writing can send public facts, employer
research and vacancy text. Free-form Studio notes, personal stories and plan answers
stay local. Quick-start answers become profile material used in matching and follow-up
questions. Enter only information you want to share with those providers.

Keep private text under `Privé`, `Persoonsgegevens` or `Open vragen`. Private labels
also cover compounds like `Privéadres`. A workplace such as `Privékliniek` remains
visible. Unrecognised sibling headings stay private until a recognised public section,
such as `Werkervaring`, resumes. See `app/profile_sections.py` for the full list.
Under **Mijn cv → Meer over jou**, expand the warning about unread text to
inspect a possible false positive. Select only work lines you want to share.
Confirmation adds the displayed copies to `Verder` and
can trigger new assessments. Other hidden lines stay hidden. To withdraw a
copy, delete it from the full profile editor under **Notities**. Earlier
documents and information already sent to a provider are unaffected.

Moving private notes keeps other private sections protected. A stale profile or
an oversized note needs review before saving. Keep the edit tab open until you
have copied or saved the text. In CV review, expand the contact filter to check
omitted lines. Rephrase a work fact if the filter mistakes it for an address.

SQLite holds the current profile. The Markdown file is a local export and a fallback
for older workspaces without a database profile. Review the text shown before you send a CV. Automatic
redaction can miss identifiers in prose. Provider retention is separate from
the local log. An original Word layout retains its original work history. Review that content before sending.

The studio fills the contact block from saved fields. A download preview shows the beginning of the selected version. A suggestion or an
email subscription alone does not publish an address. Check earlier downloads
and saved versions separately. Deleting a story invalidates plans and blocks
AI rewrites of older studio documents. Historical files remain available.

AI logs under `ai-log/` keep call metadata by default. `AI_LOG_CONTENT=1` also
records prompt, response and diagnostic text. Switching it off hides earlier
diagnostic text from the admin interface. The entries remain on disk until
deletion or expiry. The scheduler sweeps inactive accounts too.
`AI_LOG_DAYS` defaults to 30. Account exports and backups are sensitive.
Run `uv run python -m deploy.privacy --data data` for a read-only inventory.
See the [privacy cleanup and migration guide](docs/privacy-migration.md) for
optional text checks, a verified clean copy and rollback. Treat the archive as
personal data. A clean copy retains private profiles and historical documents.
Before upgrading, follow the [backup and restore drill](docs/backup-restore.md)
and open restored documents from both account layouts in a disposable copy.

### Optional offline retention

Stop the web process and worker, make a private backup and run
`uv run python scripts/retention.py` to preview counts. Add `--apply` to
delete unreferenced expired public jobs last seen over 180 days ago and usage
records over 365 days old. Unconfirmed charges remain. Pending tasks block deletion. This changes historical totals. Retention is manual.
Account removal requests a WAL checkpoint after deletion. Other readers can delay
truncation. Existing backups and exports need their own retention policy.

## Accounts

- New accounts start empty: no profile, preferences, votes, matches or documents.
- A new account can upload its own base CV (PDF or Word) through **Account**.
- Administrators manage accounts and shared sources. They can revoke invitations
  and issue a one-time reset link valid for one hour. This invalidates the old password
  and sessions immediately. Share the link privately. Anyone holding it can set a password.
- Account includes contact editing and self-deletion for eligible members. Sessions
  expire after 14 days. Copy unsaved work before signing in again.
- There is no public registration and no workspace-reset endpoint.

## Matching

1. **System One gate** answers typed questions per vacancy and caches signals.
   An empty shared facts answer can get one additional paid facts request on
   a later matching run, subject to eligibility and budget. This allowance is
   shared across accounts. A failed retry consumes it. No retry runs on a vote
   or at startup. Personal fit is kept when missing facts are recovered.
2. **Deterministic ranker** blends rule score, signals and a fresh LLM verdict.
3. **Detailed assessments** can cost money. For eligible unvoted jobs the
   matcher considers the highest ranks with uncertain signals or no quick
   assessment available. A request for a deeper assessment can bypass the
   rank threshold. Each round can also sample confident matches for calibration
   within the same batch. Set `MATCH_SAMPLE=0` to disable sampling (default 2).
   Opening an eligible job can also start a paid assessment. If the quick
   check is unavailable or has used its daily allowance, opening the job can
   trigger a full assessment even outside the batch shortlist. Provider
   limits apply to all these routes.

Known conflicts with weekly hours or minimum monthly pay remove new jobs
from the default list. Use the wider-search switch to inspect them. Jobs with
unknown terms remain candidates. Explicit list filters require a mention.
A paid verdict key covers prompt version, public profile, relevant preferences,
vacancy content, employer, hours and travel inputs. Votes stay outside the key.
Older keys can require a new assessment during ordinary matching.

### Spending limits

Before enabling AI, set the same limits on the web process and worker. Missing or
invalid ceilings disable the affected provider. Local filters, voting, editing and
the application board work without either provider.

| Setting | Meaning per account, UTC admission day |
| --- | --- |
| `MATCH_DAILY_BUDGET_USD` | Shared by both providers across all features. Default $0.50. Zero permits only verified free calls. |
| `AI_DAILY_TOKEN_LIMIT` | LLM input and output combined. Default 500,000. Zero disables this daily token check. |
| `SYSTEMONE_DAILY_LIMIT` | System One attempts. Default 80. Zero stops them. |
| `LLM_MAX_CALL_USD`, `SYSTEMONE_MAX_CALL_USD` | Guaranteed maximum billed USD per HTTP attempt for each provider, including fees. Use zero only for guaranteed free service. |
| `LLM_MAX_CALL_TOKENS` | Positive provider-enforced maximum for input, output and reasoning tokens **combined** per attempt. |

Jobcraft estimates the prompt as one token per three UTF-8 bytes rounded up,
plus 64 tokens for framing, and requires at least 256 tokens for output.
For 27,500 bytes allow at least 9,487 tokens in total. Non-ASCII text and schemas
can increase this requirement. Raising the ceiling allows an immediate retry of
a local size refusal. An unreadable paid answer is set aside until the next day.
Unconfirmed charges, including HTTP 429 responses, keep their reservations.
Quick-start questions and old-format rewrites run in the worker.

Use upstream limits that cover every model available to administrators. The LLM
client also sends the token ceiling as an output bound. This alone cannot bound
the whole request. Leave the provider disabled if you cannot verify its maxima.
Use a provider account limit for the invoice, especially with other consumers.

Every attempt, including a retry, fallback or admin probe, reserves its maximum
in SQLite before sending. Concurrent processes share the ledger. A final response
can return unused headroom separately for cost and tokens. Missing usage retains
the unknown amount. Timeouts, crashes and interrupted streams leave the maximum
counted for that day. Conflicting stream reports also retain the maximum.
Admin totals include these holds. A reported overrun records
the charge and blocks further calls for that account for the day. Check the
provider contract before resuming. Old records may omit unknown charges. For an
upgrade, drain old workers and start both roles on a fresh UTC day.

### Measuring catalogue performance

Run `uv run python scripts/bench_vote.py --jobs 10000 --repeat 4` for a disposable
offline catalogue. Run each size in a fresh process. The web pass ranks up to 400
jobs and queues the rest. The full pass measures all rows separately. Peak RSS
includes fixture creation, the test client and prior operations in the process.
Add `--route` to include the worker's route decisions and event history.
Use `--labels 1500` for a mixed catalogue with historical votes. Run once with
and once without `--model /path/to/potion-multilingual-128M`. This requires a
local model2vec directory. The script reports cold index and wish builds,
unchanged refresh, peak child RSS and median vote POST time. The benchmark
then runs the queued worker pass separately and reports its duration, route
count and a digest of the final scores for cross-revision comparisons.
The CLI will fail if the requested model or embeddings are unavailable.
See [the delivery history](plan.md) for before-and-after measurements and tests.

### Evaluating usefulness

Use the quality report to compare recorded pre-vote scores with human answers.
The newest-first, rules-only and full rankings use the same dated daily sample.
The daily round selects informative jobs. Its results cannot establish a benefit
for all vacancies. Old decisions without baselines are excluded from this comparison.
Use the [offline shortlist study](docs/shortlist-evaluation.md) for a blinded,
consent-based comparison on a frozen pool.

```sh
uv run python scripts/matching_quality.py              # legacy account
uv run python scripts/matching_quality.py --user name  # another account
```

## Sources

The first startup waits for a scheduled scan. The default `SCAN_TIMES=07:30,17:30`
uses Amsterdam time. An empty value disables the default schedule. Saved admin settings
take precedence. A partial scan alone cannot retire a missing vacancy. Getro and
EURES spend part of their existing detail allowance rechecking older listings.
An explicit closure can hide an old vacancy from discovery. Saved applications
remain available. The four administrator
review flags leave the current source choices unchanged.

Active adapters and examples live in
`seeds/sources.yaml`. A new installation copies them to `data/sources.yaml` and from
there into the database once; after that the database counts and edits to the data
file are not read. To change a source on an existing installation, edit the seed and
raise its `revision`. Admin controls on `/sources` scan or toggle the shared
catalogue. An administrator with a search profile can switch to personal choices
there to hide a source for their account alone. Browser-only sources use
`local-json` imports so the container stays browser-free.

A one-time `source_parser_v3_cutoff` in SQLite separates existing vacancies
from new arrivals. Only new arrivals use structured weekly hours, updated
place spellings in text, additional entity decoding and recovery of malformed
structured postings on pages with a text fallback. Older vacancies still
receive genuine source edits. Future publication dates are repaired on normal
rescans without a bulk rewrite.

## Documents

Per job and account, generated CVs and letters live under `data/jobs/` or
`data/users/<id>/jobs/`. Every generation creates a new immutable version
(`kind-vN.docx`, metadata and a PDF if conversion succeeds). A failed render
can leave a gap in version numbers. Store the workspace on a filesystem that
supports SQLite locking and hard links within one directory tree.

For a custom Word layout, put contact details above the profile in the body.
Remove running header and footer text, private notes and unanswered questions.
The layout keeps the rest of the original work history. Only confirmed contact
fields populate the generated contact block. Check older versions separately.
Automated name and number checks are heuristics. Verify every claim before use.

Employer research is reused for matching vacancy inputs. Rebuilding an older plan
without a research fingerprint can refresh it once. AI rewrites require a current
public profile and eligible document version. Manual edits remain available.

The studio at `/jobs/<id>/sollicitatie` works in stages: read the vacancy and public
employer pages (`app/employer_research.py`), make a plan with the person's evidence and
three angles (`app/application_plan.py`), then write, check and revise
(`app/document_pipeline.py`). Numbers and names that appear nowhere in the source are
flagged without AI (`app/document_content.py`). The layout (`app/document_design.py`,
`app/document_letter.py`) is a real Word file and the source of the PDF.

Which model does what is set per task at `/admin/ai`. A choice there wins over
`LLM_MODEL_<TASK>`, which wins over `LLM_MODEL`.

PDF conversion uses LibreOffice; on macOS without it, the app can use the local
Docker image as converter.

## Docker

```sh
test -e .env.local || (umask 077 && cp -n .env.example .env.local)
# Set APP_USER and a unique APP_PASSWORD. Leave unused provider keys empty.
docker compose up --build
```

Fill the provider keys and the first account in `.env.local` before the first start.

The app listens on `127.0.0.1:18080` and keeps data in `./data`, seed material in
`./seed`. The container includes LibreOffice; LLM calls use the configured API endpoint.

## Deploying

`scripts/deploy_vps.sh` uploads committed runtime files from local HEAD to a
Docker host. Uncommitted edits stay local. For a first installation only,
`SYNC_DATA=1` prepares an offline clean archive and includes the five recognized
seed filenames. Both remote data and seed directories must be absent.
The host backup runs as the deployment account. With the default image and
bind mounts it needs UID 1000 or root to read owner-only files. A root first
installation assigns the new read-only seed directory to the app UID.
Environment files are excluded. Before the first deploy, create the remote
application directory and provision `.env` and `.env.local` there as described
below. Keep both files private (mode `0600`). A failed image build aborts before the container is recreated.

Before the upload, `deploy/preflight.sh` from the new commit checks the new Compose
files against the settings on the host and names AI ceilings that are missing.
When they do not fit, the deploy stops there and nothing on the host has changed.
It cannot see a missing Docker network or a failing build. The upload removes
files that the commit no longer has from the code folders (`app`, `docker`,
`deploy`, `prompts`, `seeds`, `.opencode/skills`) and lists them. Keep files of
your own outside those folders. Once the new version passes the health check,
the host's `REVISION` file names its commit. A version that starts but fails
that check stays up; `REVISION` then still names the previous one. Each deploy
gives the image the app ran until then the name `jobcraft:rollback-<stamp>`;
the three that ran last are kept, healthy or not. To go back, tag one as
`jobcraft:local` and run `up -d` with both Compose files. That restores the
application code only: the Compose files on the host stay those of the newer
commit, and after a database upgrade the data needs a backup restored too.
`FULL_COPY=1` stops the app first and stores all of `data/`, including logs and
sign-ins, as `jobcraft-full-<stamp>.tgz` beside the backups. The app stays down
until the new version runs. Full copies are never removed automatically.
When a step fails or the connection is lost while the app is down, the script
starts the containers that exist. Before the new version was started that is
the previous version; afterwards it can be partly the new one, and the script
says which. It cannot do this when its own process is killed or the host
reboots at that moment: check the app after an interrupted deploy.

Use a dedicated HTTPS origin. Set a unique `APP_PASSWORD` in the remote
`.env.local` before first startup. Set `PROXY_NETWORK` and `JOBCRAFT_PROXY_IP`
in the remote Compose project's `.env` file for interpolation. Use the proxy
container's fixed IP on that network. When Docker assigns that address, set
`JOBCRAFT_PROXY_CONTAINER` to the proxy container's name as well: every deploy
then looks the address up and stores it. After the proxy container is recreated,
deploy again. The VPS overlay enables secure cookies
and pins forwarded-header trust to that address. Update existing proxies manually
to overwrite `X-Forwarded-For` with `$remote_addr` and disable access logging for
sensitive URLs as shown in `deploy/nginx.conf.example`. A path prefix on another
application's origin shares its trust boundary. Set `VPS_HOST` and optionally
`VPS_DIR` when invoking the deployment script.

## Local AI demo

Use invented profiles and vacancies only. Run these commands in separate terminals
on the same machine. The stand-in binds to loopback and answers with sample text.
The zero-dollar settings below apply only to this free local stand-in. Leave
production limits intact. Stop each process with Ctrl+C.

```sh
uv run python scripts/dev_ai_stub.py --dir "$(mktemp -d)"
```

```sh
demo=$(mktemp -d)
# Set DEMO_PASSWORD in this shell before running the next command.
APP_DATA_DIR="$demo/data" APP_RUNTIME_DIR="$demo/run" APP_SEED_DIR="$demo/seed" \
  APP_USER=demo APP_PASSWORD="${DEMO_PASSWORD:?Set a unique demo password first}" SCAN_TIMES="" EMBED_MODEL=0 \
  LLM_BASE_URL=http://127.0.0.1:8099/v1 LLM_API_KEY=stub LLM_MODEL=stub-model \
  LLM_MAX_CALL_USD=0 LLM_MAX_CALL_TOKENS=32768 APP_SKIP_LLM=0 \
  SYSTEMONE_URL=http://127.0.0.1:8099/v1/decisions RUNWARE_API_KEY=stub \
  SYSTEMONE_API_KEY=stub SYSTEMONE_MAX_CALL_USD=0 SMTP_HOST="" \
  uv run uvicorn app.main:app --host 127.0.0.1 --port 8080 --no-access-log
```

The demo starts without vacancies: add one with **Vacature toevoegen** and paste
an invented text. The stand-in covers the two AI endpoints. Employer research can still access
public sites. Leave the employer and vacancy URL blank for a synthetic pasted
vacancy. The Studio can show the generated CV and letter. Open **Voorbereiden**
on the vacancy page to see interview questions and the profile comparison.

## Tests

`scripts/check.sh` runs Ruff, checks the syntax of every browser script, check
script and shell script, and runs pytest. It calls the working tree dirty when
anything is uncommitted, new files included. CI runs it on Python 3.13, the
version in the container image; 3.12 is the oldest that works. A change to the
image or its startup is checked with `scripts/container_smoke.sh`. To time list, filter, dashboard and source requests on a temporary
25,000-row catalogue, use `uv run python scripts/bench_catalogue.py --check`.

```sh
scripts/check.sh
tools=$(mktemp -d)
npm install --prefix "$tools" --no-audit --no-fund --ignore-scripts playwright-core@1.66.1 axe-core@4.14.1
"$tools/node_modules/.bin/playwright-core" install chromium --only-shell
NODE_PATH="$tools/node_modules" uv run --frozen node scripts/browser_regression.cjs
```

Browser checks launch a disposable local web process and remove its workspace
on exit. Set `CHROMIUM` to an existing executable to skip the install step.

For a supplementary type check after `uv sync --locked`, run
`uv tool run --isolated --from mypy==2.5.0 mypy --python-executable .venv/bin/python --ignore-missing-imports --follow-imports=silent app`.
This checks annotated application code and leaves the runtime dependencies unchanged.

Tests use temporary databases and never call paid providers. Personal data and
the working database are not part of the repository or its history.

## Project layout

```
app/            FastAPI routes, auth/tenancy, matching, documents, storage
prompts/        task prompts for profiles, matching, coaching, documents and insights
.opencode/      project skills (document, vacancy, source and UI standards)
seeds/          source catalogue template
scripts/        the check script, browser checks, benchmarks, the local AI stand-in and the server update script
deploy/         backup, checks before an update, and the compose and proxy examples for a server
tests/          isolated unit and route tests
docs/           design and verification records
```
