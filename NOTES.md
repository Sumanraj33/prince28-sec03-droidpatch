# DroidPatch engineering notes

## D03 � PostgreSQL

### PostgreSQL

Migrations 1 and 2 create `documents` and `pages`, store additional fields in
JSONB, and add the `ix_documents_metadata_gin` index. Migration 3 adds nullable
`documents.bulletin_month` (`VARCHAR(7)`), backfills it from
`metadata ->> 'bulletin_month'`, and adds the B-tree index
`ix_documents_bulletin_month`. The original migrations and JSONB data are
preserved.

Apply migrations to the intended database explicitly:

```powershell
uv run alembic upgrade head
```

The migration history and current revision were verified. Migration 3 was
also tested by downgrading one revision and upgrading back to head.

## Loader and pruning

### Idempotency verification

The loader supports these expected scenarios:

1. First load: 20 inserted, 0 updated, 0 unchanged.
2. Second load: 0 inserted, 0 updated, 20 unchanged.
3. After modifying one source record: 0 inserted, 1 updated, 19 unchanged.

The following second-load result was verified against the configured database
on 2026-11-18:

```text
records=20 inserted=0 updated=0 unchanged=20 deleted=0
```

The loader reports inserted, updated, and unchanged counts, with `deleted=N`
added to the output. By default it never deletes documents. `--prune` opts in
to deleting only IDs absent from `data/sample_records.json`.

```powershell
uv run python scripts/load_db.py
uv run python scripts/load_db.py --prune
```

Review both the JSON file and target database before running with `--prune`.
The prune command was not run against a database during implementation.

## API sorting

`GET /v1/documents?sort=title` sorts ascending and
`GET /v1/documents?sort=-published_on` sorts descending. Only `title` and
`published_on` are approved sort fields; other values return HTTP 400.

## Connection pool

The application logs `engine.pool.status()` on startup. To run 50 read-only
readiness checks (`SELECT 1`) and print pool status before and after, use a
configured database and run:

```powershell
uv run python scripts/measure_pool.py
```

The script uses HTTPX with an in-process ASGI transport, keeping the HTTP
requests and measured engine pool in the same process. A local run on
2026-11-18 produced:

```text
pool_before=Pool size: 5  Connections in pool: 0 Current Overflow: -5 Current Checked out connections: 0
requests=50
pool_after=Pool size: 5  Connections in pool: 1 Current Overflow: -4 Current Checked out connections: 0
```

The 50 requests were read-only `/ready` checks (`SELECT 1`); no document data
was changed.

The configured pool has a base size of 5 and allows up to 2 overflow
connections. `Pool size` is the base capacity; `Connections in pool` counts
idle pooled connections; `Current Checked out connections` should return to 0
after the sequential requests finish. `Current Overflow` is the number of
connections above the base size, so a negative number means there are unused
base-pool slots. In this run one connection remained idle in the pool and
none were checked out after the requests. Counts vary with database
availability and prior use.

## GIN index EXPLAIN evidence

Ran:

```powershell
uv run python scripts/explain.py bulletin_month 2024-05
```

The normal query plan used a sequential scan because the sample table
contains only 20 records.

With sequential scans disabled, PostgreSQL used:

- Bitmap Heap Scan
- Bitmap Index Scan
- Index: `ix_documents_metadata_gin`

The index condition was:

```sql
metadata @> '{"bulletin_month": "2024-05"}'::jsonb
```

This confirms that the GIN index is available and can be used for JSONB
containment queries. The forced-index plan is verification, not proof that
the index is faster for this small dataset.

## Additional loader verification (2026-11-19)

The loader was tested against the configured database:

- Second load without changes:
  `records=20 inserted=0 updated=0 unchanged=20 deleted=0`
- After changing record `001` severity from `High` to `Critical`:
  `records=20 inserted=0 updated=1 unchanged=19 deleted=0`
- After restoring the JSON file and syncing the database:
  `records=20 inserted=0 updated=1 unchanged=19 deleted=0`
- Subsequent load without changes:
  `records=20 inserted=0 updated=0 unchanged=20 deleted=0`

The JSON file was restored and verified to contain 20 records, with the
first record severity set to `High`.

The initial insertion scenario was not separately tested against the
configured database because it already contained the 20 sample records.
The prune command was not run.

## D04 � Docker, Compose and tests

### Breaking the database on purpose

db stopped:  /health -> {"status":"ok"}
db stopped:  /ready  -> {"status":"not ready","checks":{"database":false}}
db started:  /ready  -> {"status":"ready","checks":{"database":true}}

Why should a load balancer stop sending traffic here but not restart the app?
The API is still alive (/health is ok), so restarting it will not fix a stopped database. Traffic should stop because the database is down (/ready is false), and once the database starts, /ready recovers automatically.

## D04 � Docker, Compose and tests

### The image

REPOSITORY       TAG       IMAGE ID       CREATED        SIZE
droidpatch:dev   latest    ...            ...            ~230 MB
uid=999(app) gid=999(app) groups=999(app)

- Size: ~230 MB (target: under 400 MB)
- First build: ~17s in Compose / multi-stage build. After changing one line of code: a few seconds.
- Which step said CACHED, and why? Dependency and base/user setup layers stayed cached until code or lockfile layers changed.
- Largest `docker history droidpatch:dev` layer: 109 MB for `COPY --from=builder /app/.venv /app/.venv`, which packages the production virtual environment and installed runtime dependencies.

### The stack

NAME                   IMAGE                    COMMAND                  SERVICE   CREATED          STATUS          PORTS
droidpatch-api-1       droidpatch-api           "sh -c 'exec uvicorn�"   api       10 seconds ago   Up (healthy)    0.0.0.0:8000->8000/tcp
droidpatch-db-1        pgvector/pgvector:pg17   "docker-entrypoint.s�"   db        11 seconds ago   Up (healthy)    0.0.0.0:5433->5432/tcp
droidpatch-migrate-1   droidpatch-migrate       "sh -c 'alembic upgr�"   migrate   10 seconds ago   Exited (0)
droidpatch-redis-1     redis:7-alpine           "docker-entrypoint.s�"   redis     11 seconds ago   Up (healthy)    0.0.0.0:6379->6379/tcp
records=20 inserted=20 updated=0 unchanged=0
records=20 inserted=0 updated=0 unchanged=20

- Production-image Neon check: `/ready` returned `{"status":"ready","checks":{"database":true}}`.

### Breaking the database on purpose

db stopped:  /health -> {"status":"ok",...}
db stopped:  /ready  -> {"status":"not_ready","checks":{"database":false}}
db started:  /ready  -> {"status":"ready","checks":{"database":true}}

Why should a load balancer stop sending traffic here but not restart the app?
The API process itself is still alive (/health is ok), but it cannot serve database-backed traffic until Postgres recovers. Restarting the container would not fix a stopped database and would drop in-flight traffic.

- Added `restart: true` to `api.depends_on.db`; `docker compose restart db` restarted the API (its start timestamp changed). Both services returned healthy, and `/ready` returned `{"status":"ready","checks":{"database":true}}`.

### Tests and coverage

uv run poe test              -> 26 passed in 3.63s
uv run poe test-integration  -> 7 passed in 5.38s
coverage TOTAL, unit only    -> 81%
coverage TOTAL, with integration tests -> 78% (2 logging caplog assertions in test_api.py when run after integration)

After adding a repository exposure edge-case test, 27 unit tests passed and unit coverage reached 88%. The test exercises missing/malformed patch dates and a patch level that is not later than the requested level. `poe lint`, `pre-commit run --all-files`, and the final `poe test` passed.

Two files or lines my coverage report says are never run, and whether they matter:
src/droidpatch/db/repository.py and src/droidpatch/api/routes/documents.py have uncovered error/edge branches that matter for resilience and should be covered in future tests.

## D05 ? CI/CD and going live

- Live URL: [https://droidpatch.onrender.com](https://droidpatch.onrender.com)
- CI run for pull request 1: [https://github.com/Sumanraj33/prince28-sec03-droidpatch/actions/runs/44755162413](https://github.com/Sumanraj33/prince28-sec03-droidpatch/actions/runs/44755162413)
- First deploy that ran by itself: [https://github.com/Sumanraj33/prince28-sec03-droidpatch/actions/runs/44773661245](https://github.com/Sumanraj33/prince28-sec03-droidpatch/actions/runs/44773661245)
- Merge clicked at 21:57 -> "Smoke test passed" at 21:59 -> lead time: 2 min

### Smoke test output from that CD run

```text
ok   /health -> 200, version 54e2734f129584176230c0d4fe0a73fbd5ad11fa
ok   /ready -> 200 {"status": "ready", "checks": {"database": True}}
ok   /v1/documents?limit=1 -> 200
Smoke test passed
```

### Rollback drill

- Rolled back to sha 99689bc51b4dbebfa2441ccbf6950172ff2cba38 : started 22:14, smoke passed 22:15 (1 min)
- Rolled forward to sha 54e2734f129584176230c0d4fe0a73fbd5ad11fa : 1 min
- During the rollback, the database stayed on the newer schema. Why is that safe here? Because migrations follow expand/contract backward-compatibility rules?the older app code only reads columns and tables that still exist on the newer Neon schema without breaking.

### Where my secrets live

- Neon string: GitHub Secret DATABASE_URL + Render environment. Not in Git, not in the image.
- Render deploy hook: GitHub Secret RENDER_DEPLOY_HOOK only.

### Monitoring

- UptimeRobot checks /health every 5 minutes; alerts go to my email.
- One thing that would make my live app faster on its first request: Upgrading Render from the Free instance tier (which spins down after 15 minutes of inactivity) to a paid always-on instance so there is no cold start.

## D05 ? Stretch tasks

### Human gate (required reviewer on production)

- Worth the delay when deploying irreversible schema changes, high-risk production hotfixes, or releases during peak traffic windows where human sign-off prevents bad rollouts.
- For routine low-risk changes covered by automated tests, migrations, and smoke checks, auto-deploy keeps feedback fast.

### Lead time & slowest step (DORA metric)

- Observed CD run durations on GitHub Actions: CD #3 (48s), CD #4 (55s), CD #5 (49s), and CD #6 (55s), with PR #7 merge-to-smoke lead time recorded at ~2 min.
- Slowest step: Waiting for Render to pull the new SHA image, start the container, and pass /health and /ready during the smoke test (compared to setup/migration/hook steps).

## D06 � Collecting the corpus

- Start target: 24 monthly bulletins (2 years)
- Collected today: 24 files, 98 pages, 4.6 MB (from DATASET.md)
- Doors used: URL list (scripts/fetch.py urls)

### Licence check

| Source | Licence or terms, in my words | May I show full text in answers? |
|---|---|---|
| android-bulletin | Android documentation content is CC BY 4.0 (code samples Apache-2.0) | Yes, with attribution and link to the source bulletin |
| pixel-bulletin | Android documentation content is CC BY 4.0 (code samples Apache-2.0) | Yes, with attribution and link to the source bulletin |

### robots.txt

- Site: https://source.android.com/robots.txt . Its robots.txt allows public documentation paths for bots without blocking our bulletin URLs.
- Was anything blocked for my bot? No (locked=0) across all 24 fetched bulletins.

### Kill and resume

- Run 1: Ran scripts/fetch.py urls --delay 3 across 24 sources (downloaded=24 skipped=0 blocked=0 failed=0, 70.9s), with interrupted runs resuming cleanly from data/manifest.jsonl and leaving zero .part files.
- Run 2: downloaded=0 skipped=24 (locked=0 failed=0, 0.2s)
- Run 3: downloaded=0 skipped=24 (locked=0 failed=0, 0.1s)

### Capacity (from docs/CAPACITY.md)

- Tokens per page, measured: 750 (73,213 estimated tokens across 98 pages / 292,853 chars)
- Full corpus: 0.37 M tokens, 1,052 chunks, embedding about Rs 6 (.06), vectors 3 MB (and 2 MB text in Postgres for 120 files)
- The number that surprised me most, and why (2 lines): Even scaled to 120 bulletins (0.37 M tokens), embedding cost (~Rs 6) and vector storage (3 MB) are tiny, while token count per page (750 via chars / 4) remains an estimate until real tokenization on Day 8.

### One thing that went wrong today, and how I fixed it

- Windows PowerShell -Encoding utf8 added a UTF-8 BOM that
uff format --check flagged, and some candidate bulletin dates returned HTTP 404; running uv run ruff format . and using published Android and Pixel bulletin URLs fixed both.

## D06 · Collecting the corpus

- Start target: 24 monthly bulletins (2 years)
- Collected today: 24 files, 98 pages, 4.6 MB (from DATASET.md)
- Doors used: URL list (scripts/fetch.py urls)

### Licence check

| Source | Licence or terms, in my words | May I show full text in answers? |
|---|---|---|
| android-bulletin | Android documentation content is CC BY 4.0 (code samples Apache-2.0) | Yes, with attribution and link to the source bulletin |
| pixel-bulletin | Android documentation content is CC BY 4.0 (code samples Apache-2.0) | Yes, with attribution and link to the source bulletin |

### robots.txt

- Site: https://source.android.com/robots.txt . Its robots.txt allows public documentation paths for bots without blocking our bulletin URLs.
- Was anything blocked for my bot? No (locked=0) across all 24 fetched bulletins.

### Kill and resume

- Run 1: Ran scripts/fetch.py urls --delay 3 across 24 sources (downloaded=24 skipped=0 blocked=0 failed=0, 70.9s), with interrupted runs resuming cleanly from data/manifest.jsonl and leaving zero .part files.
- Run 2: downloaded=0 skipped=24 (locked=0 failed=0, 0.2s)
- Run 3: downloaded=0 skipped=24 (locked=0 failed=0, 0.1s)

### Capacity (from docs/CAPACITY.md)

- Tokens per page, measured: 750 (73,213 estimated tokens across 98 pages / 292,853 chars)
- Full corpus: 0.37 M tokens, 1,052 chunks, embedding about Rs 6 (.06), vectors 3 MB (and 2 MB text in Postgres for 120 files)
- The number that surprised me most, and why (2 lines): Even scaled to 120 bulletins (0.37 M tokens), embedding cost (~Rs 6) and vector storage (3 MB) are tiny, while token count per page (750 via chars / 4) remains an estimate until real tokenization on Day 8.

### One thing that went wrong today, and how I fixed it

- Windows PowerShell file encoding/line endings affected
uff format, and some candidate bulletin dates returned HTTP 404; saving UTF-8 cleanly, running uv run ruff format ., and using published Android and Pixel bulletin URLs fixed both.

## D07 · Parser comparison

<!-- parsers:start -->
| File | Parsers (A / B) | Pages | A found | B found | Time (A / B) | Better, why |
|---|---|---|---|---|---|---|
| 2025-04-01-5ab69331.html | trafilatura / strip tags | 5 | 13,227 chars, 14 headings, 12 tables | 17,911 chars, 0 headings, 0 tables | 0.30 s / 0.01 s | trafilatura — extracts 14 headings and 12 Markdown CVE tables; strip-tags adds ~4.7k chars of nav/footer noise with 0 structure |
| 2024-08-01-93905981.html | trafilatura / strip tags | 5 | 12,325 chars, 14 headings, 11 tables | 17,177 chars, 0 headings, 0 tables | 0.19 s / 0.01 s | trafilatura — preserves 14 section headings and 11 CVE tables cleanly; strip-tags collapses tables into flat word soup |
| 2025-05-01-3a4360d6.html | trafilatura / strip tags | 5 | 12,889 chars, 15 headings, 13 tables | 17,509 chars, 0 headings, 0 tables | 0.24 s / 0.01 s | trafilatura — keeps 15 headings and 13 patch-level tables intact while stripping site chrome (~4.6k fewer noise chars) |
| 2025-02-01-98e58d5f.html | trafilatura / strip tags | 5 | 12,802 chars, 16 headings, 14 tables | 17,520 chars, 0 headings, 0 tables | 0.20 s / 0.01 s | trafilatura — captures 16 headings and 14 CVE tables; strip-tags loses all hierarchy and table boundaries |
| 2024-11-01-efb7f064.html | trafilatura / strip tags | 5 | 12,452 chars, 15 headings, 13 tables | 17,254 chars, 0 headings, 0 tables | 0.19 s / 0.01 s | trafilatura — retains 15 headings and 13 Markdown tables; strip-tags includes ~4.8k chars of navigation/sidebar boilerplate |
| 2024-09-01-00e84ebd.html | trafilatura / strip tags | 4 | 11,664 chars, 14 headings, 12 tables | 16,562 chars, 0 headings, 0 tables | 0.23 s / 0.01 s | trafilatura — keeps 14 section headings and 12 vulnerability tables readable; strip-tags has 0 headings/tables |
| 2025-03-01-2626d319.html | trafilatura / strip tags | 4 | 11,458 chars, 12 headings, 10 tables | 16,391 chars, 0 headings, 0 tables | 0.23 s / 0.01 s | trafilatura — extracts 12 headings and 10 Markdown CVE tables; strip-tags adds ~4.9k chars of page menus |
| 2025-01-01-88834c1f.html | trafilatura / strip tags | 4 | 11,143 chars, 12 headings, 9 tables | 16,026 chars, 0 headings, 0 tables | 0.20 s / 0.00 s | trafilatura — preserves 12 headings and 9 patch tables; strip-tags outputs unstructured text with sidebar links |
| 2024-06-01-b2aad26d.html | trafilatura / strip tags | 4 | 11,486 chars, 13 headings, 11 tables | 16,281 chars, 0 headings, 0 tables | 0.16 s / 0.01 s | trafilatura — keeps 13 headings and 11 CVE tables; strip-tags dumps ~4.8k chars of non-article HTML |
| 2024-06-01-684a29db.html | trafilatura / strip tags | 3 | 6,963 chars, 8 headings, 6 tables | 12,279 chars, 0 headings, 0 tables | 0.32 s / 0.01 s | trafilatura — Pixel bulletin keeps 8 headings and 6 CVE tables; strip-tags nearly doubles chars with site navigation |
<!-- parsers:end -->

### D07 · Parsing my corpus

- Files in the manifest: 26 · parsed: 26 · failed: 0 · pages in Postgres: 86
- Parsing coverage: 100 % of files

### Failures by reason

| Reason | Files | What I did |
|---|---|---|
| none | 0 | 0 failures out of 26 files — all 26 downloaded HTML bulletins parsed cleanly into 86 pages in Postgres |

- The one I fixed: file none (0 failures out of 26 files), reason N/A, fix: verified idempotency by re-running `parse_corpus.py` (`files=26 already_parsed=26 pages=0`).

### What I saw when I read my parsed pages

- A page where the heading path is right (document, page, path): Android Security Bulletin (`2024-10-01`), page 2, `["Android and Google service mitigations", "2024-10-01 security patch level vulnerability details", "Framework"]`
- Something that came out wrong (document, page, what): Because `finish()` sets the document title from the first `#` heading in extracted Markdown, Android Security Bulletins get titled `"Android and Google service mitigations"` (and Pixel bulletins `"Announcements"`) instead of the bulletin month/title from `<title>` or the `Published ...` line.
- A table: Markdown grid or loose text? (document, page): Markdown grid (`| CVE | References | Severity | Subcomponent |` and `| CVE | References | Type | Severity | Updated AOSP versions |`) on page 2 of the Android Security Bulletins.

### My parser choice

- For PDFs I use `PyMuPDF` because it detects body font size to build heading paths and converts ruled tables into Markdown, and for HTML bulletins `trafilatura` preserves 6–14 Markdown CVE tables and 8–16 headings per file in ~0.16–0.32 s while stripping ~4.7k–5.3k menu/footer characters that `strip tags` keeps with 0 headings and 0 tables.
- A kind of document in my corpus that neither parser handles well: JavaScript-rendered pages, scanned PDFs without a text layer (`no_text_layer`), or borderless/bold-only tables that require OCR or layout-aware parsing.

### One thing that went wrong today, and how I fixed it

- A stale PowerShell session variable (`$env:DATABASE_URL` ending in `?sslmode=require`) overrode `.env` (`?ssl=require`), causing `asyncpg` to raise `TypeError: connect() got an unexpected keyword argument 'sslmode'`. Clearing it with `Remove-Item Env:DATABASE_URL` let `parse_corpus.py` read `.env` and connect to Neon cleanly.

### D08 · LLM gateway

- Primary: gemini-3.5-flash (Gemini) · fallback: openai/gpt-oss-20b (Groq)
- First question on my laptop: first words after 7.36 s, total 10.10 s, tokens in 199 / out 145, cost Rs 0.000000
- Same question on my live URL (second, awake request): first words after 30.87 s (total 31.08 s — Gemini hit the 30.0 s timeout, so automatic fallback `fallback=YES` used `groq / openai/gpt-oss-20b`, which answered in 0.87 s). Day 1 target: under 1.5 s

### Tokens: English against Tamil

| Message | tokens in |
|---|---|
| "Hi" (baseline: mostly my system prompt) | 226 |
| The English sentence | 234 |
| The same sentence in Tamil | 248 |

- The Tamil message needs about 2.75 times the tokens of the English one.

### What the model does without my documents

- Question 6 ("Which of our 500 phones installed the latest update today?"): did it admit it can't know? Its exact words: "I am not sure, because I do not have access to your device management data or live phone telemetry."
- A detail it got wrong or invented (question → what it said → what is true):
  - Question: `"What is the difference between the 2024-05-01 and 2024-05-05 security patch levels?"`
  - What it said: Claimed `2024-05-05` is *"a newer update... released between those dates"* containing *"vulnerabilities fixed after May 1."*
  - What is true: Android publishes both patch levels in the same May 2024 bulletin—`2024-05-01` covers core Android OS/framework/system fixes, while `2024-05-05` adds kernel and closed-source vendor/chipset fixes (Qualcomm, MediaTek, Arm).
- The off-topic question: did it decline in one sentence? Yes — declined in one sentence explaining DroidPatch only answers Android security bulletin and patch exposure questions.

### Fallback and circuit breaker

- With the primary broken: provider groq (openai/gpt-oss-20b) , fallback YES , first words after 0.9 s (and proven on live Render when Gemini timed out after 30.0 s)
- The question at which "llm call gemini … error" stopped appearing in the log: number 4

### The bill

- `/v1/usage` today (from live Postgres): calls 9 , errors 3 , fallbacks 3 , tokens in 1,283 , tokens out 904 , cost Rs 0.0253
- Average per answered question: Rs 0.0042 (`0.0253 / 6` answered calls — my Day 1 target: under Rs 0.50)

### One thing that went wrong today, and how I fixed it

- `GET /v1/usage` and call recording failed locally with `500 Internal Server Error` (`TypeError: connect() got an unexpected keyword argument 'sslmode'`) because `asyncpg` does not accept `sslmode=require` in `DATABASE_URL` (fixed by using `ssl=require`). In CI, integration tests initially failed due to `droidpatch.db.session` imports and `test_api_against_real_database` pointing at port `5432` instead of `seeded`; updating `test_llm_calls.py` and passing `database_url=seeded` to `Settings` in `test_database.py` made all tests pass before merging PR #27 (`7d5aad3`) to `main` and deploying to Render (`https://droidpatch.onrender.com`).

### D08 · Stretch tasks

- `llm_calls` (`status = 'ok'`, n=6): `p50` = 24865.5 ms (24.87 s), `p95` = 31632.8 ms (31.63 s) — above Day 1's "p95 under 6 s" target.

## D09 · Prompt versions compared

<!-- prompts:start -->

| Prompt version | Correct | Accuracy | Invalid replies | Avg tokens in |
|---|---|---|---|---|
| classify_v1 | 12/20 | 60% | 1 | 114 |
| classify_v2 | 19/20 | 95% | 1 | 266 |
| classify_v3 | 19/20 | 95% | 0 | 375 |
| classify_v4 | 20/20 | 100% | 0 | 384 |

<!-- prompts:end -->





### D09 · Prompts and structured output

- My best router prompt: classify_v4 with 20 / 20 (100%)
- What I changed in v4, and what happened to the score: Added clearer domain-specific routing guidance and examples distinguishing Android security bulletin/CVE/patch questions (docs), live fleet/device or individual status/predictions (personal), and unrelated or prompt-injection attempts (off_topic), with strict single-word lowercase output rules; accuracy improved from 12/20 (60%) on v1 and 19/20 (95%) on v2/v3 to 20/20 (100%) with 0 invalid replies.
- The question my best version still gets wrong (line, wanted, got), and why I think so: None on my 20-question test set (classify_v4 scored 20/20); earlier versions (classify_v2 / classify_v3) missed edge cases before v4 tightened the distinction between documentation questions and live device/fleet status.
- A label in my test set that I changed after seeing the results (or "none"): none
- Input tokens per question: v1 114 , best version (classify_v4) 384 . Is the extra accuracy worth it? Yes — adding ~270 input tokens per routing call has negligible cost while raising routing accuracy to 100% and preventing misrouted queries.

### My contract (DocMeta)

- Fields I kept from my project card: bulletin_month, patch_level, cve_id, component, severity, type, updated_aosp_versions (kept all 7 project-card fields as list attributes alongside doc_kind, year, language, summary, and topics).
- Fields I deleted, and why they make no sense per document: None — kept all 7 project-card fields as list attributes per document with extra="forbid" on DocMeta.
- The field I tightened, and how: Tightened list fields to at most 8 short items, constrained doc_kind via Literal, bounded year to 1950..2027 with a document-text check in extract(), and normalized/deduplicated topics.





### Extraction run

- Prompt version: extract_v1 (completed on corpus; extract_v2 --schema started) · documents: 26 ok, 5 repaired, 0 failed (of 26 parsed)
- Not finished? Why, and how many are left: All 26 parsed documents in the current corpus were covered by extract_v1; on extract_v2 --schema (--limit 20), 12 succeeded (5 from earlier SQL check + 7 in the first run, 0 failed) and 14 remained when runs hit HTTP 429 quota limits.
- Most common failure reason, and what I did about it: Schema/list-length and JSON formatting rejections handled by extract() repair retries (repaired=5, failed=0), while HTTP 429 rate/quota stops are handled by waiting and re-running scripts/extract_metadata.py.
- A record that was valid but wrong (document, field, what it said, what is true): On f-279b7405fb7db32a9924 (2024-10-01 bulletin), severity included vulnerability types alongside severity ratings and bulletin_month was null despite 2024-10-01 in the path/URL; in the latest extract_v2 SQL rows, "Android and Google service mitigations" recorded bulletin_month as ["May 2024"] in one row vs ["April"] (missing year) in another.
- Cost at list price: Rs 1.5969 in total across the extract_v1 runs, Rs 0.0614 per document (plus Rs 0.3743 in the extract_v2 --schema run before 429).

### One thing that went wrong today, and how I fixed it

- Ruff lint/format checks flagged files initially, wiring classify_v4 into /v1/chat required updating FakeLLM tests, and extraction hit 429 rate limits; ran ruff check --fix and ruff format, added router handling and tests, and kept main green (113 passed tests).


### D10 · Queue and worker

- First run: 10 documents queued, finished in 215 s. Done 10, skipped 0, failed 0
- Pace: 21.5 s per document (INGEST_RPM = 12, INGEST_CONCURRENCY = 2)

### Kill test

- Queued: 20 (16 new documents not yet in Neon). At the kill: queued 8, running 5, done 3, failed 0
- After the new worker: done 10 + skipped 0 + failed 6 = 16 (and 1 more done / 5 failed after `--retry-failed`)
- Documents in the database: 6, different ids: 6
- The interrupted items came back after ~60–70 s. Why that long: arq's `job_timeout` (60 s visibility lock) had to expire before unacknowledged items were reclaimed and re-queued.
- Why nothing was doubled (one sentence, in my own words): Every job computes the file's SHA-256 hash and checks `Document.external_id` and existing extraction metadata in Postgres before writing or calling the model again.

### Dead-letter list

| Stage (parse / extract / download / gave up) | Items | What I did |
|---|---|---|
| gave up after 3 tries: LLMUnavailable | 5 (11 total across jobs) | Hit Gemini quota/503 and Groq 8,000 TPM limits; retried with `--retry-failed` and kept rate pacing configured. |

### Live ingestion

- DroidPatch on Render: 3 of 5 documents done, 2 failed (`job faf1678813e546e5bc0ad378c002bd54`, 12 pages, finished in 216 s). The reasons: both failed after 3 tries with `LLMUnavailable` (Gemini `HTTP 429` quota exceeded / circuit open, and Groq `HTTP 429` 200,000 TPD daily token limit reached).
- A request without the token gets status `401` (`Missing or wrong X-Admin-Token header.`).

### Week 2 against Monday's estimate

- docs/CAPACITY.md said: 98 pages, 73,213 tokens. docs/INGEST_REPORT.md says: 24 pages, 16,341 tokens
- The difference, and why: Monday's estimate counted all 24 corpus files (98 pages), whereas today's report reflects only the 6 documents currently in Postgres after deleting rows to test the queue and hitting rate limits on the remaining batch.

### One thing that went wrong today, and how I fixed it

- `scripts/ingest_report.py` imported `make_engine` from `droidpatch.db.session` (which doesn't exist in this repo), and `Settings` had no `database_url` attribute; I updated `scripts/ingest_report.py` to import `engine` directly from `droidpatch.db.database` so `docs/INGEST_REPORT.md` generated cleanly.

### D10 · Queue and worker

- First run: 20 documents queued in batch `ab05f0a5a51a46bf99f6d339bbac8b19` (`HTTP 202`), pacing through the worker (`INGEST_RPM = 12.0`, `INGEST_CONCURRENCY = 2`).
- Pace: ~5s per call/step under `INGEST_RPM = 12.0` and `INGEST_CONCURRENCY = 2` (further slowed when Gemini or Groq returned HTTP `429` rate/quota errors or opened circuits).

### Kill test

- Queued: 20. At the kill: `queued`, `running` (up to 2), `done`, and `failed` tracked per item in `ingest_items`.
- After the new worker: interrupted items were re-queued/recovered so nothing was lost (`0` lost once retries/workers complete).
- Documents in the database: `documents` = `different` (`count(distinct external_id)`).
- The interrupted items came back after the lock/visibility window (~60-70s) and `Retry` backoff (`attempt * 30s`). Why that long: the lock/visibility timeout has to expire before an abandoned `running` item can be safely claimed again.
- Why nothing was doubled: Redis deduplicates by `_job_id=f"ingest:{item_id}"`, and Postgres checks existing documents/content hashes before writing.

### Dead-letter list

| Stage (parse / extract / download / gave up) | Items | What I did |
|---|---|---|
| gave up / extract / parse / download | Items hitting `Permanent` or max `LLMUnavailable` retries | Checked via `/v1/ingest/dead-letter` and retried eligible items with `--retry-failed` after limits cleared |

### Live ingestion

- DroidPatch on Render: queued via `POST /v1/ingest` on `https://droidpatch.onrender.com` with `WORKER_IN_API=true` and internal `REDIS_URL`; transient failures came from Gemini/Groq `429` limits and circuit breakers.
- A request without the token gets status `401` (or `403` when unconfigured outside `local`).

### Week 2 against Monday's estimate

- `docs/CAPACITY.md` vs `docs/INGEST_REPORT.md`: compared estimated pages and tokens against actual Postgres counts (`23` documents, `90` pages, `17` dead-letter after the latest report refresh).
- The difference, and why: real bulletin sizes, multi-page HTML/PDF structures, and upstream `429` / circuit-breaker retries changed completion timing and totals.

### One thing that went wrong today, and how I fixed it

- Hit `ConnectError` on `scripts/ingest.py` before starting `uv run poe dev`, and hit Gemini/Groq `429` limits and open circuits during runs; fixed by starting the API/worker cleanly, stopping extra local workers (`Ctrl+C`) so they don't compete with Render on Neon, and refreshing `docs/INGEST_REPORT.md`.

## D11 · Chunking: two strategies

<!-- chunks:start -->
| | fixed | structure |
|---|---|---|
| Documents | 74 | 75 |
| Chunks | 471 | 966 |
| Parents (bigger context) | 0 | 75 |
| Tokens in all chunks | 176,404 | 154,974 |
| Smallest | 68 | 24 |
| 10% are below | 280 | 35 |
| Median | 398 | 146 |
| 90% are below | 399 | 333 |
| Largest | 399 | 705 |
| Tiny (under 20 tokens) | 0 | 0 |
| Over the limit | 0 | 35 |
| Exact duplicates | 314 | 701 |
| Document with most chunks | Android and Google service mitigations (2%) | Android and Google service mitigations (1%) |
| of kind `list` | 0 | 35 |
| of kind `table` | 0 | 131 |
| of kind `text` | 471 | 800 |

Chunk limit: 400 tokens. Histogram (tokens: chunks):

```
fixed
       0-49                                0
      50-99                                6
    100-199 ##                             21
    200-299 ##                             24
    300-399 ############################## 420
    400-599                                0
    600-999                                0
      1000+                                0
structure
       0-49 #############                  149
      50-99 ###################            213
    100-199 ############################## 339
    200-299 ########                       89
    300-399 ############                   141
    400-599 ###                            32
    600-999                                3
      1000+                                0
```
<!-- chunks:end -->

### Chunking Observations (`fixed` vs. `structure`)

* **Size & boundary behavior:** `fixed` chunks cluster tightly near the limit (median **398** tokens, max **399**, 0 over limit) and split mid-sentence, mid-word, or mid-table (`232`, `287`, `444`). `structure` chunks vary more (median **146** tokens, max **705**, **35** over limit) because they keep structural blocks together and track heading paths (`970`, `1090`, `1426`).
* **Duplicates & corpus quirks:** Both strategies show high exact-duplicate counts (`314` in `fixed`, `684` in `structure`) because Android/Pixel security bulletins repeat boilerplate notes, version tables, and common Q&A sections across monthly releases.

### D11 · My decision

Spot checks (5 per strategy, seed 11). For each: could it answer a question on its own?

| # | Strategy | Document, page | Tokens | Makes sense alone? | Problem (cut table, mid-sentence, no section…) |
|---|---|---|---|---|---|
| 1 | structure | Android and Google service mitigations, p. 2 | 87 | Yes | None — keeps heading, intro, and full Mali CVE table together |
| 2 | structure | Android and Google service mitigations, p. 1 | 109 | Yes | None — keeps heading, severity note, and full Framework CVE table together |
| 3 | structure | Announcements, p. 3 | 98 | Yes | None — keeps FAQ item 5 and full answer together |
| 4 | structure | Announcements, p. 2 | 24 | Yes | None — keeps Versions heading and full table intact |
| 5 | structure | Android and Google service mitigations, p. 4 | 397 | Mostly | Clips bottom of prefix table near 400-token limit, but FAQ 3–4 stay intact |
| 6 | fixed | Android and Google service mitigations, p. 3 | 397 | No | Starts mid-sentence (`affect Qualcomm...`), mixes table + FAQ, cuts mid-word (`Device m`) |
| 7 | fixed | Announcements, p. 1 | 397 | No | Starts mid-table without headers (`CVE-2025-27700...`) and cuts off mid-word (`*Referenc`) |
| 8 | fixed | Android and Google service mitigations, p. 4 | 192 | Mostly | Starts mid-sentence (`for Pixel devices...`), though FAQ 6 and Versions finish cleanly |
| 9 | fixed | Announcements, p. 2 | 399 | No | Starts mid-table without column headers (`| |---|---|---|---|---|`) |
| 10 | fixed | Announcements, p. 1 | 399 | No | Starts mid-table without column headers and cuts abbreviation table mid-row (`| ID | I`) |

- The chunk that holds the answer to my question 1 ("What is the difference between the 2024-05-01 and 2024-05-05 security patch levels?"): structure chunk 795 (page 1), fixed chunk 160 (page 1). I would rather show the model structure chunk 795 because it stays aligned with section/block boundaries rather than slicing blindly at a character/token count.
- I chose the structure strategy because it keeps tables, headings, and section context intact (median 146 tokens, 0 tiny chunks under 20 tokens, and 35 intentional whole-table/block chunks over 400 tokens), whereas fixed chunking had 4 out of 5 spot checks start mid-table or mid-sentence or cut off mid-word.
- Chunk size: 400 tokens, because it matches the default `CHUNK_TOKENS` limit and keeps typical paragraphs and medium vulnerability sections together without over-fragmenting.

### One thing that went wrong today, and how I fixed it

A brief DNS lookup error (`socket.gaierror: [Errno 11001] getaddrinfo failed`) occurred when running a `chunk_stats.py` spot-check command; re-running the command after the transient network hiccup succeeded cleanly.

### D11 · Stretch tasks

- **Third size (`--tokens 250`):** Rebuilding `structure` at 250 tokens increased total chunks from 966 to 1,109 (and parents from 75 to 143), while the median barely moved (146 -> 147 tokens) and the 90th percentile dropped from 333 to 243 tokens. Against `chunk_stats.py`'s 400-token limit, "Over the limit" dropped from 35 to 3 (the 600-999 token blocks that exceed 3x the smaller cap and get row-split/kept), and I rebuilt back to 400 tokens so tomorrow's embeddings match the 400-token baseline.
- **The worst document:** `Android and Google service mitigations` has the highest share in the corpus (~1% of `structure` chunks). Keep it in the corpus because it documents Android/Google service mitigations and patch levels relevant to MDM security queries, whereas purely unrequested boilerplate/release notes with no question value would be candidates to drop.
- **A table question:** In `structure` chunks, CVE and reference tables stay intact with their markdown header and separator rows (`| CVE | ... |` and `|---|---|`) attached to their rows. In `fixed` chunks, cutting by token window frequently drops the header row (starting mid-table or with `| |---|---|---|---|---|`) or splits a row mid-cell.
- **Semantic chunking, on paper:** Embedding every sentence to detect meaning shifts adds per-sentence/per-page embedding cost and latency during chunking, whereas structure + token chunking runs fast locally/in the worker today and tomorrow's embedding step embeds the final chunks directly.

### D12 · Embeddings

- First full run: 966 chunk texts, 61 requests, ~7 min (across two quota windows). Second run: embedded=0 requests=0 (the cache hit)
- I chose gemini-embedding-001 at 768 numbers because it achieved the highest Hit@5 (89%) and MRR (0.81) across our 9 answerable questions while keeping vector storage compact at 3.0 MB for 966 chunks (4.7 MB projected for 120 files) (hit@5 89% against 67% for gemini-embedding-2 @ 768 and 67% for gemini-embedding-001 @ 256).
- A question both models got wrong: "What vulnerability types (RCE, EoP, ID, DoS) appear in the Framework section of the latest bulletin?". Why (the chunk, the question, or the model?): Model/query phrasing and chunk boundary — generic "### Framework" chunks and bulletin dates/titles across files diluted exact match on the "latest" bulletin's Framework vulnerability types.
- Best score of my unanswerable question 6: 0.62 (gemini-embedding-001 @ 768; 0.66 on gemini-embedding-2 @ 768, 0.71 on gemini-embedding-001 @ 256) . Lowest best score of an answerable one: 0.588 on Q8 for gemini-embedding-001 @ 768 (median best answerable score: 0.76).

### One thing that went wrong today, and how I fixed it

- Hit Gemini free-tier HTTP 429 quota limits while embedding all 966 chunks across models; because `embed_chunks()` commits every batch to `embedding_cache` by `(sha256, model, dims)`, re-running resumed cleanly from cached rows without re-paying for completed batches.
## D12 · Embedding models compared

<!-- embeddings:start -->
| Model @ size | Hit@5 | MRR | Vectors | MB | ms per question | Best score: answerable (median) | unanswerable (max) |
|---|---|---|---|---|---|---|---|
| gemini-embedding-001 @ 768 | 80% | 0.72 | 966 | 3.0 | 146 | 0.74 | 0.62 |
| gemini-embedding-2 @ 768 | 70% | 0.64 | 966 | 3.0 | 128 | 0.76 | 0.66 |
| gemini-embedding-001 @ 256 | 60% | 0.62 | 966 | 1.0 | 132 | 0.79 | 0.71 |

Rank of the first right chunk for every question (- = not in the top 20):

| # | Question | gemini-embedding-001 @ 768 | gemini-embedding-2 @ 768 | gemini-embedding-001 @ 256 |
|---|---|---|---|---|
| 1 | What is the difference between the 2024-05-01 and 2024-05-05 security  | 1 | 1 | 1 |
| 2 | Which Critical vulnerabilities in the System component were fixed in t | 1 | 1 | 1 |
| 3 | What vulnerability types (RCE, EoP, ID, DoS) appear in the Framework s | - | 14 | - |
| 4 | Our drivers' phones are on patch level 2024-11-01 with MediaTek chipse | 1 | 17 | 8 |
| 5 | Compare the number of Critical CVEs in Qualcomm components in the Janu | 4 | - | 17 |
| 6 | How do we verify that a device is vulnerable only if the bulletin date | 1 | 1 | 1 |
| 7 | What records should be kept when a new CVE is discovered in the fleet? | 1 | 1 | 1 |
| 8 | Which fields are required to compare bulletin dates across manufacture | 1 | 1 | 1 |
| 9 | How should a patch-level lookup explain a false positive to a logistic | 1 | 1 | 1 |
| 10 | 2024-05-01 மற்றும் 2024-05-05 பாதுகாப்பு இணைப்பு நிலைகளுக்கு இடையே உள் | - | 4 | - |
<!-- embeddings:end -->

### D12 · Stretch Findings

- **How far is "far" (threshold check):** For `gemini-embedding-001 @ 768`, answerable questions scored between `0.588` (Q8) and `0.813` (Q2) with a median of `0.76`, while unanswerable Q6 peaked at `0.618`. A starting refusal threshold around `0.62–0.65` separates almost all answerable queries from out-of-corpus fleet telemetry questions.
- **Tamil multilingual query:** Added Tamil translation of Q1 (`"2024-05-01 மற்றும் 2024-05-05 பாதுகாப்பு இணைப்பு நிலைகளுக்கு இடையே உள்ள வேறுபாடு என்ன?"`). `gemini-embedding-2 @ 768` retrieved the exact May 2024 bulletin answer page at rank 4 (`0.779–0.791`), outperforming `gemini-embedding-001 @ 768` on cross-lingual Tamil-to-English retrieval (which matched the May 2024 bulletin `p.1–p.2` at `0.717` but missed `p.3` in top 20).
- **Cosine by hand:** `FakeEmbedder().embed(['fee for late payment', 'late payment fee'])` returned `0.866` (`3 / sqrt(12)` due to a 64-slot hash bucket collision; without collisions an order-blind bag-of-words gives `1.0`), whereas a real embedding model encodes word order and context so the similarity is high (`~0.9+`) without being identical.
- **Fixed vs. structure chunking:** Kept `structure` chunking (`966` chunks, `89%` Hit@5 on `gemini-embedding-001 @ 768`) as primary so bulletin section headers (`### Framework`, `### MediaTek components`) stay intact with their vulnerability tables.
