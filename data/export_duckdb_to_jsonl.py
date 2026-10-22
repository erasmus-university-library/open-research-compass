import argparse
import json

import duckdb

# ============================================================
# EXPORT
# ============================================================

def export(db_path: str, output_path: str):
    con = duckdb.connect(db_path, read_only=True)

    rows = con.execute("""
        SELECT
            d.id, d.issued, d.title, d.language, d.type, d.doi, d.abstract,
            a.uuid, a.name, a.faculty_name, a.orcid
        FROM documents d
        LEFT JOIN document_authors da ON d.id = da.document_id
        LEFT JOIN authors a ON da.author_uuid = a.uuid
        ORDER BY d.id
    """).fetchall()

    con.close()

    documents = {}

    for row in rows:
        doc_id, issued, title, language, doc_type, doi, abstract, \
            a_uuid, name, faculty_name, orcid = row

        if doc_id not in documents:
            documents[doc_id] = {
                "id": doc_id,
                "issued": issued,
                "title": title,
                "language": language,
                "type": doc_type,
                "doi": doi,
                "abstract": abstract,
                "author": [],
            }

        if a_uuid is None:
            continue

        author = {"name": name, "uuid": a_uuid, "orcid": orcid}

        # Round-trip the "External" sentinel the way build_duckdb.py/
        # build_postgres.py assign it: no affiliation -> "External" on
        # re-import, so an "External" author is exported with none.
        if faculty_name != "External":
            author["affiliation"] = [{"faculty_name": faculty_name}]

        documents[doc_id]["author"].append(author)

    with open(output_path, "w", encoding="utf-8") as f:
        for doc in documents.values():
            f.write(json.dumps(doc, ensure_ascii=False) + "\n")

    print(f"Exported {len(documents)} documents to {output_path}")


# ============================================================
# MAIN
# ============================================================

if __name__ == "__main__":

    parser = argparse.ArgumentParser(
        description="Export a DuckDB academic database back to the JSONL format consumed by build_duckdb.py/build_postgres.py."
    )
    parser.add_argument(
        "--db",
        required=True,
        help="Path to the DuckDB database file to export."
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Path to write the JSONL output to."
    )
    args = parser.parse_args()

    export(args.db, args.output)
