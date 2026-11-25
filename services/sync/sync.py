#!/usr/bin/env python3
"""Keep the Postgres database in sync with the Pure research-output API.

One run does, in order:

  1. Make sure the database exists (CREATE DATABASE if it does not).
  2. Take a Postgres advisory lock so two runs never overlap.
  3. Create any missing tables.
  4. If `documents` is empty (or a previous full load was interrupted): full load
     of every research output, resumable from a stored offset.
     Otherwise: incremental load of outputs modified since the last run.
  5. Backfill embeddings for documents that have none (new, changed, or
     left over from an interrupted run) via the embeddings service.

Run modes:
  python sync.py                      one run, then exit (Kubernetes CronJob)
  python sync.py --schedule "0 3 * * *" --run-now
                                      stay running and repeat on a cron schedule
                                      (docker compose)
  python sync.py --import-ndjson pure_publications.ndjson --watermark 2026-11-24T10:48:00+01:00
                                      one-off: load an existing export, then embed

Configuration is by environment variable; see the CONFIG block below.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import psycopg
import requests
from pgvector.psycopg import register_vector
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

import pure_client as pure

# ------------------------------------------------------------------- CONFIG
PURE_URL = os.environ.get("PURE_URL", "https://pure.eur.nl/ws/api").rstrip("/")
PURE_API_KEY = os.environ.get("PURE_API_KEY", "")
POSTGRES_DSN = os.environ.get("POSTGRES_DSN", "")
EMBEDDING_SERVICE_URL = os.environ.get("EMBEDDING_SERVICE_URL", "http://embeddings:8080").rstrip("/")

PAGE_SIZE = int(os.environ.get("SYNC_PAGE_SIZE", "1000"))              # Pure allows max 1000
OVERLAP_MINUTES = int(os.environ.get("SYNC_OVERLAP_MINUTES", "60"))    # re-read this much before the watermark
EMBED_BATCH = int(os.environ.get("SYNC_EMBED_BATCH", "32"))
EMBED_MAX_PER_RUN = int(os.environ.get("SYNC_EMBED_MAX_PER_RUN", "0"))  # 0 = no limit
EMBED_TIMEOUT = int(os.environ.get("SYNC_EMBED_TIMEOUT", "300"))        # seconds per embeddings request
# Cut very long texts before embedding so one huge abstract cannot monopolise a CPU embeddings
# pod that also serves live search queries. 0 = no limit (fine on a GPU).
EMBED_MAX_CHARS = int(os.environ.get("SYNC_EMBED_MAX_CHARS", "8000"))
# First incremental run against a database that already has data but no watermark
# (e.g. loaded earlier with build_postgres.py): look back this far.
INITIAL_LOOKBACK_DAYS = int(os.environ.get("SYNC_INITIAL_LOOKBACK_DAYS", "30"))

MAINTENANCE_WORK_MEM = os.environ.get("SYNC_MAINTENANCE_WORK_MEM", "1GB")  # HNSW build; default 64MB crawls

LOCK_KEY = 727_274_001  # arbitrary, fixed advisory-lock id for this job

log = logging.getLogger("sync")


# --------------------------------------------------------------- database
def ensure_database(dsn: str) -> None:
    """Create the target database if it does not exist yet."""
    params = conninfo_to_dict(dsn)
    dbname = params.get("dbname")
    if not dbname:
        return
    try:
        psycopg.connect(dsn, connect_timeout=15).close()
        return
    except psycopg.OperationalError as e:
        if "does not exist" not in str(e):
            raise
    log.info("Database %r does not exist, creating it", dbname)
    admin = make_conninfo(dsn, dbname="postgres")
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))


def ensure_schema(conn: psycopg.Connection) -> None:
    """Same tables as data/build_postgres.py (all IF NOT EXISTS) plus sync_state."""
    with conn.cursor() as cur:
        cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")
        cur.execute("""
        CREATE TABLE IF NOT EXISTS documents (
            id TEXT PRIMARY KEY,
            issued TEXT,
            title TEXT,
            language TEXT,
            type TEXT,
            doi TEXT,
            abstract TEXT,
            search_vector tsvector GENERATED ALWAYS AS (
                setweight(to_tsvector('english', coalesce(title, '')), 'A') ||
                setweight(to_tsvector('english', coalesce(abstract, '')), 'B')
            ) STORED
        );""")
        cur.execute("CREATE INDEX IF NOT EXISTS documents_search_idx ON documents USING GIN (search_vector);")
        cur.execute("""
        CREATE TABLE IF NOT EXISTS authors (
            uuid TEXT PRIMARY KEY, name TEXT, faculty_name TEXT, orcid TEXT
        );""")
        cur.execute("CREATE TABLE IF NOT EXISTS document_authors (document_id TEXT, author_uuid TEXT);")
        cur.execute("CREATE INDEX IF NOT EXISTS document_authors_doc_idx ON document_authors (document_id);")
        cur.execute("CREATE TABLE IF NOT EXISTS sync_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);")
    conn.commit()


def ensure_embeddings_table(conn: psycopg.Connection, dim: int) -> None:
    with conn.cursor() as cur:
        cur.execute(sql.SQL(
            "CREATE TABLE IF NOT EXISTS document_embeddings (document_id TEXT, embedding vector({}))"
        ).format(sql.Literal(dim)))
        # Needed for ON CONFLICT and fast "which documents lack an embedding" lookups.
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS document_embeddings_doc_uidx "
                    "ON document_embeddings (document_id);")
    conn.commit()


def get_state(conn: psycopg.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM sync_state WHERE key = %s", (key,)).fetchone()
    return row[0] if row else None


def set_state(conn: psycopg.Connection, key: str, value: str) -> None:
    conn.execute("""INSERT INTO sync_state (key, value) VALUES (%s, %s)
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (key, value))


# ------------------------------------------------------------------ ingest
def parse_ts(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def author_rows(doc_id: str, record: Dict[str, Any]):
    """Yield (uuid, name, faculty_name, orcid) per distinct author of a record."""
    seen = set()
    for a in record.get("author", []):
        aff = a.get("affiliation")
        faculty = (aff[0].get("faculty_name") or "Unknown") if aff else "External"
        # Deterministic fallback id so re-syncing a record does not mint new authors.
        a_uuid = a.get("uuid") or str(uuid.uuid5(uuid.NAMESPACE_URL, f"{doc_id}:{a.get('name')}"))
        if a_uuid in seen:
            continue
        seen.add(a_uuid)
        yield a_uuid, a.get("name"), faculty, a.get("orcid")


def ingest(conn: psycopg.Connection, items: List[Dict[str, Any]], persons, orgs) -> int:
    """Transform one batch of raw Pure items and upsert it. Returns documents written."""
    return upsert_records(conn, [r for r in (pure.transform(it, persons, orgs) for it in items) if r])


def upsert_records(conn: psycopg.Connection, records: List[Dict[str, Any]]) -> int:
    """Upsert already-transformed records (the DATA_FORMAT.md schema). Returns documents written."""
    # A record can appear twice in one batch (Pure paging shifts while the data changes); last wins.
    records = list({r["id"]: r for r in records}.values())
    if not records:
        return 0
    ids = [r["id"] for r in records]

    with conn.cursor() as cur:
        # Documents whose embedded text changed need a fresh embedding.
        cur.execute("SELECT id, title, abstract FROM documents WHERE id = ANY(%s)", (ids,))
        old = {row[0]: (row[1], row[2]) for row in cur.fetchall()}
        stale = [r["id"] for r in records
                 if r["id"] in old and old[r["id"]] != (r["title"], r.get("abstract"))]
        if stale and table_exists(conn, "document_embeddings"):
            cur.execute("DELETE FROM document_embeddings WHERE document_id = ANY(%s)", (stale,))

        cur.executemany("""
            INSERT INTO documents (id, issued, title, language, type, doi, abstract)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                issued = EXCLUDED.issued, title = EXCLUDED.title, language = EXCLUDED.language,
                type = EXCLUDED.type, doi = EXCLUDED.doi, abstract = EXCLUDED.abstract
        """, [(r["id"], r.get("issued"), r["title"], r.get("language"), r.get("type"),
               r.get("doi"), r.get("abstract")) for r in records])

        authors: Dict[str, tuple] = {}
        links = []
        for r in records:
            for a_uuid, name, faculty, orcid in author_rows(r["id"], r):
                prev = authors.get(a_uuid)
                authors[a_uuid] = (a_uuid, name, faculty, orcid or (prev[3] if prev else None))
                links.append((r["id"], a_uuid))
        cur.executemany("""
            INSERT INTO authors (uuid, name, faculty_name, orcid) VALUES (%s, %s, %s, %s)
            ON CONFLICT (uuid) DO UPDATE SET
                orcid = COALESCE(authors.orcid, EXCLUDED.orcid),
                -- a real faculty replaces a stale/'External' one; 'External' never overwrites a real one
                faculty_name = CASE WHEN EXCLUDED.faculty_name <> 'External'
                                    THEN EXCLUDED.faculty_name ELSE authors.faculty_name END
        """, list(authors.values()))
        # Replace (not append) so a re-synced record never gets duplicate author links.
        cur.execute("DELETE FROM document_authors WHERE document_id = ANY(%s)", (ids,))
        cur.executemany("INSERT INTO document_authors (document_id, author_uuid) VALUES (%s, %s)", links)
    return len(records)


def table_exists(conn: psycopg.Connection, name: str) -> bool:
    return conn.execute("SELECT to_regclass(%s) IS NOT NULL", (name,)).fetchone()[0]


def newest_modified() -> Optional[datetime]:
    d = pure.api_get(PURE_URL, PURE_API_KEY, "/research-outputs", {"size": 1, "order": "-modified"})
    items = d.get("items") or []
    return parse_ts(items[0].get("modifiedDate")) if items else None


def full_load(conn: psycopg.Connection, persons, orgs) -> None:
    """Load every research output, committing per page; resumable via sync_state."""
    offset = int(get_state(conn, "bootstrap_offset") or 0)
    if offset == 0:
        newest = newest_modified()
        set_state(conn, "bootstrap_watermark", (newest or datetime.now(timezone.utc)).isoformat())
        conn.commit()
    log.info("Full load starting at offset %d", offset)
    total = 0
    while True:
        # order=created is append-only, so offsets stay stable while the load runs
        page = pure.api_get(PURE_URL, PURE_API_KEY, "/research-outputs",
                            {"size": PAGE_SIZE, "offset": offset, "order": "created"})
        items = page.get("items") or []
        if not items:
            break
        total += ingest(conn, items, persons, orgs)
        offset += len(items)
        set_state(conn, "bootstrap_offset", str(offset))
        conn.commit()
        log.info("  full load: %d / %s", offset, page.get("count", "?"))
        if page.get("count") is not None and offset >= page["count"]:
            break
    wm = parse_ts(get_state(conn, "bootstrap_watermark")) or datetime.now(timezone.utc)
    set_state(conn, "watermark", (wm - timedelta(minutes=OVERLAP_MINUTES)).isoformat())
    set_state(conn, "bootstrap_complete", "1")
    conn.commit()
    log.info("Full load complete (%d documents written this run)", total)


def incremental_load(conn: psycopg.Connection, persons, orgs, since: datetime) -> None:
    """Fetch outputs modified since `since`, newest first, stopping at the first older one."""
    log.info("Incremental load since %s", since.isoformat())
    offset, written, newest_seen = 0, 0, None
    done = False
    while not done:
        page = pure.api_get(PURE_URL, PURE_API_KEY, "/research-outputs",
                            {"size": min(PAGE_SIZE, 200), "offset": offset, "order": "-modified"})
        items = page.get("items") or []
        if not items:
            break
        fresh = []
        for it in items:
            mod = parse_ts(it.get("modifiedDate"))
            if mod is not None and mod < since:
                done = True
                break
            if mod is not None and (newest_seen is None or mod > newest_seen):
                newest_seen = mod
            fresh.append(it)
        written += ingest(conn, fresh, persons, orgs)
        conn.commit()
        offset += len(items)
        if page.get("count") is not None and offset >= page["count"]:
            break
    if newest_seen:
        # never move the watermark backwards
        new_wm = max(newest_seen - timedelta(minutes=OVERLAP_MINUTES), since)
        set_state(conn, "watermark", new_wm.isoformat())
        conn.commit()
    log.info("Incremental load done: %d documents added/updated", written)


def import_ndjson(conn: psycopg.Connection, path: str, watermark: datetime) -> None:
    """Load a pure_export.py NDJSON file, then record `watermark` so later syncs are incremental.

    `watermark` should be a little BEFORE the export started: records modified while the
    export was running may have been missed, and the next incremental run will pick them up.
    """
    import json
    log.info("Importing %s", path)
    batch: List[Dict[str, Any]] = []
    total = bad = 0

    def flush():
        nonlocal total
        total += upsert_records(conn, batch)
        conn.commit()
        batch.clear()
        if total % 10_000 < 1000:
            log.info("  imported %d records", total)

    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                if not rec.get("id") or not rec.get("title"):
                    raise ValueError("missing id/title")
            except ValueError as e:
                bad += 1
                log.warning("  skipping line %d: %s", n, e)
                continue
            batch.append(rec)
            if len(batch) >= 1000:
                flush()
    if batch:
        flush()
    set_state(conn, "watermark", watermark.isoformat())
    set_state(conn, "bootstrap_offset", str(total))
    set_state(conn, "bootstrap_complete", "1")
    conn.commit()
    log.info("Import done: %d records (%d skipped). Watermark set to %s", total, bad, watermark.isoformat())


# -------------------------------------------------------------- embeddings
def embed_batch(texts: List[str]) -> tuple[List[List[float]], int]:
    """Embed via the embeddings service. Retries connection errors and 5xx, but NOT timeouts:
    the server keeps computing an abandoned request, so a retry would only add load."""
    last = None
    for attempt in range(1, 4):
        try:
            r = requests.post(f"{EMBEDDING_SERVICE_URL}/embed_batch", json={"texts": texts}, timeout=EMBED_TIMEOUT)
            if r.status_code >= 500:
                raise requests.ConnectionError(f"HTTP {r.status_code}")
            r.raise_for_status()
            d = r.json()
            return d["embeddings"], d["embedding_dim"]
        except requests.Timeout as e:
            raise RuntimeError(f"embedding service timed out after {EMBED_TIMEOUT}s "
                               f"(batch of {len(texts)}); lower SYNC_EMBED_BATCH or SYNC_EMBED_MAX_CHARS") from e
        except requests.ConnectionError as e:
            last = e
            time.sleep(min(2 ** attempt, 30))
    raise RuntimeError(f"embedding service failed: {last}")


def build_hnsw_index(conn: psycopg.Connection) -> None:
    stmt = ("CREATE INDEX IF NOT EXISTS document_embedding_idx "
            "ON document_embeddings USING hnsw (embedding vector_cosine_ops)")
    conn.execute(sql.SQL("SET maintenance_work_mem = {}").format(sql.Literal(MAINTENANCE_WORK_MEM)))
    try:
        conn.execute(stmt)
    except (psycopg.errors.DiskFull, psycopg.errors.ConfigurationLimitExceeded) as e:
        # Parallel index builds need shared memory; small containers (/dev/shm = 64MB) lack it.
        log.warning("Parallel HNSW build failed (%s); retrying without parallel workers", str(e).splitlines()[0])
        conn.rollback()
        conn.execute(sql.SQL("SET maintenance_work_mem = {}").format(sql.Literal(MAINTENANCE_WORK_MEM)))
        conn.execute("SET max_parallel_maintenance_workers = 0")
        conn.execute(stmt)
    conn.commit()


def backfill_embeddings(conn: psycopg.Connection) -> None:
    _, dim = embed_batch(["warmup"])
    ensure_embeddings_table(conn, dim)
    register_vector(conn)
    from pgvector import Vector

    done = 0
    while True:
        limit = EMBED_BATCH
        if EMBED_MAX_PER_RUN:
            limit = min(limit, EMBED_MAX_PER_RUN - done)
            if limit <= 0:
                log.info("Reached SYNC_EMBED_MAX_PER_RUN=%d; the rest continues next run", EMBED_MAX_PER_RUN)
                return
        rows = conn.execute("""
            SELECT d.id, CASE WHEN %s > 0 THEN left(COALESCE(d.title, '') || ' ' || COALESCE(d.abstract, ''), %s)
                              ELSE COALESCE(d.title, '') || ' ' || COALESCE(d.abstract, '') END
            FROM documents d
            WHERE NOT EXISTS (SELECT 1 FROM document_embeddings e WHERE e.document_id = d.id)
            LIMIT %s
        """, (EMBED_MAX_CHARS, EMBED_MAX_CHARS, limit)).fetchall()
        if not rows:
            break
        vectors, _ = embed_batch([r[1] for r in rows])
        conn.cursor().executemany(
            "INSERT INTO document_embeddings (document_id, embedding) VALUES (%s, %s) "
            "ON CONFLICT (document_id) DO NOTHING",
            [(r[0], Vector(v)) for r, v in zip(rows, vectors)])
        conn.commit()
        done += len(rows)
        if done % (EMBED_BATCH * 20) < EMBED_BATCH:
            log.info("  embedded %d documents", done)
    # Built after the bulk of the inserts: much faster than maintaining it row by row
    # during a full load. No-op when it already exists.
    build_hnsw_index(conn)
    log.info("Embeddings up to date (%d new this run)", done)


# -------------------------------------------------------------------- run
def run_once(force_full: bool, skip_embed: bool, since_override: Optional[str]) -> int:
    if not PURE_API_KEY:
        log.error("PURE_API_KEY is not set")
        return 2
    if not POSTGRES_DSN:
        log.error("POSTGRES_DSN is not set")
        return 2

    ensure_database(POSTGRES_DSN)
    with psycopg.connect(POSTGRES_DSN) as conn:
        if not conn.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,)).fetchone()[0]:
            log.info("Another sync is already running; exiting")
            return 0
        conn.commit()
        try:
            ensure_schema(conn)
            empty = conn.execute("SELECT NOT EXISTS (SELECT 1 FROM documents)").fetchone()[0]
            interrupted = (get_state(conn, "bootstrap_offset") is not None
                           and get_state(conn, "bootstrap_complete") is None)
            conn.commit()

            log.info("Loading Pure organisations and persons")
            orgs = pure.load_organizations(PURE_URL, PURE_API_KEY)
            persons = pure.load_persons(PURE_URL, PURE_API_KEY)

            if force_full or empty or interrupted:
                if force_full or (empty and not interrupted):
                    # Start from scratch; a stale offset from an earlier completed load
                    # (documents emptied since) must not make us skip everything.
                    set_state(conn, "bootstrap_offset", "0")
                    conn.execute("DELETE FROM sync_state WHERE key = 'bootstrap_complete'")
                    conn.commit()
                full_load(conn, persons, orgs)
            else:
                since = parse_ts(since_override) or parse_ts(get_state(conn, "watermark"))
                if since is None:
                    since = datetime.now(timezone.utc) - timedelta(days=INITIAL_LOOKBACK_DAYS)
                    log.warning("No watermark yet; looking back %d days (set --since or "
                                "SYNC_INITIAL_LOOKBACK_DAYS to change)", INITIAL_LOOKBACK_DAYS)
                incremental_load(conn, persons, orgs, since)

            if not skip_embed:
                backfill_embeddings(conn)
        finally:
            conn.rollback()  # a failed statement leaves the transaction aborted; unlock needs a clean one
            conn.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
            conn.commit()
    return 0


def run_import(path: str, watermark: str, skip_embed: bool) -> int:
    """Load an NDJSON export (no Pure API access needed), then embed."""
    wm = parse_ts(watermark)
    if wm is None:
        log.error("--watermark must be an ISO timestamp, e.g. 2026-11-24T10:48:00+01:00")
        return 2
    if not POSTGRES_DSN:
        log.error("POSTGRES_DSN is not set")
        return 2
    ensure_database(POSTGRES_DSN)
    with psycopg.connect(POSTGRES_DSN) as conn:
        if not conn.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,)).fetchone()[0]:
            log.info("Another sync is already running; exiting")
            return 0
        conn.commit()
        try:
            ensure_schema(conn)
            import_ndjson(conn, path, wm)
            if not skip_embed:
                backfill_embeddings(conn)
        finally:
            conn.rollback()  # a failed statement leaves the transaction aborted; unlock needs a clean one
            conn.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
            conn.commit()
    return 0


def run_embed_only() -> int:
    """Just the embedding backfill (resumable); needs only Postgres and the embeddings service."""
    if not POSTGRES_DSN:
        log.error("POSTGRES_DSN is not set")
        return 2
    with psycopg.connect(POSTGRES_DSN) as conn:
        if not conn.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,)).fetchone()[0]:
            log.info("Another sync is already running; exiting")
            return 0
        conn.commit()
        try:
            backfill_embeddings(conn)
        finally:
            conn.rollback()  # a failed statement leaves the transaction aborted; unlock needs a clean one
            conn.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
            conn.commit()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--schedule", help='cron expression, e.g. "0 3 * * *"; omit for a single run')
    ap.add_argument("--run-now", action="store_true", help="with --schedule: also run once at startup")
    ap.add_argument("--force-full", action="store_true", help="redo the full load even if documents exist")
    ap.add_argument("--no-embed", action="store_true", help="skip the embedding backfill")
    ap.add_argument("--import-ndjson", metavar="FILE",
                    help="load a pure_export.py NDJSON file instead of calling the Pure API (needs --watermark)")
    ap.add_argument("--watermark", help="with --import-ndjson: ISO time shortly BEFORE the export started")
    ap.add_argument("--embed-only", action="store_true", help="only run the embedding backfill")
    ap.add_argument("--since", help="incremental load: ISO timestamp to start from (overrides stored watermark)")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.embed_only:
        return run_embed_only()

    if args.import_ndjson:
        if not args.watermark:
            ap.error("--import-ndjson requires --watermark")
        return run_import(args.import_ndjson, args.watermark, args.no_embed)

    if not args.schedule:
        return run_once(args.force_full, args.no_embed, args.since)

    from croniter import croniter
    if args.run_now:
        _safe_run(args)
    while True:
        now = datetime.now(timezone.utc)
        nxt = croniter(args.schedule, now).get_next(datetime)
        log.info("Next sync at %s", nxt.isoformat())
        time.sleep(max((nxt - datetime.now(timezone.utc)).total_seconds(), 1))
        _safe_run(args)


def _safe_run(args) -> None:
    try:
        run_once(False, args.no_embed, None)
    except Exception:
        log.exception("Sync run failed; will retry on the next schedule")


if __name__ == "__main__":
    sys.exit(main())
