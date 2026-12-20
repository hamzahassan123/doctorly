"""Load hospital data from files into the database.

    python -m doctorly.ingest [data_dir] [--weeks 6] [--skip-knowledge] [--dry-run]

data_dir/structured/  JSON and CSV catalogs -> relational tables
data_dir/knowledge/   markdown with front matter -> knowledge_chunks (RAG)

See docs/data-and-retrieval-strategy.md.
"""
