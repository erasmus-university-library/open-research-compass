from mcp.server.fastmcp import FastMCP
from typing import List, Optional
from decimal import Decimal
import json
import os
import requests

from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
import pgvector.psycopg
from pgvector import Vector

# ============================================================
# CONFIG
# ============================================================

POSTGRES_DSN = os.getenv("POSTGRES_DSN", "postgresql://localhost:5432/academic")

mcp = FastMCP("academic-agent")

# ============================================================
# CONNECTION POOL
# ============================================================

def _configure(conn):
    pgvector.psycopg.register_vector(conn)


pool = ConnectionPool(
    POSTGRES_DSN,
    configure=_configure,
    kwargs={"autocommit": True, "row_factory": dict_row},
    min_size=1,
    max_size=10,
    open=True,
)

# ============================================================
# HELPERS
# ============================================================

def _json_default(obj):
    if isinstance(obj, Decimal):
        return float(obj)
    raise TypeError(f"Object of type {type(obj)} is not JSON serializable")


EMBEDDING_SERVICE_URL = os.getenv("EMBEDDING_SERVICE_URL", "http://localhost:8080")


def get_embedding(text: str):
    response = requests.post(
        f"{EMBEDDING_SERVICE_URL}/embed",
        json={"text": text},
        timeout=30
    )
    data = response.json()
    return data["embedding"], data["embedding_dim"]

# ============================================================
# EMBEDDING SEARCH (most similar search)
# ============================================================

def most_similar_internal(query: str):
    embedding, _ = get_embedding(query)

    sql_text = """
    SELECT
        d.id AS document_id,
        d.issued,
        d.title,
        d.doi,
        d.abstract,
        string_agg(a.name || ' (' || COALESCE(a.faculty_name, '') || ')', '; ') AS author_names,
        1 - (de.embedding <=> %(embedding)s) AS similarity
    FROM document_embeddings de
    LEFT JOIN documents d ON d.id = de.document_id
    JOIN document_authors da ON d.id = da.document_id
    JOIN authors a ON da.author_uuid = a.uuid
    GROUP BY d.id, de.embedding
    ORDER BY similarity DESC
    LIMIT 10
    """

    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(sql_text, {"embedding": Vector(embedding)})
        rows = cur.fetchall()

    return json.dumps(rows, default=_json_default)

# ============================================================
# HYBRID SEARCH
# ============================================================

def hybrid_search_internal(
    queries: str,
    query: str,
    faculty_name: Optional[str] = None,
    limit: int = 15,
):
    if not queries or not query:
        return []

    embedding, _ = get_embedding(query)

    params = {"queries": queries, "embedding": Vector(embedding), "limit": limit}

    faculty_clause = ""
    if faculty_name:
        faculty_clause = "AND a2.faculty_name = %(faculty_name)s"
        params["faculty_name"] = faculty_name

    sql_text = f"""
    SELECT
        d.id AS document_id,
        d.issued,
        d.title,
        d.doi,
        d.abstract,
        string_agg(a.name || ' (' || COALESCE(a.faculty_name, '') || ')', '; ') AS authors,
        1 - (de.embedding <=> %(embedding)s) AS similarity
    FROM document_embeddings de
    JOIN documents d ON d.id = de.document_id
    JOIN document_authors da ON d.id = da.document_id
    JOIN authors a ON da.author_uuid = a.uuid
    WHERE de.document_id IN (
        SELECT scored.id
        FROM (
            SELECT id
            FROM documents
            WHERE search_vector @@ websearch_to_tsquery('english', %(queries)s)
        ) scored
        JOIN document_authors da2 ON scored.id = da2.document_id
        JOIN authors a2 ON da2.author_uuid = a2.uuid
        WHERE TRUE
        {faculty_clause}
    )
    GROUP BY d.id, de.embedding
    ORDER BY similarity DESC
    LIMIT %(limit)s
    """

    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(sql_text, params)
        return cur.fetchall()

# ============================================================
# AUTHOR STATS
# ============================================================

def get_author_stats_internal(
    queries: str,
    query: str,
    faculty_name: Optional[str] = None
):
    if not queries or not query:
        return []

    embedding, _ = get_embedding(query)

    params = {"queries": queries, "embedding": Vector(embedding)}

    faculty_clause = ""
    if faculty_name:
        faculty_clause = "AND a.faculty_name = %(faculty_name)s"
        params["faculty_name"] = faculty_name

    sql_text = f"""
    WITH candidates AS (
        SELECT id
        FROM documents
        WHERE search_vector @@ websearch_to_tsquery('english', %(queries)s)
    ),
    paper_similarity AS (
        SELECT c.id, 1 - (de.embedding <=> %(embedding)s) AS cosine_sim
        FROM candidates c
        JOIN document_embeddings de ON de.document_id = c.id
    )
    SELECT
        a.name || ' (' || COALESCE(a.faculty_name, '') || ')' AS expert,
        SUM(ps.cosine_sim) AS semantic_relevance_score
    FROM paper_similarity ps
    JOIN document_authors da ON ps.id = da.document_id
    JOIN authors a ON da.author_uuid = a.uuid
    WHERE a.faculty_name != 'External'
    {faculty_clause}
    GROUP BY a.name, a.faculty_name
    HAVING SUM(ps.cosine_sim) > 0
    ORDER BY semantic_relevance_score DESC
    LIMIT 50
    """

    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(sql_text, params)
        return cur.fetchall()

# ============================================================
# EXPERT EVIDENCE
# ============================================================

def get_expert_evidence_internal(
    queries: str,
    query: str,
    faculty_name: Optional[str] = None,
    min_cosine: float = 0.35,
    authors_limit: int = 15,
    papers_per_author: int = 3,
):
    """Rank candidate experts for a topic AND return the evidence for why
    each matched (titles of their strongest topic-relevant papers), so the
    agent can verify each candidate's research focus before presenting them.

    Compared to get_author_stats_internal, this applies precision guardrails:
      * per-paper relevance floor (min_cosine) — papers with weak vector
        similarity can't contribute, even if a keyword matched;
      * authors need at least 2 relevant papers to qualify as experts;
      * the strongest matching papers per author are returned as evidence.
    """
    if not queries or not query:
        return []

    embedding, _ = get_embedding(query)

    params = {
        "queries": queries,
        "embedding": Vector(embedding),
        "min_cosine": min_cosine,
        "authors_limit": authors_limit,
        "papers_per_author": papers_per_author,
    }

    faculty_clause = ""
    if faculty_name:
        faculty_clause = "AND a.faculty_name = %(faculty_name)s"
        params["faculty_name"] = faculty_name

    sql_text = f"""
    WITH candidates AS (
        SELECT id
        FROM documents
        WHERE search_vector @@ websearch_to_tsquery('english', %(queries)s)
    ),
    paper_similarity AS (
        SELECT c.id, 1 - (de.embedding <=> %(embedding)s) AS cosine_sim
        FROM candidates c
        JOIN document_embeddings de ON de.document_id = c.id
        WHERE 1 - (de.embedding <=> %(embedding)s) >= %(min_cosine)s
    ),
    author_scores AS (
        SELECT
            a.uuid,
            a.name || ' (' || COALESCE(a.faculty_name, '') || ')' AS expert,
            COUNT(*)           AS matching_papers,
            SUM(ps.cosine_sim) AS semantic_relevance_score,
            MAX(ps.cosine_sim) AS best_paper_sim
        FROM paper_similarity ps
        JOIN document_authors da ON ps.id = da.document_id
        JOIN authors a ON da.author_uuid = a.uuid
        WHERE a.faculty_name != 'External'
        {faculty_clause}
        GROUP BY a.uuid, a.name, a.faculty_name
        HAVING COUNT(*) >= 2
    ),
    top_authors AS (
        SELECT *
        FROM author_scores
        ORDER BY semantic_relevance_score DESC
        LIMIT %(authors_limit)s
    ),
    evidence AS (
        SELECT
            ta.uuid,
            d.title,
            d.issued,
            ps.cosine_sim,
            row_number() OVER (
                PARTITION BY ta.uuid ORDER BY ps.cosine_sim DESC
            ) AS rn
        FROM top_authors ta
        JOIN document_authors da ON da.author_uuid = ta.uuid
        JOIN paper_similarity ps ON ps.id = da.document_id
        JOIN documents d ON d.id = ps.id
    )
    SELECT
        ta.expert,
        ta.matching_papers,
        round(ta.semantic_relevance_score::numeric, 3) AS semantic_relevance_score,
        round(ta.best_paper_sim::numeric, 3)           AS best_paper_sim,
        json_agg(
            json_build_object(
                'title', e.title,
                'issued', e.issued,
                'cosine_sim', round(e.cosine_sim::numeric, 3)
            ) ORDER BY e.rn
        ) AS top_matching_papers
    FROM top_authors ta
    JOIN evidence e ON e.uuid = ta.uuid AND e.rn <= %(papers_per_author)s
    GROUP BY ta.expert, ta.matching_papers, ta.semantic_relevance_score, ta.best_paper_sim
    ORDER BY ta.semantic_relevance_score DESC
    """

    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(sql_text, params)
        return cur.fetchall()

# ============================================================
# SEARCH AUTHORS
# ============================================================

def search_authors_internal(names: List[str]):
    if not names:
        return []

    patterns = [f"%{name}%" for name in names]

    sql_text = """
    SELECT
        d.id AS document_id,
        d.issued,
        d.title,
        d.doi,
        d.abstract,
        string_agg(a.name || ' (' || COALESCE(a.faculty_name, '') || ')', '; ') AS authors
    FROM documents d
    JOIN document_authors da ON d.id = da.document_id
    JOIN authors a ON da.author_uuid = a.uuid
    WHERE d.id IN (
        SELECT da2.document_id
        FROM document_authors da2
        JOIN authors a2 ON da2.author_uuid = a2.uuid
        WHERE a2.name ILIKE ANY(%(patterns)s)
    )
    GROUP BY d.id
    ORDER BY d.issued DESC
    LIMIT 30
    """

    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(sql_text, {"patterns": patterns})
        return cur.fetchall()

# ============================================================
# CITE SOURCES
# ============================================================

def cite_sources_internal(document_ids: List[str]):
    if not document_ids:
        return []

    document_ids = [str(doc_id) for doc_id in document_ids]

    sql_text = """
    SELECT
        d.id AS document_id,
        d.issued,
        d.title,
        d.doi,
        d.abstract,
        string_agg(a.name || ' (' || COALESCE(a.faculty_name, '') || ')', '; ') AS authors
    FROM documents d
    JOIN document_authors da ON d.id = da.document_id
    JOIN authors a ON da.author_uuid = a.uuid
    WHERE d.id = ANY(%(document_ids)s)
    GROUP BY d.id
    ORDER BY array_position(%(document_ids)s::text[], d.id)
    """

    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(sql_text, {"document_ids": document_ids})
        return cur.fetchall()

# ============================================================
# FACULTIES
# ============================================================

def get_faculties_internal():
    sql_text = """
    SELECT DISTINCT faculty_name
    FROM authors
    WHERE faculty_name IS NOT NULL
      AND faculty_name != 'External'
    ORDER BY faculty_name
    """
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(sql_text)
        return [row["faculty_name"] for row in cur.fetchall()]

# ============================================================
# SCHEMA
# ============================================================

def get_schema_internal():
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute("""
        SELECT table_name
        FROM information_schema.tables
        WHERE table_schema = 'public'
        """)
        tables = [row["table_name"] for row in cur.fetchall()]

        schema = {}

        for table_name in tables:
            cur.execute("""
            SELECT column_name, data_type
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %(table_name)s
            ORDER BY ordinal_position
            """, {"table_name": table_name})

            schema[table_name] = [
                {"name": row["column_name"], "type": row["data_type"]}
                for row in cur.fetchall()
            ]

        return schema

# ============================================================
# SUMMARIZE TABLE
# ============================================================

NUMERIC_TYPES = {
    "smallint", "integer", "bigint", "decimal", "numeric",
    "real", "double precision", "smallserial", "serial", "bigserial",
}

# Types with no btree ordering operator (min/max aren't defined for them),
# e.g. tsvector and pgvector's `vector` (reported as "USER-DEFINED").
UNORDERABLE_TYPES = {"tsvector", "USER-DEFINED"}


def summarize_table_internal(table_name: str):
    known_tables = set(get_schema_internal().keys())
    if table_name not in known_tables:
        return json.dumps({"error": f"Unknown table: {table_name}"})

    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute("""
        SELECT column_name, data_type
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = %(table_name)s
        ORDER BY ordinal_position
        """, {"table_name": table_name})
        columns = cur.fetchall()

        results = []

        for col in columns:
            col_name = col["column_name"]
            col_type = col["data_type"]
            col_ident = sql.Identifier(col_name)

            if col_type in NUMERIC_TYPES:
                numeric_exprs = sql.SQL("""
                    avg({c})::float AS avg,
                    stddev({c})::float AS std,
                    percentile_cont(0.25) within group (order by {c})::float AS q25,
                    percentile_cont(0.5) within group (order by {c})::float AS q50,
                    percentile_cont(0.75) within group (order by {c})::float AS q75
                """).format(c=col_ident)
            else:
                numeric_exprs = sql.SQL("""
                    NULL::float AS avg, NULL::float AS std,
                    NULL::float AS q25, NULL::float AS q50, NULL::float AS q75
                """)

            if col_type in UNORDERABLE_TYPES:
                minmax_exprs = sql.SQL("NULL::text AS min, NULL::text AS max")
            else:
                minmax_exprs = sql.SQL("min({c})::text AS min, max({c})::text AS max").format(c=col_ident)

            query = sql.SQL("""
                SELECT
                    count(*) AS count,
                    count(DISTINCT {c}) AS approx_unique,
                    round(100.0 * count(*) FILTER (WHERE {c} IS NULL) / NULLIF(count(*), 0), 2) AS null_percentage,
                    {minmax_exprs},
                    {numeric_exprs}
                FROM {t}
            """).format(
                c=col_ident,
                t=sql.Identifier(table_name),
                minmax_exprs=minmax_exprs,
                numeric_exprs=numeric_exprs,
            )

            cur.execute(query)
            row = cur.fetchone()

            results.append({
                "column_name": col_name,
                "column_type": col_type,
                **row,
            })

    return json.dumps(results, default=_json_default)

# ============================================================
# SAFE QUERY EXECUTION
# ============================================================

def execute_query_internal(query: str):
    query_clean = query.strip().lower()

    if not query_clean.startswith("select"):
        return json.dumps({
            "error": "Only SELECT queries are allowed."
        })

    forbidden = [
        "insert",
        "update",
        "delete",
        "drop",
        "alter",
        "truncate",
        "grant",
        "revoke",
        "copy",
    ]

    if any(word in query_clean for word in forbidden):
        return json.dumps({
            "error": "Query contains forbidden operations."
        })

    try:
        with pool.connection() as conn, conn.cursor() as cur:
            cur.execute(query)
            rows = cur.fetchall()

        return json.dumps(rows, default=_json_default)

    except Exception as e:
        return json.dumps({
            "error": str(e)
        })

# ============================================================
# MCP TOOLS
# ============================================================

@mcp.tool()
def most_similar(query: str):
    """
    Find the 10 most semantically similar publications to a free-text query using
    vector (cosine) similarity on document embeddings.

    Use this for: "find papers similar to X", "research like Y", or when the user
    provides a descriptive passage rather than keywords.
    Do NOT use this for author lookups — use search_authors instead.

    Args:
        query: A natural-language description or title. The full string is embedded
               as-is, so pass the user's intent verbatim (e.g. "causal inference in
               panel data with fixed effects").

    Returns:
        JSON array of up to 10 documents ordered by descending cosine similarity,
        each with: document_id, issued, title, doi, abstract, author_names,
        similarity (float 0–1). Keep track of document_id for any publication you
        cite in your answer — pass the ids to cite_sources before finishing.
    """
    return most_similar_internal(query)


@mcp.tool()
def search_hybrid(
    queries: str,
    query: str,
    faculty_name: Optional[str] = None,
):
    """
    Hybrid search combining full-text keyword filtering with vector similarity re-ranking.

    Use this instead of search_database for TOPIC / CONCEPT / METHOD queries.
    The keyword filter narrows to documents with term overlap; cosine similarity on
    embeddings then re-ranks those candidates by semantic relevance.

    Args:
        queries: Keyword query string from expansion_agent (OR-joined terms and
                 quoted phrases, e.g. '"machine learning" OR "deep learning" OR neural').
        query:   The user's original question verbatim — used to generate the embedding.
        faculty_name: Optional faculty filter applied at the keyword-filter stage.
                      Call get_faculties() for valid values.

    Returns:
        Up to 15 documents ordered by semantic similarity (highest first),
        each with: document_id, issued, title, doi, abstract, authors, similarity.
        Keep track of document_id for any publication you cite in your answer —
        pass the ids to cite_sources before finishing.
    """
    return hybrid_search_internal(
        queries=queries,
        query=query,
        faculty_name=faculty_name,
    )


@mcp.tool()
def get_author_stats(
    queries: str,
    query: str,
    faculty_name: Optional[str] = None
):
    """
    Rank internal Erasmus authors by number of semantically relevant publications for a topic.

    PREFER get_expert_evidence for the EXPERT workflow — it applies the same
    ranking but also returns each candidate's strongest matching paper titles,
    so you can verify their research focus before presenting them. Use this
    tool only when you need the full top-50 list without evidence details.

    Returns the top 50 authors ranked by sum of cosine similarity scores across
    their keyword-matching papers — use the top 5 to generate expert bios.

    Args:
        queries: A keyword query string of OR-joined terms and quoted phrases.
                 Use the output of expansion_agent verbatim.
        query: The original user question, used to compute semantic similarity.
        faculty_name: Optional filter. Call get_faculties() to get valid values.

    Returns:
        List of up to 50 authors ordered by semantic_relevance_score descending,
        each with: expert (name (faculty)), semantic_relevance_score (float).
        External authors are excluded automatically.
    """
    return get_author_stats_internal(
        queries=queries,
        query=query,
        faculty_name=faculty_name
    )


@mcp.tool()
def get_expert_evidence(
    queries: str,
    query: str,
    faculty_name: Optional[str] = None,
):
    """
    Rank candidate experts for a topic TOGETHER WITH the evidence for why each
    matched: the number of topic-relevant papers and the titles of their
    strongest-matching papers, each with its per-paper cosine similarity.

    Use this as STEP 2 of the EXPERT workflow (after expansion_agent), instead
    of get_author_stats, whenever you need to present a ranked expert list.
    It lets you verify each candidate's actual research focus before
    recommending them, so you can drop experts whose matching papers are
    off-topic (e.g. an expert on "drug addiction" whose strongest matches are
    actually about stroke trials or cancer drugs).

    Precision guardrails vs. get_author_stats: papers below a per-paper
    relevance floor are excluded, and authors need at least 2 relevant papers
    to be ranked at all.

    Args:
        queries: A keyword query string of OR-joined terms and quoted phrases.
                 Use the output of expansion_agent verbatim.
        query: The original user question, used to compute semantic similarity.
        faculty_name: Optional filter. Call get_faculties() to get valid values.

    Returns:
        JSON array of up to 15 authors ordered by semantic_relevance_score
        descending, each with: expert (name (faculty)), matching_papers,
        semantic_relevance_score, best_paper_sim, and top_matching_papers
        (list of up to 3 {title, issued, cosine_sim} objects — read these
        titles to confirm the topic is the author's core research focus).
        External authors are excluded automatically.
    """
    return get_expert_evidence_internal(
        queries=queries,
        query=query,
        faculty_name=faculty_name
    )


@mcp.tool()
def search_authors(names: List[str]):
    """
    Retrieve all publications for one or more authors by name (case-insensitive,
    partial match).

    Use this for PERSON / AUTHOR queries — when the user asks about a specific
    researcher by name. Do NOT use expansion_agent first; pass the name directly.

    Args:
        names: List of author name strings to search for. Each string is matched
               as a partial, case-insensitive pattern against the authors table.
               Example: ["Jan Smit"] or ["van der Berg", "Hoffman"].

    Returns:
        All documents authored by any of the matched authors, ordered by issued
        date descending. Each document has: document_id, issued, title, doi,
        abstract, authors (semicolon-separated name (faculty) pairs). Keep track
        of document_id for any publication you cite in your answer — pass the
        ids to cite_sources before finishing.
    """
    return search_authors_internal(names)


@mcp.tool()
def cite_sources(document_ids: List[str]):
    """
    Register the publications actually cited in your answer, so the UI can
    display them as a numbered source list alongside your response.

    Call this exactly once, as the LAST tool call before writing your final
    answer, whenever that answer draws on publications returned by
    most_similar, search_hybrid, or search_authors. List document_id values
    in the same order as the [1], [2], ... markers you use inline in the
    answer text — document_ids[0] becomes [1], document_ids[1] becomes [2],
    etc. Only include documents you actually used to support a claim, not
    every document that was retrieved. Skip this call entirely if your answer
    doesn't rely on specific publications (e.g. expert rankings, schema
    questions, faculty lists).

    Args:
        document_ids: Ordered list of document_id values (from the tool
                       results above) matching your inline [n] markers.

    Returns:
        JSON array of the cited documents in the given order, each with:
        document_id, issued, title, doi, abstract, authors.
    """
    return cite_sources_internal(document_ids)


@mcp.tool()
def get_faculties():
    """
    Return all faculty names present in the database (excluding external authors).

    Call this before filtering search_database or get_author_stats by faculty_name
    to get the exact strings accepted by those tools.

    Returns:
        Sorted list of faculty name strings.
    """
    return get_faculties_internal()


@mcp.tool()
def get_schema():
    """
    Return the full database schema: all tables with their column names and types.

    Use this as STEP 1 for open-ended analytical queries before writing SQL.
    Always call this before execute_query so you know which tables and columns exist.

    Returns:
        Dict keyed by table name, each value a list of {name, type} column dicts.
        Main tables include: documents, authors, document_authors, document_embeddings.
    """
    return get_schema_internal()


@mcp.tool()
def summarize_table(table_name: str):
    """
    Return per-column statistics for a table: row count, unique value count,
    null percentage, min, max, avg, and quartiles.

    Use this AFTER get_schema and BEFORE execute_query when you need to understand
    the range or cardinality of values in a column (e.g. what faculty_name values
    exist, date ranges, numeric distributions). This replaces multiple
    SELECT DISTINCT queries.

    Args:
        table_name: Exact table name as returned by get_schema (e.g. "documents",
                    "authors", "document_authors").

    Returns:
        One row per column with: column_name, column_type, count, approx_unique,
        null_percentage, min, max, avg, std, q25, q50, q75.
    """
    return summarize_table_internal(table_name)


@mcp.tool()
def execute_query(query: str):
    """
    Execute a read-only SQL SELECT query against the Postgres academic database.

    Use this ONLY after calling get_schema() to inspect available tables/columns.
    For topic searches prefer search_hybrid; for author lookups prefer
    search_authors. Use this tool only when those don't cover the user's need
    (e.g. aggregate statistics, date ranges, cross-table joins).

    Args:
        query: A SQL SELECT statement. Only SELECT is allowed — INSERT, UPDATE,
               DELETE, DROP, ALTER, TRUNCATE, GRANT, REVOKE, and COPY are rejected
               with an error. Standard Postgres SQL dialect is supported (e.g.
               DISTINCT ON, window functions, LATERAL joins) — DuckDB-only syntax
               like QUALIFY, EXCLUDE, or LIST_AGG is NOT supported here.

    Returns:
        JSON array of result rows as dicts, or {"error": "..."} on failure.
    """
    return execute_query_internal(query)

# ============================================================
# RUN SERVER
# ============================================================

if __name__ == "__main__":
    from mcp.server.transport_security import TransportSecuritySettings
    mcp.settings.host = "0.0.0.0"
    mcp.settings.port = int(os.getenv("MCP_PORT", "9000"))
    mcp.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=False
    )
    mcp.run(transport="sse")
