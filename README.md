# Doctorly

Doctorly is a portfolio project for an outpatient appointment and patient-support workflow. It combines a React frontend with a FastAPI backend, SQLAlchemy/PostgreSQL storage, hybrid (pgvector plus full-text) knowledge retrieval, and a LangGraph patient-support agent.

The code supports patient registration and login, doctor and appointment-slot discovery, conversation history, FAQ retrieval, patient preference consent, and staff appointment management. Patients book, reschedule and cancel appointments, check availability, and list upcoming visits in natural language through the chat agent. Every change that writes to the database (book, cancel, reschedule) waits for the patient to press a Confirm button: a LangGraph interrupt that a typed "yes" cannot satisfy. Routine bookings do not need staff approval. The Appointments tab lists only confirmed upcoming visits.

> Development project only. Do not enter real patient information or rely on Doctorly for diagnosis or emergency response.

## Architecture

```mermaid
flowchart LR
    Patient["Patient browser"]
    Staff["Staff browser"]
    React["React + TypeScript frontend"]
    FastAPI["FastAPI API"]
    Auth["Auth and patient/staff authorization"]
    Graph["LangGraph patient-support agent"]
    Safety["Emergency safety gate"]
    Tools["Deterministic tools"]
    Booking["Booking service"]
    Retrieval["FAQ retrieval"]
    Postgres["PostgreSQL + pgvector"]
    SMTP["Optional SMTP"]
    Trace["Optional LangSmith / OTLP"]

    Patient --> React
    Staff --> React
    React -->|HTTP and SSE| FastAPI
    FastAPI --> Auth
    FastAPI --> Graph
    Graph --> Safety
    Safety --> Tools
    Tools --> Booking
    Tools --> Retrieval
    Auth --> Postgres
    Booking --> Postgres
    Retrieval --> Postgres
    Booking -->|async confirmation email| SMTP
    FastAPI -.-> Trace
    Graph -.-> Trace
```

Key implementation areas:

- `src/doctorly/api/routes/`: FastAPI authentication, catalog, appointment, chat, preference, health, and staff routes.
- `src/doctorly/agents/`: LangGraph state, safety gate, tool-calling agent, and tool implementations.
- `src/doctorly/services/` and `src/doctorly/repositories/`: deterministic business logic and database queries.
- `src/doctorly/models/` and `alembic/`: SQLAlchemy entities and versioned schema migrations.
- `frontend/src/`: React patient and staff screens.
- `evals/`: PostgreSQL-backed baseline evaluation runner and cases.

## Requirements

- Python 3.12 or newer
- `uv`
- Node.js 20 or newer and npm
- Docker with Docker Compose for the local PostgreSQL/pgvector and Redis services

Redis is listed in the Compose stack, but application code does not currently consume it.

## Run locally

### Backend

1. Create `.env` from the example:

   ```powershell
   Copy-Item .env.example .env
   ```

2. Replace the placeholder JWT secret and model credentials. Generate a local secret with:

   ```powershell
   uv run python -c "import secrets; print(secrets.token_urlsafe(48))"
   ```

3. Start PostgreSQL and pgvector:

   ```powershell
   docker compose up -d db redis
   ```

4. Install dependencies and apply migrations:

   ```powershell
   uv sync --group dev
   uv run alembic upgrade head
   ```

5. Start the API:

   ```powershell
   uv run uvicorn doctorly.main:app --reload
   ```

The API is at `http://localhost:8000`; interactive docs are at `http://localhost:8000/docs`. `GET /health` is the liveness check and `GET /health/ready` checks database readiness.

To run the Compose API as well:

```powershell
docker compose up --build
```

For the local database, create a synthetic staff account only through a trusted development process or database provisioning. Public registration creates patient accounts and cannot assign the staff role.

### Frontend

```powershell
Set-Location frontend
npm ci
npm run dev
```

Open `http://localhost:5173`. The frontend uses `VITE_API_URL` and defaults to `http://localhost:8000`.

## Environment variables

The source of truth is `.env.example` and `src/doctorly/core/config.py`.

### Database and authentication

| Variable | Purpose |
|---|---|
| `DOCTORLY_DATABASE_URL` | SQLAlchemy/PostgreSQL database URL |
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | Local Compose database values |
| `DOCTORLY_JWT_SECRET_KEY` | JWT signing secret; use at least 32 bytes in production |
| `DOCTORLY_JWT_ACCESS_TOKEN_MINUTES` | Access-token lifetime; default is 30 minutes |
| `CORS_ORIGINS` | Comma-separated allowed frontend origins |

### LLM

| Variable | Purpose |
|---|---|
| `LLM_PROVIDER` | Configured provider name; Google Gemini is the default |
| `LLM_MODEL` | Model name |
| `DOCTORLY_LLM_TIMEOUT_SECONDS` | Provider timeout |
| `GEMINI_API_KEY` or `GOOGLE_API_KEY` | Gemini credentials |
| `OPENAI_API_KEY` | OpenAI credential if an integration is added and selected |
| `GROQ_API_KEY` | Groq credential if an integration is added and selected |
| `DOCTORLY_HOSPITAL_TIMEZONE` | Hospital-local timezone; default is `Asia/Karachi` |

OpenAI and Groq settings exist in the configuration, but the current provider implementation is Google-focused. Their full runtime support is not verified.

### Retrieval, tracing, and logging

| Variable | Purpose |
|---|---|
| `OTEL_SERVICE_NAME` | OpenTelemetry service name |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Optional OTLP/HTTP trace endpoint |
| `LANGSMITH_TRACING` | Enables LangSmith tracing when true |
| `LANGSMITH_API_KEY`, `LANGSMITH_PROJECT`, `LANGSMITH_ENDPOINT` | Optional LangSmith settings |
| `LANGSMITH_HIDE_INPUTS`, `LANGSMITH_HIDE_OUTPUTS` | Privacy controls for LangSmith |
| `LOG_LEVEL` | Structured application log level |

Tracing configuration exists. Exported trace contents and deployed privacy behavior are not verified.

### Email

| Variable | Purpose |
|---|---|
| `SMTP_HOST`, `SMTP_PORT` | SMTP server |
| `SMTP_USERNAME`, `SMTP_PASSWORD` | SMTP credentials |
| `SMTP_USE_TLS` | Enables TLS |
| `EMAIL_FROM` | Sender address |

Email delivery is optional; missing SMTP credentials disable sending.

## Load hospital data

All hospital data comes from files in `data/` (the fictional Beacon Medical hospital):

- `data/structured/`: branches, departments, doctors (with weekly schedule templates), lab tests and radiology services. These are loaded into tables and read by the agent's tools.
- `data/knowledge/`: markdown documents with front matter (policies, preparation guides, departments, branches). These are chunked by section, embedded and searched with hybrid (vector plus keyword) retrieval.

After migrations:

```powershell
uv run python -m doctorly.ingest --dry-run   # validate the files only
uv run python -m doctorly.ingest             # load everything
```

The loader validates every file before writing anything, upserts rows by their stable keys, generates availability slots for the next 6 weeks (`--weeks N`), and re-embeds only the chunks whose text changed. Re-run it after editing a file, and regularly (for example nightly) to roll the slot window forward. With Docker: `docker compose exec api python -m doctorly.ingest`. The first run downloads the local sentence-transformer model.

See [docs/data-and-retrieval-strategy.md](docs/data-and-retrieval-strategy.md) for the file formats, chunking and retrieval design.

## Tests

Run the backend unit and integration test suite:

```powershell
uv sync --group dev
uv run pytest
```

PostgreSQL integration tests require `TEST_DATABASE_URL`. Without it, database-dependent tests are skipped where implemented.

Example for local Compose PostgreSQL:

```powershell
$env:TEST_DATABASE_URL = "postgresql+psycopg://doctorly:doctorly@localhost:5432/doctorly"
uv run pytest
Remove-Item Env:TEST_DATABASE_URL
```

Use only a disposable test database or temporary schema. Integration tests should not target production data.

Run frontend checks:

```powershell
Set-Location frontend
npm ci
npm run lint
npm run build
```

GitHub Actions currently runs backend pytest, frontend lint and build, and a backend Docker image build. Image publishing and AWS deployment are not configured in the workflow.

## Baseline evaluation

`evals/run_baseline.py` runs the cases in `evals/cases.jsonl` against an isolated PostgreSQL schema and writes `evals/baseline.md`.

```powershell
$env:TEST_DATABASE_URL = "postgresql+psycopg://doctorly:doctorly@localhost:5432/doctorly"
$env:GEMINI_API_KEY = "<test-only-key>"
uv run python evals/run_baseline.py
Remove-Item Env:GEMINI_API_KEY
Remove-Item Env:TEST_DATABASE_URL
```

The evaluation creates synthetic patients and slots and drops its temporary schema after the run. A provider key and database access are required. Missing setup or provider quota/rate-limit failures are reported as setup/model errors rather than application pass/fail evidence.

The current eval report is not a reliable quality gate: the most recent checked report had provider/setup failures for most cases and only limited direct PASS results.

## Known limitations

- Cancellation and reschedule emails are not sent; only new bookings send a confirmation email.
- There is no cancellation cutoff: a patient can cancel or reschedule any appointment up to its start time.
- Staff manual booking and calendar management are not built.
- An audit-log viewer is not built.
- Email retry, outbox, and dead-letter handling are not built.
- A staff/dashboard view is not built.
- Redis is provisioned but not used by application code.
- The legacy staff-review database/routes still exist in source; they are not required for routine bookings and do not represent a patient-confirmation policy.

