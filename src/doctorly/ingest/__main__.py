"""python -m doctorly.ingest [data_dir] [--weeks N] [--skip-knowledge] [--dry-run]"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

from doctorly.ingest.chunking import KnowledgeFormatError, approximate_token_count
from doctorly.ingest.structured import DataValidationError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m doctorly.ingest",
        description="Load hospital data files into the database.",
    )
    parser.add_argument("data_dir", nargs="?", default="data", type=Path)
    parser.add_argument(
        "--weeks", type=int, default=6, help="weeks of availability slots to generate"
    )
    parser.add_argument(
        "--skip-knowledge",
        action="store_true",
        help="load catalogs and slots only; do not chunk or embed documents",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate the files and show chunk counts without touching the database",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    for noisy in ("httpx", "httpcore", "huggingface_hub", "sentence_transformers"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    if not args.data_dir.is_dir():
        print(f"error: {args.data_dir} is not a directory", file=sys.stderr)
        return 2

    try:
        if args.dry_run:
            from doctorly.ingest.runner import prepare

            prepared = prepare(
                args.data_dir,
                count_tokens=None if args.skip_knowledge else approximate_token_count,
            )
            data = prepared.structured
            print(
                json.dumps(
                    {
                        "valid": True,
                        "branches": len(data.branches),
                        "departments": len(data.departments),
                        "doctors": len(data.doctors),
                        "lab_tests": len(data.lab_tests),
                        "radiology_services": len(data.radiology),
                        "documents": len(prepared.documents),
                        "chunks (approximate tokenizer)": len(prepared.chunks),
                    },
                    indent=2,
                )
            )
            return 0

        from doctorly.core.config import get_settings
        from doctorly.db.session import SessionLocal
        from doctorly.ingest.runner import run_ingest
        from doctorly.services.embeddings import get_embedding_service

        summary = run_ingest(
            args.data_dir,
            session_factory=SessionLocal,
            embedder=None if args.skip_knowledge else get_embedding_service(),
            timezone=ZoneInfo(get_settings().hospital_timezone),
            weeks=args.weeks,
        )
    except (DataValidationError, KnowledgeFormatError) as error:
        print(f"Data files are invalid; nothing was written:\n{error}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
