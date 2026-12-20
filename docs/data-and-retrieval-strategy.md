# Data, Chunking and Retrieval Strategy

Status: implemented (December 2026). Migration `20261220_0007`, loader `python -m doctorly.ingest`, retrieval in `services/retrieval.py`, catalog tools in `agents/tools.py`.

## 1. Two kinds of data, two access paths

| | Structured (`data/structured/`) | Knowledge (`data/knowledge/`) |
|---|---|---|
| Files | `branches.json`, `departments.json`, `doctors.json`, `lab_tests.csv`, `radiology_services.csv` | Markdown with YAML front matter: overview, branches, departments, lab and radiology preparation, `policies/*.md` |
| Stored in | Normal Postgres tables | `knowledge_chunks` table (text + metadata + pgvector embedding + full-text `tsvector`) |
| Agent reaches it via | Tools with exact queries (`find_doctors`, `find_slots`, `find_lab_test`, `find_radiology_service`, `list_branches`) | `search_knowledge` tool (hybrid search) |
| Answers | Who, where, when, how much: exact facts | How, why, what is the rule: explanations |

**Rule:** a fact lives in exactly one place. Prices, doctor schedules and branch-specific availability are stored only in the structured files. The markdown points to the catalog instead of repeating them, so the two sources can't drift apart.

Some questions need both paths. For "How much is a lipid profile and do I need to fast?", `find_lab_test` returns the price and fasting hours, and `search_knowledge` returns the fasting guidance. The agent combines the two results.

## 2. Loading (one command, idempotent)

`python -m doctorly.ingest [data_dir]` (code in `src/doctorly/ingest/`):

1. Validate every file (with Pydantic models) and stop before writing anything if any file fails.
2. Upsert structured rows by their stable `key` or `code`. Mark rows that disappeared from the files as `is_active = false` instead of deleting them, because past appointments reference them.
3. Expand each doctor's `schedule` template into `AvailabilitySlot` rows for a rolling window of 6 weeks. The unique constraint on (doctor, start, end) makes re-runs safe. Never remove a slot that has an appointment on it.
4. Chunk the markdown (section 3), skip chunks whose content hash hasn't changed, embed new or changed chunks, and delete chunks for sections that no longer exist.
5. Write an `IngestionJob` row recording counts and errors, then call `clear_catalog_cache()`.

## 3. Chunking strategy

**Constraint:** the embedding model `all-MiniLM-L6-v2` truncates input at 256 word-piece tokens (about 180 English words). Text beyond that limit is silently ignored, so a chunk must fit within it.

**Method: structure-aware chunking with a context header**

1. Parse the YAML front matter, which becomes the chunk metadata.
2. Split the document on `##` headings. Each section is written to stand on its own, so it becomes one chunk.
3. Size guard (counted with the model's own tokenizer):
   - If header plus section is over 240 tokens, split it on paragraphs or bullet lists, then on sentences if still too long, with a one-sentence overlap between the pieces.
   - If a section is under about 40 tokens, merge it with the next section in the same document.
4. **Prepend a context header to the text that gets embedded** (but not to the text shown to the user):
   `Beacon Medical | Radiology Preparation Guide | MRI Safety: Metal and Implants`
   This lets a chunk about "remove all metal" match a query about MRI, even when the body never repeats the word.
5. Store `content` (the display text), `embed_text` (header plus content), `content_hash`, `chunk_index`, `section_title` and `token_count`.

Fixed-size or recursive character splitting is not used here. These documents are short and already divided by topic, and cutting across headings produces chunks that mix two policies, which is a common cause of wrong answers.

**Structured rows are not chunked or embedded.** Fuzzy name matching for the catalogs ("sugar test", "dil ki tracing") uses the `aliases` columns (section 5.2).

## 4. Metadata enrichment: yes, but only fields that are used

Every metadata field has to serve one of three purposes:

| Purpose | Fields | Example of how it's used |
|---|---|---|
| **Filter** (hard constraint) | `status`, `effective_from` / `effective_to`, `branches`, `departments`, `doc_type`, `language` | Default to `status = current`, so the superseded 2024 cancellation policy never answers "What's the cancellation fee?" A `branch = rwp-saddar` filter keeps out G-10-only facts. |
| **Recall** (improves matching) | Context header, `aliases` / keywords (structured data), section title | "dil ka doctor" maps to cardiology. "HbA1c" is found by keyword search. |
| **Cite and audit** | `doc_id`, `source` file, `section_title`, `last_reviewed`, `content_hash` | The tool returns the source, so answers can cite it and evals can check which document was retrieved. |

**Not added for now:** LLM-generated chunk summaries, "hypothetical questions" per chunk, and automatic entity extraction. They add cost and something more to keep in sync. Add them only if retrieval evals (section 7) show recall misses that the methods above can't fix.

Metadata is **written by hand in the front matter**. With about 15 documents, hand-written tags are cheaper and more accurate than an LLM tagger.

## 5. Retrieval strategy: hybrid, in two senses

### 5.1 Routing between structured and unstructured data (yes)

The LangGraph agent already acts as the router, because it picks a tool. Tool descriptions should make the split explicit: "Prices, doctors, slots and branch availability: use the catalog tools. Preparation, policies and how-to questions: use `search_knowledge`." A separate router model is unnecessary.

### 5.2 Hybrid search within each path (yes)

**Knowledge chunks: vector + keyword, fused with Reciprocal Rank Fusion (RRF)**

```
query
  ├─ vector:  embedding <=> query_embedding     (pgvector HNSW, top 20)
  └─ keyword: tsvector @@ websearch_to_tsquery    (Postgres FTS + GIN, top 20)
        ↓  metadata filters applied in both (status=current, branch, doc_type)
  RRF:  score = Σ 1 / (60 + rank_i)
        ↓
  top 4 chunks  →  drop if best vector distance > threshold AND no keyword hit
        ↓
  return {doc_id, title, section, content, source}
```

**Why both?** MiniLM is weak on exact tokens such as test codes and acronyms (HbA1c, TSH, OGTT, HRCT, MRCP), on names (Sehat Card, Jummah), and on numbers. Keyword search is strong on exactly those and weak on paraphrases ("Can my mom stay overnight?" should find the attendant-pass rules). RRF combines the two without any score tuning, and everything runs inside the existing Postgres, so no new infrastructure is needed.

**Catalog lookup: exact → contained → words → fuzzy spelling, with no vectors**

`find_lab_test("sugar test")` (`services/catalog.py`) tries an exact match on code, name or alias first, then a name or alias contained in the query, then query words that all appear in a name, then spelling similarity for typos. It returns up to 5 candidates and tells the agent to ask when several match. The catalogs are small (about 90 rows), so this runs in Python: it behaves the same on Postgres and SQLite, and needs no `pg_trgm`. Move it into SQL with `pg_trgm` only if the catalogs grow into the thousands.

**Relevance cutoff.** A chunk is kept if its vector distance is at most `DOCTORLY_FAQ_MAX_COSINE_DISTANCE` (0.55), or at most 0.55 + `DOCTORLY_FAQ_KEYWORD_DISTANCE_MARGIN` (0.25) when keyword search also found it. On this knowledge base, relevant hits measured up to about 0.75 and off-topic questions at 0.85 or more. Retune both values whenever the documents or the embedding model change.

### 5.3 Multilingual queries (Urdu and Roman Urdu)

`all-MiniLM-L6-v2` is an English-only model. Two options:

1. **Query rewriting (do this first, at no cost):** the `search_knowledge` query argument is written by the LLM, not copied from the user. The tool schema should say: "Write the query in English, using the hospital's terms." The LLM translates "visiting time kya hai ICU mein" into "ICU visiting hours".
2. **Swap the model if evals show it's needed:** `paraphrase-multilingual-MiniLM-L12-v2` is also 384-dimensional, so the schema stays the same. All chunks must then be re-embedded, and the model name should be stored with each chunk so a mismatch can be detected.

### 5.4 Not now

- **Cross-encoder reranker** (for example `ms-marco-MiniLM-L-6-v2` over the top 20): add it only if evals show the right chunk is often in the top 20 but not in the top 4.
- **A separate vector database** (Qdrant, Pinecone and similar): pgvector is enough at this scale (a few hundred chunks).

## 6. Proposed schema additions

As built in migration `20261220_0007`:

- `branches`, `departments`, `lab_tests`, `radiology_services`, each with a stable `key` or `code`, JSON list columns (`aliases`, `branch_keys`, `facilities`) and `is_active`.
- `doctors`: added `key`, `department_id`, `grade`, `title`, `gender`, `experience_years`, `fee_pkr`, `online_consultation`, `qualifications`, `languages`, `interests`, `schedule` (the weekly template), plus a `doctor_branches` link table. `specialty` is kept and filled from the department, so existing booking code is unchanged.
- `availability_slots`: added `branch_id`.
- `knowledge_chunks` (replaces `faq_documents`): `chunk_key`, `doc_id`, `section_title`, `content`, `embed_text`, metadata columns (`status`, `doc_type`, `category`, pipe-delimited `branches` and `departments`, effective dates), `content_hash`, `embedding_model`, `embedding vector(384)` with an HNSW index, and a GIN expression index on `to_tsvector('english', embed_text)`. The expression index (rather than a generated column) keeps the model creatable on SQLite for unit tests.
- `ingestion_jobs`: added `details` (the counts from each run).

## 7. Evaluation (before and after every retrieval change)

Add `evals/retrieval_cases.jsonl` with about 60 questions, each listing the expected `doc_id` (and section) or catalog `code`. Include:

- Paraphrases, typos, Roman Urdu and Urdu.
- Acronym-only queries such as "HbA1c fasting?".
- Superseded-policy traps such as "Cancellation fee 24 hours?", which must return the 2026 policy.
- Branch questions such as "MRI in Rawalpindi?", which must say MRI is G-10 only.
- Out-of-scope questions, which must return nothing.

Track recall@4, MRR and the no-answer rate. Compare vector-only, keyword-only and hybrid, and keep whichever scores best.
