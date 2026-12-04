"""PostgreSQL storage for scraped geopolitical news articles.

Beginner note — what is a "connection pool"?
    Opening a new database connection is relatively slow (network handshake,
    authentication, etc.), so instead of opening/closing one every time a
    function in this file needs to talk to Postgres, we keep a small pool of
    already-open connections ready to go (`_ensure_pool()` below creates 2-5
    of them). get_connection() borrows one from the pool, and
    release_connection() returns it when the caller is done — like a shared
    car pool instead of everyone buying their own car. Every function below
    follows the same pattern: get_connection() -> run a query -> commit if
    writing -> release_connection().
"""

from __future__ import annotations

import html
import json
import logging
import os
import threading
import time
from datetime import date
from pathlib import Path

import psycopg2
import psycopg2.extras
import psycopg2.pool
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

logger = logging.getLogger(__name__)

try:
    from gpr_index.scripts.paths import INDIA_GPR_INDEX_START
except ImportError:  # pragma: no cover - tests without repo root on path
    INDIA_GPR_INDEX_START = date.fromisoformat(
        os.environ.get("INDIA_GPR_INDEX_START", "2026-08-09")
    )


def _index_start(start=None):
    """Clamp query start to the India news GPR index floor."""
    if start is None:
        return INDIA_GPR_INDEX_START
    if isinstance(start, date):
        day = start
    else:
        day = date.fromisoformat(str(start)[:10])
    return max(day, INDIA_GPR_INDEX_START)

DATABASE_URL = os.environ.get("DATABASE_URL", "")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is required (PostgreSQL only).")

if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

HINDI_SOURCES = {"AU", "BBC", "OI", "LH", "N18"}

# Tables created in public schema — enable RLS so Supabase PostgREST (anon key)
# cannot read/write them. Backend uses DATABASE_URL (postgres role, bypasses RLS).
PUBLIC_TABLES = (
    "articles",
    "geo_feed_health",
    "geo_cycle_stats",
    "geo_seen_links",
    "gpr_daily",
    "corridor_daily",
    "dual_signal_daily",
    "pipeline_runs",
    "corridor_explanations",
)

_pool: psycopg2.pool.ThreadedConnectionPool | None = None
_pool_lock = threading.Lock()
# Pooled connections can die while idle (Supabase pooler timeout, laptop
# sleep). Ping any connection idle longer than this before handing it out.
_IDLE_PING_SECONDS = 30
_last_used: dict[int, float] = {}


def _ensure_pool() -> psycopg2.pool.ThreadedConnectionPool:
    global _pool
    # Page bundles open connections from several threads at once, so guard
    # the lazy init or two threads each build (and leak) a pool.
    with _pool_lock:
        if _pool is None:
            pool_min = max(1, int(os.environ.get("DATABASE_POOL_MIN", "2")))
            pool_max = max(pool_min, int(os.environ.get("DATABASE_POOL_MAX", "20")))
            # Fail fast on dead sockets instead of hanging a request thread
            # forever: the API has only 4 threads, so a few silent hangs
            # stall every page. tcp_user_timeout bounds the SELECT 1 ping
            # below; keepalives catch connections the pooler dropped.
            _pool = psycopg2.pool.ThreadedConnectionPool(
                pool_min,
                pool_max,
                DATABASE_URL,
                connect_timeout=10,
                keepalives=1,
                keepalives_idle=30,
                keepalives_interval=10,
                keepalives_count=3,
                tcp_user_timeout=10000,
            )
    return _pool


def get_connection():
    pool = _ensure_pool()
    conn = pool.getconn()
    if time.monotonic() - _last_used.get(id(conn), 0) > _IDLE_PING_SECONDS:
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        except psycopg2.Error:
            logger.warning("dropping dead pooled DB connection")
            pool.putconn(conn, close=True)
            conn = pool.getconn()
    conn.autocommit = False
    return conn


def release_connection(conn) -> None:
    if conn is not None:
        _last_used[id(conn)] = time.monotonic()
        _ensure_pool().putconn(conn)


def _enable_rls(cur) -> None:
    """Enable row-level security on app tables (fixes Supabase 'RLS disabled' lint).

    Skips tables that already have it: ALTER TABLE takes an ACCESS EXCLUSIVE
    lock even when RLS is already on, and init_db() runs on every process
    boot, so concurrent boots contended for that lock until one hit
    statement_timeout and killed the pipeline at import.
    """
    for table in PUBLIC_TABLES:
        cur.execute("SELECT relrowsecurity FROM pg_class WHERE oid = to_regclass(%s);", (table,))
        row = cur.fetchone()
        if row and row[0]:
            continue
        cur.execute(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY;')


def init_db():
    conn = get_connection()
    cur = conn.cursor()
    # "articles" — one row per scraped news article: raw scraped fields
    # (title, content, source, link, time) plus columns added later by
    # ALTER TABLE below for tiering/dedup/NLP tags.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS articles (
            id SERIAL PRIMARY KEY,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            source TEXT NOT NULL,
            link TEXT UNIQUE NOT NULL,
            time TEXT,
            language TEXT DEFAULT 'en',
            scraped_at TIMESTAMP DEFAULT NOW()
        );
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_source ON articles(source);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_language ON articles(language);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_scraped_at ON articles(scraped_at);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_link ON articles(link);")

    cur.execute("ALTER TABLE articles ADD COLUMN IF NOT EXISTS tier INTEGER;")
    cur.execute("ALTER TABLE articles ADD COLUMN IF NOT EXISTS confidence TEXT;")
    cur.execute("ALTER TABLE articles ADD COLUMN IF NOT EXISTS matched_keywords TEXT;")
    cur.execute("ALTER TABLE articles ADD COLUMN IF NOT EXISTS duplicate_of INTEGER REFERENCES articles(id);")
    cur.execute("ALTER TABLE articles ADD COLUMN IF NOT EXISTS published_at TIMESTAMP;")
    cur.execute("ALTER TABLE articles ADD COLUMN IF NOT EXISTS nlp_themes TEXT;")
    cur.execute("ALTER TABLE articles ADD COLUMN IF NOT EXISTS nlp_tone_neg REAL;")
    cur.execute("ALTER TABLE articles ADD COLUMN IF NOT EXISTS nlp_tone_polarity REAL;")
    cur.execute("ALTER TABLE articles ADD COLUMN IF NOT EXISTS nlp_gcam TEXT;")
    cur.execute("ALTER TABLE articles ADD COLUMN IF NOT EXISTS nlp_locations TEXT;")
    cur.execute("ALTER TABLE articles ADD COLUMN IF NOT EXISTS nlp_model_version TEXT;")
    cur.execute("ALTER TABLE articles ADD COLUMN IF NOT EXISTS nlp_extracted_at TIMESTAMP;")
    # Theme-scoring embedding (see nlp/themes.py:embed_article), stashed here
    # as an intermediate holding column so pipeline/hourly_refresh.py can pick
    # up newly-tagged articles and push them to OpenSearch (search/opensearch_client.py)
    # without re-encoding — Postgres itself never queries this column.
    # REAL[] because float4 matches the model's float32 output exactly and
    # psycopg2 adapts Python lists to Postgres arrays natively. This mirrors a
    # column already present in the deployed database; declaring it here keeps
    # a fresh database identical to that one.
    cur.execute("ALTER TABLE articles ADD COLUMN IF NOT EXISTS nlp_embedding REAL[];")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_articles_tier ON articles(tier);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_articles_duplicate_of ON articles(duplicate_of);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_articles_published_at ON articles(published_at DESC);")
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_articles_tier_published "
        "ON articles(tier, published_at DESC) WHERE duplicate_of IS NULL;"
    )
    cur.execute("ALTER TABLE articles ADD COLUMN IF NOT EXISTS image_url TEXT;")

    # pg_trgm backs the title/content ILIKE fallback in get_recent_news() with
    # a GIN index so keyword filtering stays fast as article volume grows,
    # without changing ILIKE's substring-match semantics (unlike tsvector,
    # which would rank/stem prose — not needed here, results are date-sorted).
    cur.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_articles_title_trgm ON articles USING GIN (title gin_trgm_ops);")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_articles_content_trgm ON articles USING GIN (content gin_trgm_ops);")

    # "geo_feed_health" — one row per RSS feed, tracking when it last
    # succeeded/failed so geo_scheduler.py can decide when a feed is "due"
    # for a re-fetch and flag ones that have gone quiet.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS geo_feed_health (
            source_code TEXT PRIMARY KEY,
            last_success TIMESTAMP,
            last_attempt TIMESTAMP,
            last_error TEXT,
            consecutive_failures INTEGER NOT NULL DEFAULT 0
        );
    """)
    # "geo_cycle_stats" — one row per feed per scrape cycle: how many
    # articles were fetched/ingested/discarded, for monitoring scrape yield
    # over time.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS geo_cycle_stats (
            id SERIAL PRIMARY KEY,
            run_at TIMESTAMP NOT NULL,
            tier INTEGER NOT NULL,
            source_code TEXT NOT NULL,
            fetched_count INTEGER NOT NULL,
            ingested_count INTEGER NOT NULL,
            discarded_count INTEGER NOT NULL
        );
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_geo_cycle_stats_run_at ON geo_cycle_stats(run_at);")
    # "geo_seen_links" — every RSS entry ever observed (even ones the
    # keyword filter rejected), used as the "denominator" so export scripts
    # know the true total volume of news seen, not just what was kept.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS geo_seen_links (
            link TEXT PRIMARY KEY,
            source_code TEXT NOT NULL,
            tier INTEGER NOT NULL,
            published_at TIMESTAMPTZ,
            first_seen_at TIMESTAMPTZ NOT NULL
        );
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_geo_seen_links_observed_at "
        "ON geo_seen_links ((COALESCE(published_at, first_seen_at)));"
    )

    # "gpr_daily" — one row per calendar day: the final India Geopolitical
    # Risk (GPR) index score and its moving averages, for the product era
    # (>= INDIA_GPR_INDEX_START) only.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS gpr_daily (
            date DATE PRIMARY KEY,
            gpr_index REAL NOT NULL,
            gpr_7ma REAL,
            gpr_30ma REAL,
            gpr_acts_index REAL,
            gpr_threats_index REAL,
            total_articles INTEGER,
            positive_share REAL,
            updated_at TIMESTAMP DEFAULT NOW()
        );
    """)
    # "corridor_daily" — one row per (day, trade-corridor) pair: risk score
    # for that specific shipping/trade route (e.g. Strait of Malacca) on
    # that day.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS corridor_daily (
            date DATE NOT NULL,
            corridor TEXT NOT NULL,
            corridor_name TEXT,
            corridor_risk REAL,
            threat_index REAL,
            energy_risk REAL,
            goods_risk REAL,
            raw_ratio REAL,
            updated_at TIMESTAMP DEFAULT NOW(),
            PRIMARY KEY (date, corridor)
        );
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_corridor_daily_date ON corridor_daily(date);")
    cur.execute("ALTER TABLE corridor_daily ADD COLUMN IF NOT EXISTS corridor_hit_count INTEGER;")
    cur.execute("ALTER TABLE corridor_daily ADD COLUMN IF NOT EXISTS gpr_sum REAL;")
    cur.execute("ALTER TABLE corridor_daily ADD COLUMN IF NOT EXISTS energy_exposure REAL;")
    cur.execute("ALTER TABLE corridor_daily ADD COLUMN IF NOT EXISTS goods_exposure REAL;")
    cur.execute("ALTER TABLE corridor_daily ADD COLUMN IF NOT EXISTS corridor_risk_7ma REAL;")
    cur.execute("ALTER TABLE corridor_daily ADD COLUMN IF NOT EXISTS corridor_risk_30ma REAL;")
    cur.execute("ALTER TABLE corridor_daily ADD COLUMN IF NOT EXISTS score_status TEXT;")
    # "dual_signal_daily" — one cached JSON blob per day combining the GPR
    # score with NIFTY market volatility, so the API doesn't have to
    # recompute that combination on every request.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS dual_signal_daily (
            as_of DATE PRIMARY KEY,
            payload JSONB NOT NULL,
            updated_at TIMESTAMP DEFAULT NOW()
        );
    """)
    # "corridor_explanations" — one row per corridor per day: a short
    # LLM-generated explanation of that day's risk score, generated once
    # daily as a batch step (see pipeline/explain_corridors.py) rather than
    # live at request time. The API only ever reads this table.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS corridor_explanations (
            date DATE NOT NULL,
            corridor TEXT NOT NULL,
            explanation_text TEXT NOT NULL,
            cited_article_ids JSONB NOT NULL DEFAULT '[]',
            updated_at TIMESTAMP DEFAULT NOW(),
            PRIMARY KEY (date, corridor)
        );
    """)
    # "pipeline_runs" — a log/history row per pipeline stage execution
    # (scrape, nlp, export, gpr_corridor, daily_index, platform_refresh...),
    # so /api/status can show "when did each stage last run, and did it
    # succeed?".
    cur.execute("""
        CREATE TABLE IF NOT EXISTS pipeline_runs (
            id SERIAL PRIMARY KEY,
            run_at TIMESTAMP NOT NULL DEFAULT NOW(),
            stage TEXT NOT NULL,
            status TEXT NOT NULL,
            details JSONB
        );
    """)
    _enable_rls(cur)
    conn.commit()
    cur.close()
    release_connection(conn)
    logger.info("PostgreSQL database initialized")


def get_total_count():
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM articles")
    count = cur.fetchone()[0]
    cur.close()
    release_connection(conn)
    return count


def insert_geo_article(article):
    source_code = article["source_code"]
    lang = "hi" if source_code in HINDI_SOURCES else "en"
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            """INSERT INTO articles
                   (title, content, source, link, time, language,
                    tier, confidence, matched_keywords, duplicate_of, published_at, scraped_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (link) DO NOTHING
               RETURNING id""",
            (
                article["title"], article.get("description", ""), source_code,
                article["link"], article.get("published_at_raw", ""), lang,
                article["tier"], article["confidence"],
                json.dumps(article.get("matched_keywords", [])),
                article.get("duplicate_of"), article.get("published_at"),
                article["ingested_at"],
            ),
        )
        row = cur.fetchone()
        conn.commit()
        return row[0] if row else None
    finally:
        cur.close()
        release_connection(conn)


def get_recent_geo_articles(since):
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(
        """SELECT id, title, published_at FROM articles
           WHERE tier IS NOT NULL AND published_at >= %s AND duplicate_of IS NULL
           ORDER BY published_at ASC""",
        (since,),
    )
    rows = cur.fetchall()
    cur.close()
    release_connection(conn)
    return [dict(row) for row in rows]


def get_geo_articles(tier=None, dedup_only=True, limit=500):
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    clauses, params = ["tier IS NOT NULL"], []
    if tier is not None:
        clauses.append("tier = %s")
        params.append(tier)
    if dedup_only:
        clauses.append("duplicate_of IS NULL")
    params.append(limit)
    cur.execute(
        f"""SELECT * FROM articles WHERE {' AND '.join(clauses)}
            ORDER BY published_at DESC NULLS LAST LIMIT %s""",
        params,
    )
    rows = cur.fetchall()
    cur.close()
    release_connection(conn)
    return [dict(row) for row in rows]


def record_geo_seen_links(rows, seen_at):
    if not rows:
        return
    values = [
        (row["link"], row["source_code"], row["tier"], row.get("published_at"), seen_at)
        for row in rows
    ]
    conn = get_connection()
    cur = conn.cursor()
    try:
        psycopg2.extras.execute_values(
            cur,
            """INSERT INTO geo_seen_links
                   (link, source_code, tier, published_at, first_seen_at)
               VALUES %s
               ON CONFLICT (link) DO NOTHING""",
            values,
        )
        conn.commit()
    finally:
        cur.close()
        release_connection(conn)


def count_geo_seen_articles(start, end):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """SELECT COUNT(*) FROM geo_seen_links
           WHERE COALESCE(published_at, first_seen_at) >= %s
             AND COALESCE(published_at, first_seen_at) < %s""",
        (start, end),
    )
    count = cur.fetchone()[0]
    cur.close()
    release_connection(conn)
    return count


def count_geo_ingested_articles(start, end):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """SELECT COUNT(DISTINCT link) FROM articles
           WHERE tier IS NOT NULL
             AND duplicate_of IS NULL
             AND COALESCE(published_at, scraped_at) >= %s
             AND COALESCE(published_at, scraped_at) < %s""",
        (start, end),
    )
    count = cur.fetchone()[0]
    cur.close()
    release_connection(conn)
    return count


_NLP_PENDING_SQL = (
    "(nlp_extracted_at IS NULL "
    "OR nlp_tone_neg IS NULL OR nlp_tone_polarity IS NULL "
    "OR nlp_gcam IS NULL OR nlp_gcam = '' "
    "OR nlp_model_version IS NULL "
    "OR nlp_model_version <> %s)"
)


def count_articles_pending_nlp(model_version, start=None, end=None, reprocess=False) -> int:
    conn = get_connection()
    cur = conn.cursor()
    clauses = ["tier IS NOT NULL", "duplicate_of IS NULL"]
    params: list = []
    if not reprocess:
        clauses.append(_NLP_PENDING_SQL)
        params.append(model_version)
    if start is not None:
        clauses.append("COALESCE(published_at, scraped_at) >= %s")
        params.append(start)
    if end is not None:
        clauses.append("COALESCE(published_at, scraped_at) < %s")
        params.append(end)
    cur.execute(
        f"SELECT COUNT(*) FROM articles WHERE {' AND '.join(clauses)}",
        params,
    )
    count = int(cur.fetchone()[0])
    cur.close()
    release_connection(conn)
    return count


def list_tier_article_days() -> list[date]:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """SELECT DISTINCT DATE(COALESCE(published_at AT TIME ZONE 'UTC', scraped_at AT TIME ZONE 'UTC'))
           FROM articles
           WHERE tier IS NOT NULL AND duplicate_of IS NULL
           ORDER BY 1"""
    )
    days = []
    for row in cur.fetchall():
        val = row[0]
        days.append(val if isinstance(val, date) else date.fromisoformat(str(val)))
    cur.close()
    release_connection(conn)
    return days


def get_gpr_articles(start, end):
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(
        """SELECT * FROM articles
           WHERE tier IS NOT NULL
             AND duplicate_of IS NULL
             AND nlp_extracted_at IS NOT NULL
             AND nlp_tone_neg IS NOT NULL
             AND nlp_tone_polarity IS NOT NULL
             AND nlp_gcam IS NOT NULL AND nlp_gcam <> ''
             AND nlp_model_version IS NOT NULL
             AND COALESCE(published_at, scraped_at) >= %s
             AND COALESCE(published_at, scraped_at) < %s
           ORDER BY COALESCE(published_at, scraped_at) ASC, id ASC""",
        (start, end),
    )
    rows = cur.fetchall()
    cur.close()
    release_connection(conn)
    return [dict(row) for row in rows]


def get_articles_pending_nlp(limit, model_version, start=None, end=None, reprocess=False):
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    clauses = ["tier IS NOT NULL", "duplicate_of IS NULL"]
    params = []
    if not reprocess:
        clauses.append(_NLP_PENDING_SQL)
        params.append(model_version)
    if start is not None:
        clauses.append("COALESCE(published_at, scraped_at) >= %s")
        params.append(start)
    if end is not None:
        clauses.append("COALESCE(published_at, scraped_at) < %s")
        params.append(end)
    params.append(limit)
    cur.execute(
        f"""SELECT id, title, content, published_at FROM articles
            WHERE {' AND '.join(clauses)}
            ORDER BY COALESCE(published_at, scraped_at) ASC, id ASC
            LIMIT %s""",
        params,
    )
    rows = cur.fetchall()
    cur.close()
    release_connection(conn)
    return [dict(row) for row in rows]


def update_article_nlp(article_id, fields):
    allowed = {
        "nlp_themes", "nlp_tone_neg", "nlp_tone_polarity", "nlp_gcam",
        "nlp_locations", "nlp_model_version", "nlp_extracted_at", "nlp_embedding",
    }
    invalid = set(fields) - allowed
    if invalid:
        raise ValueError(f"Unsupported NLP fields: {sorted(invalid)}")
    if not fields:
        return
    conn = get_connection()
    cur = conn.cursor()
    try:
        assignments = ", ".join(f"{name} = %s" for name in fields)
        cur.execute(
            f"UPDATE articles SET {assignments} WHERE id = %s",
            [*fields.values(), article_id],
        )
        conn.commit()
    finally:
        cur.close()
        release_connection(conn)


def upsert_geo_feed_health(source_code, success, error=None, now=None):
    conn = get_connection()
    cur = conn.cursor()
    if success:
        cur.execute(
            """INSERT INTO geo_feed_health (source_code, last_success, last_attempt, last_error, consecutive_failures)
               VALUES (%s, %s, %s, NULL, 0)
               ON CONFLICT (source_code) DO UPDATE SET
                   last_success = EXCLUDED.last_success,
                   last_attempt = EXCLUDED.last_attempt,
                   last_error = NULL,
                   consecutive_failures = 0""",
            (source_code, now, now),
        )
    else:
        cur.execute(
            """INSERT INTO geo_feed_health (source_code, last_success, last_attempt, last_error, consecutive_failures)
               VALUES (%s, NULL, %s, %s, 1)
               ON CONFLICT (source_code) DO UPDATE SET
                   last_attempt = EXCLUDED.last_attempt,
                   last_error = EXCLUDED.last_error,
                   consecutive_failures = geo_feed_health.consecutive_failures + 1""",
            (source_code, now, error),
        )
    conn.commit()
    cur.close()
    release_connection(conn)


def get_geo_feed_health():
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM geo_feed_health")
    rows = cur.fetchall()
    cur.close()
    release_connection(conn)
    return {row["source_code"]: dict(row) for row in rows}


def log_geo_cycle_stats(run_at, tier, source_code, fetched, ingested, discarded):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """INSERT INTO geo_cycle_stats (run_at, tier, source_code, fetched_count, ingested_count, discarded_count)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        (run_at, tier, source_code, fetched, ingested, discarded),
    )
    conn.commit()
    cur.close()
    release_connection(conn)


def get_geo_cycle_stats(limit=100):
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM geo_cycle_stats ORDER BY run_at DESC LIMIT %s", (limit,))
    rows = cur.fetchall()
    cur.close()
    release_connection(conn)
    return [dict(row) for row in rows]


def upsert_gpr_daily(rows):
    if not rows:
        return 0
    conn = get_connection()
    cur = conn.cursor()
    try:
        psycopg2.extras.execute_values(
            cur,
            """INSERT INTO gpr_daily
                   (date, gpr_index, gpr_7ma, gpr_30ma, gpr_acts_index,
                    gpr_threats_index, total_articles, positive_share, updated_at)
               VALUES %s
               ON CONFLICT (date) DO UPDATE SET
                   gpr_index = EXCLUDED.gpr_index,
                   gpr_7ma = EXCLUDED.gpr_7ma,
                   gpr_30ma = EXCLUDED.gpr_30ma,
                   gpr_acts_index = EXCLUDED.gpr_acts_index,
                   gpr_threats_index = EXCLUDED.gpr_threats_index,
                   total_articles = EXCLUDED.total_articles,
                   positive_share = EXCLUDED.positive_share,
                   updated_at = NOW()""",
            rows,
        )
        conn.commit()
        return len(rows)
    finally:
        cur.close()
        release_connection(conn)


def delete_gpr_daily_before(cutoff) -> int:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("DELETE FROM gpr_daily WHERE date < %s", (cutoff,))
    deleted = cur.rowcount
    conn.commit()
    cur.close()
    release_connection(conn)
    return deleted


def delete_corridor_daily_before(cutoff) -> int:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("DELETE FROM corridor_daily WHERE date < %s", (cutoff,))
    deleted = cur.rowcount
    conn.commit()
    cur.close()
    release_connection(conn)
    return deleted


def get_gpr_current():
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(
        """SELECT * FROM gpr_daily
           WHERE date >= %s
           ORDER BY date DESC LIMIT 1""",
        (INDIA_GPR_INDEX_START,),
    )
    row = cur.fetchone()
    cur.close()
    release_connection(conn)
    return dict(row) if row else None


def get_gpr_history(start=None, end=None, limit=500):
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    clauses, params = ["date >= %s"], [_index_start(start)]
    if end:
        clauses.append("date <= %s")
        params.append(end)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    cur.execute(
        f"""SELECT date, gpr_index, gpr_7ma, gpr_30ma, gpr_acts_index,
                   gpr_threats_index, total_articles, positive_share
            FROM gpr_daily {where}
            ORDER BY date DESC LIMIT %s""",
        params,
    )
    rows = cur.fetchall()
    cur.close()
    release_connection(conn)
    return [dict(row) for row in rows]


def upsert_corridor_daily(rows):
    if not rows:
        return 0
    conn = get_connection()
    cur = conn.cursor()
    try:
        psycopg2.extras.execute_values(
            cur,
            """INSERT INTO corridor_daily
                   (date, corridor, corridor_name, corridor_risk, threat_index,
                    energy_risk, goods_risk, raw_ratio, corridor_hit_count, gpr_sum,
                    energy_exposure, goods_exposure, corridor_risk_7ma, corridor_risk_30ma,
                    score_status, updated_at)
               VALUES %s
               ON CONFLICT (date, corridor) DO UPDATE SET
                   corridor_name = EXCLUDED.corridor_name,
                   corridor_risk = EXCLUDED.corridor_risk,
                   threat_index = EXCLUDED.threat_index,
                   energy_risk = EXCLUDED.energy_risk,
                   goods_risk = EXCLUDED.goods_risk,
                   raw_ratio = EXCLUDED.raw_ratio,
                   corridor_hit_count = EXCLUDED.corridor_hit_count,
                   gpr_sum = EXCLUDED.gpr_sum,
                   energy_exposure = EXCLUDED.energy_exposure,
                   goods_exposure = EXCLUDED.goods_exposure,
                   corridor_risk_7ma = EXCLUDED.corridor_risk_7ma,
                   corridor_risk_30ma = EXCLUDED.corridor_risk_30ma,
                   score_status = EXCLUDED.score_status,
                   updated_at = NOW()""",
            rows,
        )
        conn.commit()
        return len(rows)
    finally:
        cur.close()
        release_connection(conn)


def get_corridor_daily_all(start=None, limit=20000):
    """All corridor rows across days — the raw columns needed to derive gpr_oil."""
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(
        """SELECT date, corridor, threat_index, energy_exposure, score_status
           FROM corridor_daily WHERE date >= %s ORDER BY date LIMIT %s""",
        (_index_start(start), limit),
    )
    rows = cur.fetchall()
    cur.close()
    release_connection(conn)
    return [dict(row) for row in rows]


def get_corridors_latest():
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(
        "SELECT MAX(date) AS latest FROM corridor_daily WHERE date >= %s",
        (INDIA_GPR_INDEX_START,),
    )
    latest = cur.fetchone()["latest"]
    if not latest:
        cur.close()
        release_connection(conn)
        return None, []
    cur.execute(
        """SELECT corridor, corridor_name, corridor_risk, corridor_risk_7ma,
                  corridor_risk_30ma, threat_index, energy_risk, goods_risk,
                  raw_ratio, corridor_hit_count, gpr_sum, energy_exposure,
                  goods_exposure, score_status, date
           FROM corridor_daily WHERE date = %s
           ORDER BY COALESCE(corridor_risk_7ma, corridor_risk) DESC NULLS LAST, corridor ASC""",
        (latest,),
    )
    rows = cur.fetchall()
    cur.close()
    release_connection(conn)
    return latest, [dict(row) for row in rows]


def get_corridor_history(corridor_id, start=None, end=None, limit=500):
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    clauses, params = ["corridor = %s", "date >= %s"], [corridor_id, _index_start(start)]
    if end:
        clauses.append("date <= %s")
        params.append(end)
    params.append(limit)
    cur.execute(
        f"""SELECT date, corridor, corridor_name, corridor_risk, corridor_risk_7ma,
                   corridor_risk_30ma, threat_index, energy_risk, goods_risk, raw_ratio,
                   corridor_hit_count, gpr_sum, energy_exposure, goods_exposure, score_status
            FROM corridor_daily
            WHERE {' AND '.join(clauses)}
            ORDER BY date DESC LIMIT %s""",
        params,
    )
    rows = cur.fetchall()
    cur.close()
    release_connection(conn)
    return [dict(row) for row in rows]


def get_recent_news(
    limit=100,
    tier=None,
    theme=None,
    corridor=None,
    start=None,
    end=None,
    tagged_only=False,
):
    """Live scraped articles from Postgres. NLP tags optional unless tagged_only."""
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    clauses = ["tier IS NOT NULL", "duplicate_of IS NULL"]
    params = []
    if tagged_only:
        clauses.append("nlp_extracted_at IS NOT NULL")
    if tier is not None:
        clauses.append("tier = %s")
        params.append(tier)
    if theme:
        # nlp_themes is a ";"-joined tag list (see nlp/run_extraction.py) — match
        # a whole tag, not a raw substring, so e.g. "war" doesn't also match a
        # tag like "warning". title/content stay substring (ILIKE) on purpose:
        # they're prose, not a tag list, and are backed by a trigram GIN index.
        clauses.append(
            "(';' || nlp_themes || ';' ILIKE %s OR title ILIKE %s OR content ILIKE %s)"
        )
        params.extend([f"%;{theme};%", f"%{theme}%", f"%{theme}%"])
    if corridor:
        # nlp_locations is GDELT's V2Locations format: "#"-delimited blocks
        # ("1#India#IN#IN#20.0#77.0#0") joined by ";" (see nlp/locations.py) —
        # the place name sits between two "#"s, not two ";"s like nlp_themes.
        clauses.append(
            "(nlp_locations ILIKE %s OR title ILIKE %s OR content ILIKE %s)"
        )
        params.extend([f"%#{corridor}#%", f"%{corridor}%", f"%{corridor}%"])
    if start:
        clauses.append("COALESCE(published_at, scraped_at) >= %s")
        params.append(start)
    if end:
        clauses.append("COALESCE(published_at, scraped_at) < %s")
        params.append(end)
    params.append(limit)
    cur.execute(
        f"""SELECT id, title, source, link, published_at, scraped_at, tier,
                   nlp_themes, nlp_locations, nlp_tone_neg, nlp_tone_polarity,
                   confidence, matched_keywords, image_url
            FROM articles
            WHERE {' AND '.join(clauses)}
            ORDER BY COALESCE(published_at, scraped_at) DESC NULLS LAST
            LIMIT %s""",
        params,
    )
    rows = cur.fetchall()
    cur.close()
    release_connection(conn)
    return [dict(row) for row in rows]


def get_articles_by_ids(ids):
    """Canonical article rows for a list of ids, in the order given.

    Lets vector-search hits (search/opensearch_client.py returns ids + scores)
    be rendered with the same fields as keyword results, instead of the caller
    having to handle two different row shapes.
    """
    if not ids:
        return []
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(
        """SELECT id, title, source, link, published_at, scraped_at, tier,
                  nlp_themes, nlp_locations, nlp_tone_neg, nlp_tone_polarity,
                  confidence, matched_keywords, image_url
           FROM articles WHERE id = ANY(%s)""",
        (list(ids),),
    )
    by_id = {row["id"]: dict(row) for row in cur.fetchall()}
    cur.close()
    release_connection(conn)
    return [by_id[i] for i in ids if i in by_id]


def get_articles_for_search_sync(start, end):
    """Embedded, tagged articles in [start, end) — the source rows for
    search/opensearch_client.py's index_articles(). Scoped to a date range
    (see pipeline/hourly_refresh.py's "dirty days") rather than the whole
    table, matching the same bounded-resync pattern export/to_db.sync_all()
    already uses for GPR/corridor rows.
    """
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(
        """SELECT id, title, link, published_at, scraped_at, nlp_themes,
                  nlp_locations, nlp_embedding
           FROM articles
           WHERE nlp_embedding IS NOT NULL
             AND COALESCE(published_at, scraped_at) >= %s
             AND COALESCE(published_at, scraped_at) < %s
             AND duplicate_of IS NULL""",
        (start, end),
    )
    rows = cur.fetchall()
    cur.close()
    release_connection(conn)
    return [dict(row) for row in rows]


def upsert_corridor_explanation(date, corridor, explanation_text, cited_article_ids):
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            """INSERT INTO corridor_explanations
                   (date, corridor, explanation_text, cited_article_ids, updated_at)
               VALUES (%s, %s, %s, %s, NOW())
               ON CONFLICT (date, corridor) DO UPDATE SET
                   explanation_text = EXCLUDED.explanation_text,
                   cited_article_ids = EXCLUDED.cited_article_ids,
                   updated_at = NOW()""",
            (date, corridor, explanation_text, json.dumps(cited_article_ids)),
        )
        conn.commit()
    finally:
        cur.close()
        release_connection(conn)


def get_corridor_explanation(corridor, date=None):
    """Latest stored explanation for a corridor, or for a specific `date` if given."""
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    if date:
        cur.execute(
            "SELECT date, corridor, explanation_text, cited_article_ids, updated_at "
            "FROM corridor_explanations WHERE corridor = %s AND date = %s",
            (corridor, date),
        )
    else:
        cur.execute(
            "SELECT date, corridor, explanation_text, cited_article_ids, updated_at "
            "FROM corridor_explanations WHERE corridor = %s ORDER BY date DESC LIMIT 1",
            (corridor,),
        )
    row = cur.fetchone()
    cur.close()
    release_connection(conn)
    return dict(row) if row else None


def upsert_dual_signal(as_of, payload):
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            """INSERT INTO dual_signal_daily (as_of, payload, updated_at)
               VALUES (%s, %s, NOW())
               ON CONFLICT (as_of) DO UPDATE SET
                   payload = EXCLUDED.payload,
                   updated_at = NOW()""",
            (as_of, json.dumps(payload)),
        )
        conn.commit()
    finally:
        cur.close()
        release_connection(conn)


def get_dual_signal(as_of=None):
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    if as_of:
        cur.execute("SELECT as_of, payload FROM dual_signal_daily WHERE as_of = %s", (as_of,))
    else:
        cur.execute("SELECT as_of, payload FROM dual_signal_daily ORDER BY as_of DESC LIMIT 1")
    row = cur.fetchone()
    cur.close()
    release_connection(conn)
    if not row:
        return None
    payload = row["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    return {"as_of": row["as_of"], **payload}


def log_pipeline_run(stage, status, details=None):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """INSERT INTO pipeline_runs (stage, status, details)
           VALUES (%s, %s, %s)""",
        (stage, status, json.dumps(details or {})),
    )
    conn.commit()
    cur.close()
    release_connection(conn)


def get_last_pipeline_run(stage):
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(
        """SELECT run_at, status, details FROM pipeline_runs
           WHERE stage = %s ORDER BY run_at DESC LIMIT 1""",
        (stage,),
    )
    row = cur.fetchone()
    cur.close()
    release_connection(conn)
    if not row:
        return None
    return dict(row)


def get_health_snapshot() -> dict:
    """Single-query health summary for /health and page bundles."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """SELECT
               (SELECT COUNT(*) FROM articles) AS total_articles,
               (SELECT MAX(date) FROM gpr_daily) AS gpr_latest_date,
               (SELECT MAX(date) FROM corridor_daily) AS corridor_latest_date,
               (SELECT MAX(COALESCE(published_at, scraped_at)) FROM articles
                WHERE tier IS NOT NULL AND duplicate_of IS NULL) AS news_latest_at"""
    )
    row = cur.fetchone()
    cur.close()
    release_connection(conn)
    return {
        "total_articles": row[0] or 0,
        "gpr_latest_date": row[1].isoformat() if row[1] else None,
        "corridor_latest_date": row[2].isoformat() if row[2] else None,
        "news_latest_at": row[3].isoformat() if row[3] and hasattr(row[3], "isoformat") else row[3],
    }


def list_articles_missing_image(limit: int = 20) -> list[dict]:
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(
        """SELECT id, link FROM articles
           WHERE tier IS NOT NULL AND duplicate_of IS NULL
             AND link IS NOT NULL AND link <> ''
             AND (image_url IS NULL OR image_url = '')
           ORDER BY COALESCE(published_at, scraped_at) DESC NULLS LAST
           LIMIT %s""",
        (limit,),
    )
    rows = [dict(r) for r in cur.fetchall()]
    cur.close()
    release_connection(conn)
    return rows


def update_article_image_url(article_id: int, image_url: str | None) -> None:
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "UPDATE articles SET image_url = %s WHERE id = %s",
            (image_url, article_id),
        )
        conn.commit()
    finally:
        cur.close()
        release_connection(conn)


def _should_run_init_db() -> bool:
    """Skip init in Flask debug reloader parent to avoid concurrent ALTER TABLE deadlocks."""
    # Local/offline runs (ALLOW_CSV_FALLBACK=1) have no reachable Postgres — don't
    # try to create tables at import; the service layer falls back to the CSV outputs.
    if os.environ.get("ALLOW_CSV_FALLBACK", "").strip().lower() in ("1", "true", "yes"):
        return False
    if os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        return True
    if os.environ.get("WERKZEUG_SERVER_FD") is None:
        return True
    return False


def _init_db_with_retry() -> None:
    try:
        init_db()
    except psycopg2.errors.DeadlockDetected:
        logger.warning("init_db deadlock on startup; retrying once")
        import time

        time.sleep(0.5)
        init_db()
    except Exception:
        # Unreachable DB on a local/offline run — degrade to CSV fallback.
        logger.warning("init_db failed on startup; continuing (CSV fallback if enabled)")


if _should_run_init_db():
    _init_db_with_retry()


# Title weighted above body; OR-ed terms so a stray word in the query doesn't zero recall.
_NEWS_DOC = ("setweight(to_tsvector('english', title), 'A') || "
             "setweight(to_tsvector('english', content), 'B')")


def build_news_search_sql(query: str, days: int = 14, limit: int = 8):
    """(sql, params) for full-text news search over the last `days` (clamped 1..90)."""
    days = max(1, min(int(days), 90))
    sql = f"""SELECT title, source, published_at, link FROM articles,
                to_tsquery('english', replace(plainto_tsquery('english', %s)::text, ' & ', ' | ')) q
              WHERE duplicate_of IS NULL
                AND published_at >= now() - make_interval(days => %s)
                AND ({_NEWS_DOC}) @@ q
              ORDER BY ts_rank({_NEWS_DOC}, q) DESC, published_at DESC
              LIMIT %s"""
    # ponytail: no GIN index — the published_at filter keeps it ~50ms at 14d / ~330ms at 90d;
    # add a stored tsvector column + GIN if the window or table grows a lot.
    return sql, (query, days, limit)


def search_news(query: str, days: int = 14, limit: int = 8) -> list[dict]:
    if not (query or "").strip():
        return []
    sql, params = build_news_search_sql(query, days, limit)
    conn = get_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(sql, params)
        rows = cur.fetchall()
        cur.close()
    finally:
        release_connection(conn)
    return [{**r, "title": html.unescape(r["title"]),
             "published_at": r["published_at"].date().isoformat() if r["published_at"] else None}
            for r in rows]
