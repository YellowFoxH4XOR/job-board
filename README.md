# India + remote technology jobs

One daily-updated JSON file of technology jobs in India and fully remote jobs explicitly open to India or worldwide applicants.

[![Checks](https://github.com/YellowFoxH4XOR/job-board/actions/workflows/ci.yml/badge.svg)](https://github.com/YellowFoxH4XOR/job-board/actions/workflows/ci.yml)
[![Daily collection](https://github.com/YellowFoxH4XOR/job-board/actions/workflows/daily.yml/badge.svg)](https://github.com/YellowFoxH4XOR/job-board/actions/workflows/daily.yml)

## Outputs

- [`day.json`](day.json): the only published jobs file. Each successful run replaces it with matching listings observed or reconfirmed as active, plus source coverage and errors. `first_seen_at` carries over from the previous snapshot while a job remains listed; a returning job starts a new streak.
- `registry/discovered.json`: employer-discovery state, not a job archive.
- [Broadsheet](https://jobs.kelvanic.com) serves `day.json` as a web app, a REST API and an MCP server. After each published run, the workflow asks Broadsheet to load the new commit. This needs the `BROADSHEET_REFRESH_TOKEN` repository secret; without it, Broadsheet picks the snapshot up within 30 minutes.

The workflow starts at **20:00 IST / 14:30 UTC** daily. GitHub may delay scheduled starts; publication happens after collection completes. Run it manually from **Actions → Daily job collection → Run workflow → full**. Smoke mode generates a preview artifact without replacing published snapshots.

## What is collected

The seed registry includes Weekday, Instahyre, major portals (LinkedIn, Indeed, Naukri), India/startup/specialist boards, remote feeds, and direct employers including **Railway, Supabase, Automattic, HighLevel, GitLab, Cal.com, Todoist, Tiger Data, Temporal, and CrowdStrike**.

- Documented public ATS adapters: Greenhouse, Lever, Ashby, SmartRecruiters, Workable, enabled Personio XML, and Teamtailor RSS.
- Public Workday career-site adapter; each tenant/site is tracked independently.
- Public feeds: Remotive, Remote OK, 4dayweek.io, Jobicy, Himalayas, Working Nomads, and RSS/Atom.
- Public board APIs: Geektrust per-role jobs API and Hirist category API (paginated listings).
- [Startup Jobs](https://startup.jobs/api) RSS: up to 50 recent jobs per engineering, software engineer and remote feed. When displaying these jobs, credit Startup Jobs and link the title directly to the original listing. Use the original URL as canonical when republishing.
- [Remote.io](https://remote.io/sitemap-active-jobs.xml): a bounded sample of active job pages, prioritizing India and worldwide titles. Descriptions may be short public summaries. Cutshort uses its [software engineering category](https://cutshort.io/jobs/software-engineering-jobs); Buffer uses its [Ashby board](https://jobs.ashbyhq.com/buffer).
- HTML/JSON-LD, React Flight, and Homerun/Vue discovery for career pages and public boards. Configured JavaScript pages use isolated Chromium rendering, including public pagination controls; access-verification pages remain reported as blocked.
- Isolated JobSpy processes for the configured major portals (LinkedIn, Indeed, Naukri), with a technology-role query matrix and bounded 200-record batches. Completed batches survive later timeouts. Descriptions are retained as supplied by the search response; per-job detail fetching is off by default to avoid losing an entire query to slow detail requests.
- Automatic company discovery from the community-maintained [Remote In Tech](https://github.com/remoteintech/remote-jobs) profiles. Each full run refreshes directory metadata, recognizes direct ATS URLs, and checks up to 80 unresolved career sites (oldest checked first). Resolved sources join daily collection. Directory region/remote-policy labels are **hints, not proof of vacancy eligibility**.
- ATS board discovery through the Common Crawl index: every run samples index blocks for Greenhouse, Ashby, Lever, Workable, SmartRecruiters, Teamtailor, Personio and Workday URLs, extracts tenant boards whose public API still returns postings, and registers them as employer sources. Dead tenants are remembered for 30 days. Employer sources rotate oldest-planned-first, capped per run (`--employer-limit`, default 600), so the registry can grow without stretching one run.
- A bypass ladder for sources that gate datacenter addresses: (1) plain request, (2) browser TLS/HTTP2 fingerprint via `curl_cffi`, (3) rotating free proxy pool refreshed daily into `state/proxies.json`, (4) reader relays. JavaScript pages use a stealth-patched Chromium (`patchright`) with a real browser fingerprint (`RENDER_HEADED=1` runs it headed under Xvfb) and retry once through a proxy before reporting blocked. Portal batches try direct first and only then use proxies.

Edit `config/sources.yaml` and `config/employers.yaml` to add or tune sources. `config/watchlist.yaml` records gated, paid or unresolved sources and aliases. Adzuna and Jooble stay `blocked` until `ADZUNA_APP_ID`/`ADZUNA_APP_KEY`/`JOOBLE_KEY` repository secrets exist.

For **foundit and Glassdoor**, set the optional `SERPER_API_KEY` repository secret to enable [Serper](https://serper.dev/) Google Search in the feeds shard. Each full run uses up to six searches. The collector extracts job titles, employers and locations from indexed results with direct portal links. These are not confirmations that the destination still accepts applications. Without the key both sources report `blocked`.

To check the key and sample foundit, Glassdoor, Startup Jobs, Buffer, Remote.io and Cutshort without publishing, run **Daily job collection → source-check**. This uses up to six Serper searches and prints per-source counts in the job log.

## Coverage is explicit

`complete` and per-source reports are part of the data contract. This is a maintained set of sources, **not an exhaustive census of every job on the internet**.

- `success`: the adapter finished its configured collection scope.
- `partial`: a feed window, search cap, crawl/time budget, missing page, or unverified catalog boundary limits coverage.
- `blocked`: a source denied access or its robots policy prevents collection.
- `unsupported`: a page did not expose structured/readable job records; a dedicated or rendering adapter is needed.
- `failed`: a transport/parser/runtime failure, or a missing shard artifact.

HTML discovery and keyword searches never claim exhaustive coverage. The collector never logs in and never solves CAPTCHAs: it only re-fingerprints, rotates free proxies and relays, which fails soft back to `blocked`. Missing records from failed/partial sources are **not confirmed closures**. Partial runs publish observed records and report gaps. A total failure or zero matching results preserves the last good `day.json`; diagnostics remain available as workflow artifacts.

Known feed boundaries include Remotive's 24-hour delay, 4dayweek's up-to-48-hour delay, Jobicy's seven-day discovery window/three-hour delay, and RSS retention windows. Jobicy listings outside its feed window are kept only when present in the previous `day.json` and confirmed active by its status API.

## Filtering and record identity

India-based technology roles can be onsite, hybrid, or remote. International roles require fully remote work **and** explicit India/worldwide eligibility. Generic “remote” or “APAC” labels are insufficient. Specific country restrictions override generic remote-company benefits. Travel, timezone overlap, city requirements and shifts are retained when exposed by a source.

Job descriptions, original listing/application links, salary metadata, timestamps and source references are retained. Deduplication uses job-specific canonical application URLs, without rewriting the original attribution links. Talent pools and explicitly closed/expired vacancies are excluded. `status: listed` means advertised by the source at collection time, not independently employer-confirmed hiring.

## Run locally

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12 (uv can install it).

```bash
uv sync --extra portals --extra browser --extra impersonate
uv run --extra browser python -m patchright install chromium
uv run ruff check .
uv run pytest -q
uv run job-board discover --mode smoke
uv run --extra portals --extra browser job-board collect --shard feeds
uv run job-board proxies refresh   # optional: refresh the free proxy pool used by the ladder
```

`run/plan.json` contains all generated shard names. Collect each desired shard into a separate directory, then merge:

```bash
uv run --extra portals --extra browser job-board collect --shard employer-0 --output run/results/employer-0
uv run job-board publish --root run/preview
```

For a full plan use `uv run job-board discover --mode full`. Optional `GITHUB_TOKEN` is sent only to `api.github.com`. Public feed collection requires no paid scraper service. API-key/subscription-only sources remain on the watchlist until deliberately configured.

## Operations

Collection is sharded across GitHub-hosted runners and committed once. Workflows cannot overlap. Checkpoints, previews and failure reports expire after one day. HTTP response caches are not uploaded between runs. Dependencies are locked in `uv.lock`, and third-party Actions are pinned to commit SHAs.

Use the Actions run summary and `day.json`'s `sources` field to inspect source failures or truncation before interpreting counts. Public repository schedules can be disabled by GitHub after extended inactivity; re-enable the workflow from Actions if necessary. For a current-only checkout, clone with `git clone --depth 1`.
