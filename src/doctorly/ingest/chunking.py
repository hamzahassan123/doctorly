"""Parse knowledge markdown and split it into embedding-sized chunks.

Documents are split on `##` headings: each section is written to stand on
its own, so it becomes one chunk. Sections that are too long for the
embedding model are split on paragraphs, then sentences (with a one-sentence
overlap); sections that are too short are merged with the next one. Every
chunk's embed text starts with a context header naming the hospital,
document and section, so a section that never repeats its subject still
matches queries about it.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

HOSPITAL_NAME = "Beacon Medical"

DOC_TYPES = frozenset(
    {"overview", "branch_info", "department_info", "preparation_guide", "policy", "faq"}
)
STATUSES = frozenset({"current", "superseded"})
_REQUIRED_KEYS = ("doc_id", "title", "doc_type", "category", "status")
_FRONT_MATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.S)
_DOC_ID = re.compile(r"^[a-z0-9][a-z0-9-]{1,118}$")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])")

TokenCounter = Callable[[str], int]


class KnowledgeFormatError(ValueError):
    """A knowledge document does not follow the expected format."""


@dataclass(frozen=True)
class KnowledgeDocument:
    doc_id: str
    title: str
    doc_type: str
    category: str
    status: str
    source: str
    branches: tuple[str, ...]
    departments: tuple[str, ...]
    effective_from: date | None
    effective_to: date | None
    metadata: dict[str, object]
    # (section title, section body) in document order. Text between the
    # `# Title` line and the first `##` heading is filed under the title.
    sections: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Chunk:
    chunk_key: str
    doc_id: str
    chunk_index: int
    section_title: str
    content: str
    embed_text: str
    token_count: int
    document: KnowledgeDocument = field(repr=False)

    def content_hash(self, model_name: str) -> str:
        """Changes when the embedded text or the embedding model changes."""
        return hashlib.sha256(f"{model_name}\n{self.embed_text}".encode()).hexdigest()


def _parse_scalar(raw: str) -> object:
    value = raw.strip()
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1].strip()
        return [item.strip().strip("'\"") for item in inner.split(",") if item.strip()]
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def parse_front_matter(block: str, source: str) -> dict[str, object]:
    """Parse the flat `key: value` / `key: [a, b]` front matter we use.

    Deliberately small: anything else (nesting, multi-line values) is an
    error rather than being guessed at.
    """
    data: dict[str, object] = {}
    for line_number, line in enumerate(block.splitlines(), start=2):
        stripped = re.sub(r"\s+#.*$", "", line).strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, separator, raw_value = stripped.partition(":")
        key = key.strip()
        if not separator or not re.fullmatch(r"[a-z_]+", key):
            raise KnowledgeFormatError(
                f"{source}:{line_number}: expected 'key: value', got {line!r}"
            )
        if key in data:
            raise KnowledgeFormatError(f"{source}:{line_number}: duplicate key {key!r}")
        data[key] = _parse_scalar(raw_value)
    return data


def _as_list(value: object, key: str, source: str) -> tuple[str, ...]:
    if value in (None, ""):
        return ()
    if not isinstance(value, list):
        raise KnowledgeFormatError(f"{source}: {key} must be a list like [a, b]")
    return tuple(str(item) for item in value)


def _as_date(value: object, key: str, source: str) -> date | None:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError as error:
        raise KnowledgeFormatError(f"{source}: {key} must be YYYY-MM-DD") from error


def parse_knowledge_document(text: str, source: str) -> KnowledgeDocument:
    match = _FRONT_MATTER.match(text.replace("\r\n", "\n"))
    if match is None:
        raise KnowledgeFormatError(f"{source}: missing --- front matter --- block")
    meta = parse_front_matter(match.group(1), source)
    missing = [key for key in _REQUIRED_KEYS if not meta.get(key)]
    if missing:
        raise KnowledgeFormatError(f"{source}: front matter is missing {missing}")

    doc_id = str(meta["doc_id"])
    if not _DOC_ID.fullmatch(doc_id):
        raise KnowledgeFormatError(f"{source}: doc_id {doc_id!r} must be kebab-case")
    doc_type = str(meta["doc_type"])
    if doc_type not in DOC_TYPES:
        raise KnowledgeFormatError(f"{source}: doc_type must be one of {sorted(DOC_TYPES)}")
    status = str(meta["status"])
    if status not in STATUSES:
        raise KnowledgeFormatError(f"{source}: status must be one of {sorted(STATUSES)}")
    effective_from = _as_date(meta.get("effective_from"), "effective_from", source)
    effective_to = _as_date(meta.get("effective_to"), "effective_to", source)
    if effective_from and effective_to and effective_to < effective_from:
        raise KnowledgeFormatError(f"{source}: effective_to is before effective_from")
    branches = _as_list(meta.get("branches"), "branches", source) or ("all",)

    body = text.replace("\r\n", "\n")[match.end() :]
    title = str(meta["title"])
    sections: list[tuple[str, str]] = []
    current_title = title
    current_lines: list[str] = []

    def flush() -> None:
        content = "\n".join(current_lines).strip()
        if content:
            sections.append((current_title, content))

    for line in body.splitlines():
        if line.startswith("## "):
            flush()
            current_title = line[3:].strip()
            current_lines = []
        elif line.startswith("# ") and not sections and not current_lines:
            continue  # the document's own `# Title` line
        else:
            current_lines.append(line)
    flush()
    if not sections:
        raise KnowledgeFormatError(f"{source}: no content found")

    known = set(_REQUIRED_KEYS) | {
        "branches",
        "departments",
        "effective_from",
        "effective_to",
    }
    return KnowledgeDocument(
        doc_id=doc_id,
        title=title,
        doc_type=doc_type,
        category=str(meta["category"]),
        status=status,
        source=source,
        branches=branches,
        departments=_as_list(meta.get("departments"), "departments", source),
        effective_from=effective_from,
        effective_to=effective_to,
        metadata={key: value for key, value in meta.items() if key not in known},
        sections=tuple(sections),
    )


def load_knowledge_documents(directory: Path) -> list[KnowledgeDocument]:
    documents = [
        parse_knowledge_document(
            path.read_text(encoding="utf-8"), path.relative_to(directory).as_posix()
        )
        for path in sorted(directory.rglob("*.md"))
    ]
    seen: dict[str, str] = {}
    for document in documents:
        if document.doc_id in seen:
            raise KnowledgeFormatError(
                f"doc_id {document.doc_id!r} is used by both "
                f"{seen[document.doc_id]} and {document.source}"
            )
        seen[document.doc_id] = document.source
    return documents


def context_header(document: KnowledgeDocument, section_title: str) -> str:
    title = document.title
    prefix = f"{HOSPITAL_NAME} - "
    if title.startswith(prefix):
        title = title[len(prefix) :]
    header = f"{HOSPITAL_NAME} | {title} | {section_title}"
    if document.status != "current":
        header += f" | {document.status.upper()}"
    return header


def _split_long(text: str, budget: int, count_tokens: TokenCounter) -> list[str]:
    """Split text into pieces of at most `budget` tokens.

    Paragraphs are packed greedily; a paragraph that is too long on its own
    is split into sentences, and each sentence-split piece repeats the
    previous piece's last sentence so no fact is cut off from its context.
    """
    pieces: list[str] = []
    current = ""
    for paragraph in [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]:
        candidate = f"{current}\n\n{paragraph}" if current else paragraph
        if count_tokens(candidate) <= budget:
            current = candidate
            continue
        if current:
            pieces.append(current)
            current = ""
        if count_tokens(paragraph) <= budget:
            current = paragraph
            continue
        sentences = [s.strip() for s in _SENTENCE_END.split(paragraph) if s.strip()]
        piece: list[str] = []
        for sentence in sentences:
            if piece and count_tokens(" ".join([*piece, sentence])) > budget:
                pieces.append(" ".join(piece))
                overlap = piece[-1]
                piece = [overlap] if count_tokens(f"{overlap} {sentence}") <= budget else []
            piece.append(sentence)
        if piece:
            current = " ".join(piece)
    if current:
        pieces.append(current)
    return pieces


def chunk_document(
    document: KnowledgeDocument,
    count_tokens: TokenCounter,
    *,
    max_tokens: int = 240,
    min_tokens: int = 40,
) -> list[Chunk]:
    """Turn one document into chunks whose embed text fits in max_tokens."""
    # Merge short sections into the following one (same document only).
    merged: list[tuple[str, str]] = []
    pending: tuple[str, str] | None = None
    for title, body in document.sections:
        if pending is not None:
            title = f"{pending[0]}; {title}"
            body = f"{pending[1]}\n\n{body}"
            pending = None
        if count_tokens(body) < min_tokens:
            pending = (title, body)
        else:
            merged.append((title, body))
    if pending is not None:
        if merged:
            last_title, last_body = merged.pop()
            merged.append((f"{last_title}; {pending[0]}", f"{last_body}\n\n{pending[1]}"))
        else:
            merged.append(pending)

    chunks: list[Chunk] = []
    for section_title, body in merged:
        header = context_header(document, section_title)
        budget = max_tokens - count_tokens(header)
        if budget < min_tokens:
            raise KnowledgeFormatError(
                f"{document.source}: heading {section_title!r} is too long"
            )
        pieces = [body] if count_tokens(f"{header}\n{body}") <= max_tokens else _split_long(
            body, budget, count_tokens
        )
        for part_number, piece in enumerate(pieces, start=1):
            title = section_title if len(pieces) == 1 else f"{section_title} (part {part_number})"
            embed_text = f"{header}\n{piece}"
            index = len(chunks)
            chunks.append(
                Chunk(
                    chunk_key=f"{document.doc_id}#{index}",
                    doc_id=document.doc_id,
                    chunk_index=index,
                    section_title=title,
                    content=piece,
                    embed_text=embed_text,
                    token_count=count_tokens(embed_text),
                    document=document,
                )
            )
    return chunks


def approximate_token_count(text: str) -> int:
    """Rough word-piece count for tests and dry runs (real runs use the
    embedding model's tokenizer)."""
    return int(len(re.findall(r"\w+|[^\w\s]", text)) * 1.2) + 2
