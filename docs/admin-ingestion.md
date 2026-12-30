# Admin data ingestion

**Maintainers refresh every dataset from the `/maintainer` page: upload or
fetch, preview, apply.** Nothing reaches a live table until a Maintainer has
seen its preview and pressed Apply, and the rows applied are exactly the rows
previewed.

## TL;DR

- **Who**: Maintainers only — the emails in `FEEDBACK_RECIPIENT_EMAILS`, checked on every request.
- **Two sections** on `/maintainer`: the **semester wizard** (checklist steps 0–7 in order) and **dataset cards** (one dataset, any time).
- **One engine**: each Dataset is a `parse → stage → write` module; the API, the wizard, the cards and `scripts/semester_refresh.py` all call it.
- **Jobs** run in a separate process, one at a time, and stream their log to the page.
- **Every action is audited**, every upload archived, and Maintainers are emailed on apply, failure and restore.

This page is the design. [semester-checklist.md](semester-checklist.md) is what each step does to the data.

---

## Vocabulary

Terms this design adds to [UBIQUITOUS_LANGUAGE.md](../UBIQUITOUS_LANGUAGE.md):

| Term | Definition | Aliases to avoid |
|---|---|---|
| **Dataset** | One ingestible source and the tables it writes: holidays, academic calendar, curriculum, timetable, venues, faculty, staff, scholars, documents, library | Source, feed, table |
| **Refresh** | A named, open-until-closed semester update (`Winter 2026-27`) holding one backup, one baseline and the state of every wizard step | Run, session, update |
| **Upload** | A source file a Maintainer sent for a Dataset, archived with its checksum | Attachment, input file |
| **Preview** | A job that parses a Dataset's source into staged rows and a summary, without touching live tables | Dry run, draft |
| **Apply** | A job that writes one Preview's staged rows to the live tables, then runs the Dataset's checks | Commit, publish, seed |
| **Job** | One Preview, Apply, Backup or Restore executed in a worker process | Task, run |

---

## The two sections

| | Semester wizard | Dataset cards |
|---|---|---|
| Unit | a Refresh | a Dataset |
| Order | steps 0–7, top to bottom | any card, any time |
| Backup | once, when the Refresh opens | before each Apply |
| Baseline for checks | counts when the Refresh opened | counts just before the Apply |
| Skipping | explicit, with a reason; the Refresh stays incomplete | — |
| Done when | every step is applied or skipped, and the Refresh is closed | the Apply's checks pass |

Wizard steps group Datasets; a step is complete when each of its Datasets is applied or skipped.

| Step | Datasets | Source |
|---|---|---|
| 0 | — | Backup + baseline, taken when the Refresh opens |
| 1 | holidays, academic calendar | academic-calendar page and the holiday circular linked in its footer (fetched); a holiday CSV or circular PDF (optional Upload) for a scanned circular |
| 2 | curriculum, timetable | Core & Electives workbook; lecture and lab workbooks (Uploads) |
| 3 | venues | room capacity CSV (Upload) |
| 4 | faculty, staff, scholars | university website (fetched) |
| 5 | documents | intranet listing in `config/document_collections.yaml` (fetched) |
| 6 | library | catalogue CSV (Upload) |
| 7 | — | Close: final checks across every Dataset, the summary email |

A Dataset may require another to be applied first in the same Refresh:
**timetable requires curriculum**, because the timetable parse reads `curriculum.json`.

---

## Engine

### Dataset interface

```python
class Dataset:
    key: str                    # "holidays"
    tables: list[str]           # tables Apply writes
    mode: str                   # "replace" (TRUNCATE + insert) or "upsert"
    uploads: list[UploadSpec]   # name, allowed extensions, max size, optional; empty for fetched sources
    requires: list[str]         # Dataset keys that must be applied first

    def parse(self, inputs) -> Staged: ...              # reads Uploads or fetches; returns rows per table
    def summarise(self, staged, conn) -> dict: ...      # preview: counts, added / removed keys vs live
    def write(self, staged, conn) -> None: ...          # one transaction
    def checks(self, conn, baseline) -> list[Check]: ...  # fixed rules, run after write
```

Each `scripts/seed_*.py` splits into `parse` and `write` inside its Dataset
module and keeps a `main()` that calls both, so the scripts still run on
their own.

### Preview → Apply

1. **Preview** runs `parse`, writes the staged rows to `staged.jsonl.gz` in the job folder, records its sha256, and stores `summarise()` as the job's summary.
2. The Maintainer reads the summary and presses **Apply** or **Reject**.
3. **Apply** reads that file, refuses it if its sha256 differs from the Preview's, writes it in one transaction, then runs `checks`. The same transaction sets the job's `wrote_at`, so `wrote_at` marks exactly the Applies whose rows went live, whatever their checks said.

An Apply is refused when another Apply's rows went live in any of its tables
since the Preview ran: its summary describes tables that have since changed.

**A Refresh is ready only once its backup and baseline are recorded.** Until
then Preview, Apply, Skip and Close are refused. A failed backup is queued
again with `POST /refreshes/{id}/backup`. A step is skipped only while no job
of its Dataset is queued or running, and a Refresh closes only with no job
running; the step row is locked for each decision, so a skip and a queued
Apply never interleave.

### What each Preview shows

| Dataset | Summary |
|---|---|
| holidays | every Holiday (date, weekday, name); dates outside one calendar year flagged |
| academic calendar | Academic Events per semester, with first and last date; rows without a date flagged |
| curriculum | Course count per Program and Semester |
| timetable | Slot count per Program; Venues new to `venues`; Faculty Short Names that resolve to no Faculty, shown as a warning that does not block Apply |
| venues | added, changed (capacity, type, Booking POC) and unchanged Venue IDs |
| faculty / staff / scholars | count before → after; names added; names removed |
| documents | new, changed (checksum) and unchanged Documents; Chunk count; which become `is_latest` |
| library | new accessions; changed accessions; header check |

### Checks after Apply

| Dataset | Rule |
|---|---|
| holidays | row count equals the staged count; an upcoming Holiday exists |
| academic calendar | an Academic Event starts on or after today |
| timetable | `timetables` is not empty; `venues` did not shrink |
| venues, documents, library | row count did not shrink |
| faculty, staff, scholars | row count ≥ 90 % of the baseline |

A failed check marks the Apply failed, emails Maintainers, and offers
**Restore** for that Apply. Restore empties and refills every table the Apply
wrote in one transaction, from the backup the Apply took first, so foreign keys
between those tables hold.

**Restore puts back the whole table as it was backed up.** This also removes
rows a later Apply wrote to that table; the Restore confirmation names those
later Applies, and the Restore sets their steps back to `pending` so the
Refresh cannot close on rows that are gone.

---

## Execution

- **Job thread**: the API inserts a job row and runs it on a background thread, so the request returns at once and chat keeps answering on the single uvicorn worker. The job's `job.log` holds only the lines logged on its own thread. The shell runner runs the same jobs inline.
- **One job at a time**: a unique partial index on `ingestion_jobs` admits one row with status `queued` or `running`; a second request gets HTTP 409. A second unique partial index admits one open Refresh.
- **Live log**: the worker appends to `job.log`; the page polls `GET /jobs/{id}/log?offset=n` every 2 s.
- **Interrupted jobs**: a job thread dies with its process. On API startup, before any job runs, every job still `queued` or `running` is marked `failed`, and so is its step. An interrupted Apply whose `wrote_at` is set says so in its error, and offers Restore.
- **Status changes**: a worker starts a job only if it is still `queued`, and records a result only if it is still `running`, so startup recovery's verdict stands.
- **Fresh answers**: tools read the database on every call; an Apply is visible to the next question without a restart.

---

## Storage

`INGESTION_DIR` (default `var/ingestion/`, gitignored) holds everything, on a
**persistent volume** so it survives a redeploy:

```
var/ingestion/
├── uploads/<upload_id>/<original filename>
├── refreshes/<refresh_id>/backup.dump        # pg_dump -Fc, restorable per table
└── jobs/<job_id>/{job.log, staged.jsonl.gz, backup.dump}
```

- **Upload names** are kept for display only; the path uses the Upload's id.
- **Permissions**: `0700`. Backups and staged rows hold personal contact data.
- **Active input**: a Dataset's newest Upload, unless the Maintainer picks an earlier one.

### Tables

```sql
ingestion_refreshes (id, name UNIQUE, status open|closed, backup_path, baseline JSONB,
                     opened_by, opened_at, closed_by, closed_at)
ingestion_uploads   (id, dataset, original_name, path, sha256, size_bytes, uploaded_by, uploaded_at)
ingestion_jobs      (id, refresh_id NULL, dataset NULL, kind preview|apply|backup|restore,
                     status queued|running|succeeded|failed|rejected, preview_job_id NULL,
                     upload_ids INT[], staged_sha256, summary JSONB, checks JSONB, error,
                     requested_by, created_at, started_at, finished_at)
ingestion_steps     (refresh_id, step, dataset, state pending|previewed|applied|skipped|failed,
                     last_job_id, skip_reason, updated_by, updated_at,
                     PRIMARY KEY (refresh_id, dataset))
ingestion_events    (id, at, actor, refresh_id NULL, job_id NULL, kind, detail JSONB)  -- append-only audit log
```

The migration is `scripts/migrate_add_ingestion.sql`, and `scripts/init_db.sql`
carries the same tables.

---

## API

Every route is under `/api/admin/ingestion`, takes the Credential as
`Authorization: Bearer <credential>`, and answers 403 to anyone not on the
Maintainer list.

| Method | Route | Does |
|---|---|---|
| GET | `/datasets` | Datasets, their Upload specs, last Apply |
| GET | `/datasets/{key}/uploads` | a Dataset's Uploads, newest first |
| POST | `/uploads` | multipart `dataset`, `upload_name`, `file` → Upload |
| GET | `/refreshes` · `/refreshes/{id}` | Refreshes; one Refresh with its steps |
| POST | `/refreshes` | `{name}` → opens a Refresh and queues its backup job |
| POST | `/refreshes/{id}/datasets/{key}/preview` | `{upload_ids?}` → Preview job |
| POST | `/refreshes/{id}/datasets/{key}/skip` | `{reason}` |
| POST | `/refreshes/{id}/backup` | queue the backup again, when it failed |
| POST | `/refreshes/{id}/close` | final checks, summary email; refused while a step is pending or a job is running |
| POST | `/datasets/{key}/preview` | Preview outside any Refresh (dataset cards) |
| POST | `/jobs/{id}/apply` · `/jobs/{id}/reject` | act on a Preview |
| GET | `/jobs/{id}/restore` | what Restore would undo: the tables, and later Applies whose rows it removes |
| POST | `/jobs/{id}/restore` | Restore job: the Apply's tables, from the backup it took first |
| GET | `/jobs?dataset=` · `/jobs/{id}` · `/jobs/{id}/log?offset=n` | recent jobs; status, summary, checks; log tail |
| GET | `/events?refresh_id=` | audit log |

---

## Email

`core/email_service.send_ingestion_email_async(event)` sends to
`FEEDBACK_RECIPIENT_EMAILS` on:

- **Apply succeeded**: Dataset, who, counts before → after.
- **Apply or check failed**: Dataset, the failed rule, the Restore link.
- **Restore finished**, and **Refresh closed** (a per-Dataset summary).

---

## Deployment requirements

- **`postgresql-client`** in the image, for `pg_dump` and `pg_restore`.
- **`config/`, `parsers/`, `connectors/`** copied into the image; `seed_documents` imports all three.
- **A persistent volume** mounted at `INGESTION_DIR`.
- **Upload limit**: 50 MB per file; extensions checked against the Dataset's Upload spec.

---

## Delivery

| PR | Scope |
|---|---|
| 1 | Engine: Dataset interface, tables + migration, worker and job lock, backup and baseline, Maintainer-gated API, audit events, email |
| 2 | Wizard section on `/maintainer` + **holidays** and **academic calendar** Datasets, end to end |
| 3 | **curriculum**, **timetable**, **venues** |
| 4 | **faculty**, **staff**, **scholars**, with added/removed names |
| 5 | **documents**, **library**; Restore in the UI |
| 6 | Dataset cards section, reusing the Datasets above |

`scripts/semester_refresh.py` runs the same Datasets from a shell, through the
same engine, for a Refresh without the UI.
