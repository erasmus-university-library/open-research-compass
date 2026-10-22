import argparse
import json
import os
import uuid
from dotenv import load_dotenv
import psycopg
from psycopg import sql
from pgvector import Vector
from pgvector.psycopg import register_vector
from sentence_transformers import SentenceTransformer

load_dotenv()
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "BAAI/bge-m3")

# ============================================================
# DB SETUP
# ============================================================

def create_tables(conn, embedding_dim: int):

    with conn.cursor() as cur:

        # --------------------------------------------------------
        # Core relational tables
        # --------------------------------------------------------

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
        );
        """)

        cur.execute("""
        CREATE INDEX IF NOT EXISTS documents_search_idx
        ON documents USING GIN (search_vector);
        """)

        cur.execute("""
        CREATE TABLE IF NOT EXISTS authors (
            uuid TEXT PRIMARY KEY,
            name TEXT,
            faculty_name TEXT,
            orcid TEXT
        );
        """)

        cur.execute("""
        CREATE TABLE IF NOT EXISTS document_authors (
            document_id TEXT,
            author_uuid TEXT
        );
        """)

        # --------------------------------------------------------
        # Embeddings table (dropped and rebuilt every run, since the
        # embedding dimension depends on the model in use)
        # --------------------------------------------------------

        cur.execute("DROP TABLE IF EXISTS document_embeddings;")

        cur.execute(sql.SQL("""
        CREATE TABLE document_embeddings (
            document_id TEXT,
            embedding vector({dim})
        );
        """).format(dim=sql.Literal(embedding_dim)))

    conn.commit()


# ============================================================
# LOAD DATA
# ============================================================

def load_jsonl(conn, path):

    documents = []
    authors = []
    doc_authors = []

    with open(path, "r", encoding="utf-8") as f:

        for i, line in enumerate(f):

            try:
                data = json.loads(line)

                doc_id = data.get("id")

                documents.append((
                    doc_id,
                    data.get("issued"),
                    data.get("title"),
                    data.get("language"),
                    data.get("type"),
                    data.get("doi"),
                    data.get("abstract")
                ))

                for a in data.get("author", []):

                    name = a.get("name")

                    aff = a.get("affiliation")

                    faculty_name = (
                        aff[0].get("faculty_name", "Unknown")
                        if aff
                        else "External"
                    )

                    a_uuid = a.get("uuid") or str(uuid.uuid4())

                    authors.append((
                        a_uuid,
                        name,
                        faculty_name,
                        a.get("orcid")
                    ))

                    doc_authors.append((
                        doc_id,
                        a_uuid
                    ))

            except Exception as e:
                print(f"Error on line {i}: {e}")

    with conn.cursor() as cur:

        # --------------------------------------------------------
        # Insert documents
        # --------------------------------------------------------

        cur.executemany("""
        INSERT INTO documents (id, issued, title, language, type, doi, abstract)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (id) DO UPDATE SET
            issued = EXCLUDED.issued,
            title = EXCLUDED.title,
            language = EXCLUDED.language,
            type = EXCLUDED.type,
            doi = EXCLUDED.doi,
            abstract = EXCLUDED.abstract
        """, documents)

        # --------------------------------------------------------
        # Insert authors
        # --------------------------------------------------------

        cur.executemany("""
        INSERT INTO authors (uuid, name, faculty_name, orcid)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (uuid) DO NOTHING
        """, authors)

        # --------------------------------------------------------
        # Insert document-author relations
        # --------------------------------------------------------

        cur.executemany("""
        INSERT INTO document_authors (document_id, author_uuid)
        VALUES (%s, %s)
        """, doc_authors)

    conn.commit()


# ============================================================
# EMBEDDINGS
# ============================================================

def build_embeddings(conn, model):

    print("Generating embeddings...")

    with conn.cursor() as cur:
        cur.execute("""
        SELECT
            id,
            COALESCE(title, '') || ' ' ||
            COALESCE(abstract, '')
        FROM documents
        """)
        rows = cur.fetchall()

    ids = [row[0] for row in rows]
    texts = [row[1] for row in rows]

    embeddings = model.encode(
        texts,
        batch_size=16,
        show_progress_bar=True,
        normalize_embeddings=True
    ).tolist()

    embedding_rows = [(doc_id, Vector(emb)) for doc_id, emb in zip(ids, embeddings)]

    with conn.cursor() as cur:
        cur.execute("TRUNCATE document_embeddings;")
        cur.executemany("""
        INSERT INTO document_embeddings (document_id, embedding)
        VALUES (%s, %s)
        """, embedding_rows)

    conn.commit()

    print("Building HNSW index...")

    with conn.cursor() as cur:
        cur.execute("""
        CREATE INDEX IF NOT EXISTS document_embedding_idx
        ON document_embeddings
        USING hnsw (embedding vector_cosine_ops);
        """)

    conn.commit()


# ============================================================
# MAIN
# ============================================================

if __name__ == "__main__":

    parser = argparse.ArgumentParser(
        description="Build a Postgres academic database with full-text and vector indexes."
    )
    parser.add_argument(
        "--input",
        required=True,
        help="Path to the JSONL input file (one document object per line)."
    )
    parser.add_argument(
        "--dsn",
        default=None,
        help=(
            "Postgres connection string. Defaults to standard libpq env vars "
            "(PGHOST, PGPORT, PGDATABASE, PGUSER, PGPASSWORD) if omitted."
        )
    )
    parser.add_argument(
        "--model",
        default=EMBEDDING_MODEL,
        help=f"Sentence-transformers model for embeddings (default: {EMBEDDING_MODEL})."
    )
    args = parser.parse_args()

    print("Loading embedding model...")

    model = SentenceTransformer(args.model).half()

    embedding_dim = model.get_sentence_embedding_dimension()

    print("Connecting to Postgres...")

    conn = psycopg.connect(args.dsn) if args.dsn else psycopg.connect()

    print("Creating schema...")

    create_tables(conn, embedding_dim)

    register_vector(conn)

    print("Loading JSONL...")

    load_jsonl(conn, args.input)

    print("Building embeddings...")

    build_embeddings(conn, model)

    conn.close()

    print("Done.")
