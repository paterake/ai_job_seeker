# Configuration: ai_job_seeker

This doc covers config files, keys, defaults and rationale only. When to run what is in
[RUNBOOK.md](RUNBOOK.md); intent and limitations are in [INTENT.md](../ai_context/project/INTENT.md). Every
config file lives in `implementation/job_seeker/config/`, except the contract search's, which are listed under
[Contract search](#contract-search).

| File | Tracked in git | Owns |
|---|---|---|
| [backend.yaml](../implementation/job_seeker/config/backend.yaml) | yes | LLM backend mode, the default CV location and the secret lookup root |
| [search.yaml](../implementation/job_seeker/config/search.yaml) | yes | Job sources and generic ingest filters |
| [exclusions.yaml](../implementation/job_seeker/config/exclusions.yaml) | yes | Hard-block policy for match |
| `profile/<candidate>.yaml` | **no** (gitignored PII) | The candidate profile |
| `agencies.yaml` | yes | Opt-in recruitment-agency sites read with `--agencies`: `user_agent`, `request_timeout_s`, `default_crawl_delay_s` (minimum gap between requests to one host; a longer robots `Crawl-delay` wins), `max_pages_per_site`, `max_child_sitemaps_per_site`, and per site `sitemap`, `job_url_pattern`, `enabled` and `skip_reason`, plus optional `title_slug_exclude` (slug terms that drop a URL) and `slug_filter` (default true; false turns off the include filter for a site whose URL slugs lack the job title). There is no age key: the cut-off reuses `max_age_days` from `search.yaml` |
| `tenders.yaml` | yes | Opt-in UK public-sector tenders read with `--tenders`: `user_agent`, `request_timeout_s`, `request_delay_s`, `max_pages` (per endpoint), `max_results`; `filters` (`stages`, `min_tender_end_days`, `cpv_prefixes`, `keywords`, `title_exclude`); and per endpoint `url`, `paging` (`links_next`), `since_param`, `params`, optional `notice_url`, `enabled`, `skip_reason`. There is no age key: the window reuses `max_age_days` from `search.yaml` |
| `output/` | **no** (gitignored) | Every generated artefact, plus the applied-jobs store |

Tracked config never contains secrets or candidate facts. `backend.yaml` does carry an absolute
CV folder path and CV file stems, which identify the candidate. That is a known exposure.

## backend.yaml

| Key | Default if absent | Meaning and rationale |
|---|---|---|
| `default_mode` | `agent` | `agent` / `local` / `cloud`. Keep it at `agent`: the reference machine has 8 GB of RAM and local models can run it out of memory. |
| `local.model` | empty | Used only when `default_mode: local`. Fills in the local model if none was requested at run time. |
| `local.base_url` | the substrate's default | Endpoint of the local model server. |
| `local.timeout_s` | the substrate's default | Request timeout for the local model, in seconds. |
| `cloud.provider`, `cloud.model` | empty | Opt-in only. Set **both** or **neither**: setting just one is rejected. Setting both enables cloud whatever `default_mode` says. API keys never go here. |
| `profile.cv_dir` | `implementation/job_seeker/config/profile` | Folder holding the source CV. Absolute paths are used verbatim; relative paths are resolved from the workspace root. Keep the CV outside the repo. |
| `profile.cv_docx_stem`, `profile.cv_pdf_stem` | `CV` | Expected file names, without extension. If the named file is missing, the first `*.docx` / `*.pdf` in `cv_dir` is used. |
| `secrets.apikey_root` | none (required) | Folder holding one file per API key ([Secrets](#secrets)). `~` is expanded. Keep it outside the repo. |

## search.yaml

| Key | Default if absent | Meaning and rationale |
|---|---|---|
| `sources.<name>` | — | One block per known source: `adzuna`, `reed`, `themuse`. Any other source name is ignored. |
| `sources.<name>.enabled` | `false` | Whether ingest calls this source. |
| `sources.<name>.base_url` | **required** | API endpoint, used exactly as written (with no `/v1` suffix added). If missing, config load fails. |
| `sources.adzuna.country` | `gb` | Country segment of the Adzuna URL. |
| `sources.adzuna.results_per_page` | `50` | Page size. |
| `sources.adzuna.max_pages` | `1` | Maximum pages per ingest run. The file sets 3. |
| `sources.reed.results_to_take` | `100` | Reed returns one page of this size. |
| `filters.max_age_days` | `21` | Postings older than this are dropped. Must be greater than 0. Half this value is the "fresh posting" threshold the scorer uses. |
| `filters.dedupe_on` | `["title", "company"]` | Cross-source dedupe fields. Only `title` and `company` are recognised. |

The Muse's page count (3) and every request timeout (30 s) are code constants, not config.

## exclusions.yaml

The hard-block policy. Edit this file, not code, when the candidate rules out a kind of role.
Matching is case-insensitive and word-bounded, and the file is read once per process. **A
missing or malformed file disables every exclusion without any error.**

| Key | Applied to |
|---|---|
| `blocked_language_tokens` | Single words in the title. Ignored when the title contains "english". |
| `blocked_language_phrases` | The title, and the first 1500 characters of the description |
| `blocked_engineering_phrases` | The title |
| `blocked_senior_phrases` | The title |
| `blocked_construction_phrases` | The title |
| `blocked_teaching_subjects_phrases` | The title |
| `geo_allow_prefixes` | Location substring that marks a role as allowed |
| `geo_allow_postcode_prefixes` | Location prefix (UK outward code) that marks a role as allowed |
| `blocked_geo_tokens` | Location, checked only when neither allow list matched |
| `blocked_geo_countries` | Location, checked only when neither allow list matched |

The current list contents are in [exclusions.yaml](../implementation/job_seeker/config/exclusions.yaml).
The catch-all title tokens (engineer, engineering, architect, tester, devops, sre) and both
cohort keyword sets are code constants, not config (gap, see
[INTENT.md → Known Limitations](../ai_context/project/INTENT.md#known-limitations)).

## Candidate profile (`profile/<candidate>.yaml`)

The default file is `profile/kiera.yaml`. It is PII, gitignored, and written with owner-only
permissions. Top-level keys `identity`, `target`, `summary`, `skills` and `experience` are
required and must be non-empty. `education` and `achievements_and_awards` are optional.

| `target.*` key | Used by | Notes |
|---|---|---|
| `roles` | Scorer role overlap | Extraction leaves it empty or puts in a hint, flagged for review. The job-search skill fills it with the confirmed role list. |
| `locations` | Scorer location bonus | Substring match against the listing location. |
| `remote` | Scorer remote component | Takes `remote_only`, `hybrid_or_remote_ok` or `onsite_only`. Any other value is neutral; extraction writes `any`. |
| `expected_salary_min` | Scorer salary component | **Extraction does not write this key**, so salary scoring is neutral unless it is added by hand. |
| `salary_min_gbp`, `salary_max_gbp` | Profile summary only | Written by extraction. **Not read by the scorer.** |
| `contract_types`, `seniority` | Nothing yet | Required-review fields. |

## Secrets

**No secret values in any file in this repo.** Secrets are looked up in this order, and the
first non-empty value wins:

1. A file at `<root>/<service>/<file>`. `<root>` is `secrets.apikey_root` in
   [backend.yaml](#backendyaml) (committed value `~/Documents/__cfg/apikey`).
2. An environment variable. Variables can come from a gitignored `.env` file in the directory
   the command runs from. Variables that are already set are not overwritten.

| Service | File under the root | Environment variable | Required |
|---|---|---|---|
| Adzuna | `adzuna/app_id`, `adzuna/app_key` | `ADZUNA_APP_ID`, `ADZUNA_APP_KEY` | yes, otherwise the source is skipped |
| Reed | `reed/api_key` | `REED_API_KEY` | yes, otherwise the source is skipped |
| The Muse | `themuse/api_key` | `THEMUSE_API_KEY` | no; it works keyless at a lower rate limit |

Cloud-LLM API keys are resolved by `ai_agent_core`, not by this repo, and never from the environment or `.env`
(core 0.14.0): see [Core configuration](#core-configuration).

## Core configuration

`ai_agent_core` reads no environment variable (core 0.14.0). `match` and `draft` take `--config-dir`, a
use-case folder outside the repo; without it the core runs unconfigured, which is enough for the default
agent mode.

| File in `--config-dir` | Effect |
|---|---|
| `layout.yaml` | `roots.output` is the core's output root (`paths.output_dir`); no default, absolute and outside any repository. Needed only when the core writes (for example `telemetry_jsonl` in `run.yaml`). |
| `process.yaml` (optional) | The core's process keys, for example `paths.api_key_dir` or `providers.anthropic.api_key_file` / `providers.openai.api_key_file` (cloud keys, by file, never the value). |
| `run.yaml` (optional) | The core's run keys (budgets, guardrails, telemetry sink). |

Cloud mode also needs `--llm-base-url`: the core has no default endpoint (0.13.0).

## Output locations

- Output root: `implementation/job_seeker/config/output/` (gitignored).
- Applied-jobs store default: `output/_pipeline/applied_jobs.json`.
- Archive retention is 7 days. That is a code constant, not config.
- The full layout convention is in [RUNBOOK.md → Output folders](RUNBOOK.md#output-folders).

## Contract search

Config for `implementation/contract_search/config/`. Each file declares its keys, and the loader fails on an
undeclared or missing key.

| File | Tracked in git | Owns |
|---|---|---|
| `search.yaml` | yes | Job sources (Adzuna, Reed; The Muse is disabled because it returns 403 without a key) and the age filter (14 days) |
| `scoring.yaml` | yes | Contract, day-rate, IR35 and remote patterns (case-insensitive regexes over title and description), the valid `target.remote` modes (`remote_modes`) and which of them skip the location-free query pass (`remote_modes_without_location_pass`), the yearly-salary threshold and its contract and permanent wording (`yearly_salary_min`, `yearly_salary_contract_patterns`, `yearly_salary_permanent_patterns`), the hybrid wording that cancels a text-read remote (`hybrid_patterns`), required-clearance patterns (`clearance_patterns`), the lowest figure read as a day rate rather than an hourly one (`day_rate_plausible_min`), default `blocked_title_phrases` and `seniority_phrases`, `contract_type_map` (source employment types to `contract` or `permanent`, applied before `blocked_contract_types`; a list such as `full_time, contractor` or `contract/temporary` maps each element and `contract` wins), and the score weights |
| `profile/<candidate>.yaml` | **no** (gitignored PII) | Identity, `skills`, and `target`: `queries` (one ingest pass each), `title_weights` (best phrase found in the title sets the title score, 1-100), `locations`, `remote`. Optional: `day_rate` (`floor`, `inside_target`, `ideal`, which must satisfy floor <= inside_target <= ideal; absent means no rate rule), `clearance_held` (default false; true removes the clearance penalty), and `blocked_title_phrases` / `seniority_phrases` (absent uses the `scoring.yaml` lists; present replaces them, so a graduate candidate can allow "graduate") |
| `apify.yaml` | yes | Opt-in Apify actors (CWJobs, JobServe, Indeed, Jobsite): actor ids, input templates, the output-field mapping (a dotted path reads nested output, e.g. `location.raw`), per-actor `query_as` (`list` or `scalar`), `location_as` (`string` or `list`), `enabled` and `skip_reason`, `max_queries`, polling and wait limits |
| `output/` | **no** (gitignored) | `latest_shortlist.{md,json}` plus a timestamped copy in `_archive/` |

Keys come from the same environment variables as above (`ADZUNA_APP_ID`, `ADZUNA_APP_KEY`, `REED_API_KEY`).
A listing is dropped when its title is outside `title_weights`, matches a blocked phrase, is permanent or has no
contract signal (`require_contract`), carries a yearly salary (`yearly_salary_min`) without contract wording, or is
neither in a target location nor remote. Adverts that say hybrid or name days on site are not read as remote. IR35
changes the score (outside +20, inside -30) and is `unstated` when the advert does not say; required security
clearance (SC, NPPV, DV) costs 20 (`clearance_required`) unless the profile sets `clearance_held`. With a profile `day_rate`, a stated day rate (advert text, else a salary field
between `day_rate_plausible_min` and `yearly_salary_min`) whose top figure is under `floor` drops the listing; an
inside-IR35 top rate under `inside_target` costs 10; a top rate of `ideal` or more adds 5. An unstated rate is never dropped. Apify sends only the first `max_queries` profile queries (a `scalar` actor such as Indeed makes one run per query, deduped by listing id), so
keep the queries you most want from CWJobs and JobServe first.

`--apify` adds CWJobs, JobServe and Indeed through Apify. It needs `APIFY_API_TOKEN` in the environment (set with
`secret-set`) and spends Apify credit: the free plan has $5 a month, and one `--apify` search measured about $0.18 on 2026-12-03
(Indeed 3 x $0.0089, JobServe $0.128, CWJobs $0.028). Without the token, or if Apify refuses a call, each actor is recorded as a skip and the run goes on. A run
that outlives `max_wait_s` is aborted. Use only actors with limited permissions: an actor that asks for full access
to the Apify account does not belong in `apify.yaml`. An actor whose query field takes one string (`query_as: scalar`, as Indeed does) gets one run per profile query (up to `max_queries`), and rows are deduped by listing id. A failed query is a SKIP for that query and the other queries still run. Indeed costs about $0.0008 a job; the live check
of one run at `maxItems: 10` measured $0.0089. Jobsite is configured but switched off (`enabled: false`): its actor needs
residential proxies, which the free Apify plan does not include, so `--apify` prints a SKIP line with the configured reason and spends
nothing; its field mapping has never run. Indeed has no scalar contract-type field, so `contract_type` stays empty and the contract signal comes
from the advert text. The overlap between Indeed and the other boards has not been measured. CWJobs adverts apply through Totaljobs (one shared inventory),
so the CWJobs actor's apply link is the listing URL and no separate Totaljobs actor is configured.

`--tenders` (config `--tenders-config`, default `config/tenders.yaml`) reads UK public-sector tenders from the OCDS release-package
APIs of Contracts Finder and Find a Tender (public, no key). Live check 2026-12-03 (URL, date, claim): both
`https://www.contractsfinder.service.gov.uk/Published/Notices/OCDS/Search` and
`https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages` answer HTTP 200 JSON, take `stages=tender`, `limit` and a window start
(`publishedFrom` / `updatedFrom`), return `links.next` while more pages exist, and send no rate-limit headers. Paging therefore follows `links.next`,
bounded by `max_pages`. Filters run client-side (Contracts Finder has no keyword filter): `tender.status` in `stages`; `tenderPeriod.endDate` at least
`min_tender_end_days` ahead; and a whole-word, case-insensitive keyword in the title is required; a title holding any `title_exclude` word is dropped; a CPV prefix is only a supporting reason shown in Matched and never qualifies a tender alone. Tenders are not roles: no day-rate or IR35
scoring. They appear in a separate "Tenders" section of `latest_shortlist.md`, soonest closing first, capped by `max_results` (not by `--top`), and in
`latest_tenders.json` (plus an archive copy); `latest_shortlist.json` stays a top-level array, unchanged. Under `--dry-run` the tender endpoints are
not called: the run prints `SKIP tenders: dry-run (no API calls)` and writes no tenders file. A live `--tenders` run always rewrites `latest_tenders.json` (an empty array when nothing matched or every endpoint was skipped), so an earlier run's file never looks current. A later page answering a non-200 status keeps the tenders already read and records `SKIP tenders:<endpoint>: partial: HTTP <status> on page <n>`; any other error on a later page (timeout, connection error, bad JSON) drops that endpoint as a skip. A refusing or failing endpoint is a
`SKIP tenders:<endpoint>: <reason>` line and the run exits 0. `ocdskit` was considered and rejected (it packages and merges OCDS data; it does not
fetch or filter). Notice pages answer curl with 403 (bot protection) but are ordinary links in a browser.

`--agencies` (config `--agencies-config`, default `config/agencies.yaml`) reads recruitment-agency sites without any API: for
each enabled site it checks `robots.txt`, reads the sitemap (one level of child sitemaps, at most
`max_child_sitemaps_per_site`), keeps URLs matching `job_url_pattern`, keeps those whose URL slug carries a `title_weights` phrase of the profile (whole slug words; `slug_filter: false` skips this) and none of the site's `title_slug_exclude` terms (nothing left is `SKIP ... no job URL matches slug filter`), drops those whose `lastmod` is older than `max_age_days`
(undated URLs are kept, after the dated ones), fetches the newest `max_pages_per_site` pages and reads their schema.org
`JobPosting` JSON-LD (the slug filter runs before any page is fetched, so the page budget goes to candidate pages). Every request is refused if robots.txt disallows it and is spaced by the larger of the robots `Crawl-delay`
and `default_crawl_delay_s`, so a run takes about pages times that delay per site. A disabled, refused, unreachable or empty site is a
`SKIP agency:<site>: <reason>` line and the run goes on. Live check on 2026-12-03 (a normal client): Sanderson
(`sandersonplc.com`, robots `Crawl-delay: 10`), SR2 (`sr2rec.com`) and Lorien (`lorienglobal.com`) are on and yield
JobPosting from their job pages (Lorien nests it under `mainEntity` of a WebPage; the reader walks nested JSON-LD). A bounded
run of 10 pages each took about 35 s (Sanderson), 75 s (SR2, which also reads the sitemap index) and 35 s (Lorien). Harnham is off:
its job pages carry no JobPosting (only BreadcrumbList). Tenth Revolution is listed but off: robots `Crawl-delay: 60`, no
JobPosting on its pages; its RSS feed answers a normal client but would need a different extraction. Lorien's terms forbid
copying for commercial or business use: the operator chose to include it (anchor doc), and its robots.txt allows crawling.
SR2 postings often carry no `hiringOrganization`, so their company is empty; many SR2 and Sanderson roles are not data or AI and
are dropped by the scorer (the slug filter now keeps them from being fetched).

Each opt-in source reports a funnel (`FUNNEL <source>: stage=count`, and a "Source funnel" table in `latest_shortlist.md`): agencies `urls`, `dropped_exclude`, `dropped_slug`, `fetched`, `kept`; Apify `runs`, `fetched`, `dropped_duplicate`, `kept`; tenders `pages`, `seen`, `dropped_date`, `dropped_filter`, `dropped_exclude`, `kept`; then the scoring outcomes (`dropped:<reason>`, `shortlisted`). Tenders need a title keyword (CPV alone no longer qualifies) and no `title_exclude` word.
