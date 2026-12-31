-- =============================================================================
-- Migration: admin data ingestion (docs/admin-ingestion.md)
-- Run on existing databases created before these tables existed:
--   psql -U postgres -d <db_name> -f scripts/migrate_add_ingestion.sql
-- scripts/init_db.sql carries the same statements for fresh databases.
-- =============================================================================

-- A named semester update. Its backup and baseline are taken once, when it opens.
CREATE TABLE IF NOT EXISTS ingestion_refreshes (
    id          SERIAL PRIMARY KEY,
    name        VARCHAR(100) NOT NULL UNIQUE,
    status      VARCHAR(10)  NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    backup_path TEXT,
    baseline    JSONB,
    opened_by   VARCHAR(255) NOT NULL,
    opened_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    closed_by   VARCHAR(255),
    closed_at   TIMESTAMPTZ
);

-- One source file a Maintainer sent for a Dataset; the file lives under INGESTION_DIR.
CREATE TABLE IF NOT EXISTS ingestion_uploads (
    id            SERIAL PRIMARY KEY,
    dataset       VARCHAR(50)  NOT NULL,
    upload_name   VARCHAR(50)  NOT NULL,
    original_name TEXT         NOT NULL,
    path          TEXT         NOT NULL,
    sha256        CHAR(64)     NOT NULL,
    size_bytes    BIGINT       NOT NULL,
    uploaded_by   VARCHAR(255) NOT NULL,
    uploaded_at   TIMESTAMPTZ  NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ingestion_uploads_dataset ON ingestion_uploads (dataset, upload_name, uploaded_at DESC);

-- One Preview, Apply, Backup or Restore, executed by core.ingestion.worker.
CREATE TABLE IF NOT EXISTS ingestion_jobs (
    id             SERIAL PRIMARY KEY,
    refresh_id     INTEGER REFERENCES ingestion_refreshes(id),
    dataset        VARCHAR(50),
    kind           VARCHAR(10)  NOT NULL CHECK (kind IN ('backup', 'preview', 'apply', 'restore')),
    status         VARCHAR(10)  NOT NULL DEFAULT 'queued'
                   CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'rejected')),
    preview_job_id INTEGER REFERENCES ingestion_jobs(id),
    upload_ids     INTEGER[]    NOT NULL DEFAULT '{}',
    params         JSONB        NOT NULL DEFAULT '{}',
    staged_sha256  CHAR(64),
    summary        JSONB,
    checks         JSONB,
    error          TEXT,
    requested_by   VARCHAR(255) NOT NULL,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    started_at     TIMESTAMPTZ,
    finished_at    TIMESTAMPTZ,
    wrote_at       TIMESTAMPTZ     -- set in the Apply's write transaction: its rows are live
);
-- At most one job is queued or running: a second insert fails with unique_violation.
CREATE UNIQUE INDEX IF NOT EXISTS idx_ingestion_jobs_one_active
    ON ingestion_jobs ((true)) WHERE status IN ('queued', 'running');
CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_dataset ON ingestion_jobs (dataset, kind, finished_at DESC);
-- One open Refresh at a time.
CREATE UNIQUE INDEX IF NOT EXISTS idx_ingestion_refreshes_one_open ON ingestion_refreshes ((true)) WHERE status = 'open';

-- Wizard state: one row per Dataset in a Refresh.
CREATE TABLE IF NOT EXISTS ingestion_steps (
    refresh_id  INTEGER      NOT NULL REFERENCES ingestion_refreshes(id),
    step        SMALLINT     NOT NULL,
    dataset     VARCHAR(50)  NOT NULL,
    state       VARCHAR(10)  NOT NULL DEFAULT 'pending'
                CHECK (state IN ('pending', 'previewed', 'applied', 'skipped', 'failed')),
    last_job_id INTEGER      REFERENCES ingestion_jobs(id),
    skip_reason TEXT,
    updated_by  VARCHAR(255),
    updated_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (refresh_id, dataset)
);

-- Append-only audit log of every ingestion action.
CREATE TABLE IF NOT EXISTS ingestion_events (
    id         BIGSERIAL PRIMARY KEY,
    at         TIMESTAMPTZ  NOT NULL DEFAULT now(),
    actor      VARCHAR(255) NOT NULL,
    refresh_id INTEGER      REFERENCES ingestion_refreshes(id),
    job_id     INTEGER      REFERENCES ingestion_jobs(id),
    kind       VARCHAR(30)  NOT NULL,
    detail     JSONB        NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_ingestion_events_refresh ON ingestion_events (refresh_id, at DESC);
