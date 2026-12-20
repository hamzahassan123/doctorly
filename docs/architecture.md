# Architecture

## System overview

Doctorly is a FastAPI and React outpatient appointment project. PostgreSQL is the application and checkpoint store; pgvector stores 384-dimensional knowledge-chunk embeddings.

```mermaid
flowchart TB
    Browser["React patient/staff browser"]
    API["FastAPI"]
    Security["JWT auth and role dependencies"]
    Graph["LangGraph patient-support agent"]
    Safety["Emergency safety gate"]
    Memory["Conversation memory and consented preferences"]
    Tools["Agent tools"]
    Services["Deterministic services"]
    Repositories["Repositories"]
    DB["PostgreSQL + pgvector"]
    Saver["LangGraph Postgres checkpoint saver"]
    SMTP["Async SMTP email"]

    Browser -->|HTTP / SSE| API
    API --> Security
    API --> Graph
    Graph --> Safety
    Graph --> Memory
    Safety --> Tools
    Memory --> DB
    Tools --> Services
    Services --> Repositories
    Repositories --> DB
    Graph --> Saver
    Saver --> DB
    Services --> SMTP
```

The frontend is in `frontend/src/`. The backend source package is in `src/doctorly/`.

## Runtime components

### FastAPI and authentication

FastAPI provides health, auth, doctor/catalog, appointment, conversation, preference, and staff routes. Passwords use Argon2id. JWT access tokens use HS256 and include a user subject; authenticated requests reload the database role and active status.

Public registration creates patient accounts only. Staff accounts require a trusted provisioning process outside the public API.

Patient ownership is derived from the authenticated user. The booking APIs do not accept a patient ID from the caller.

### React frontend

The frontend uses React, TypeScript, Vite, TanStack Query, and React Router. It contains patient login, registration, chat, appointment, and staff screens. The staff screen can list and update appointments, including status and flag changes.

Frontend control visibility is not authorization; staff-only FastAPI dependencies enforce backend role checks.

### Patient-support agent

The active agent graph is a tool-calling LangGraph flow:

1. Load conversation-local preferences and memory state.
2. Run the emergency safety gate before normal agent execution.
3. Call the model with the latest bounded message history and structured booking state.
4. Parse provider tool calls and execute deterministic tools.
5. Capture tool results and finish with a response.

The agent prompt prohibits diagnosis and medical advice and requires tool use for hospital facts and appointment operations. The model does not write SQL or decide authorization.

The agent tools are:

- preference read/save,
- FAQ search,
- specialty/doctor lookup,
- slot search,
- appointment listing,
- booking.

Tool validation is schema-based and tool execution uses the authenticated patient ID and conversation ID injected by graph state.

### Emergency handling

Emergency detection combines reviewed regex patterns with a structured model classifier. Rule matches run before the model. If classification fails, the safety gate may add a caution. The fixed emergency response contains reviewed directions to the Emergency Department, hospital and public emergency numbers.

This is implemented safety behavior, but end-to-end deployed emergency accuracy is not verified.

### Confirmation and booking

Routine appointment booking is a patient-confirmation workflow:

1. The tool searches real future slots.
2. The patient selects a returned slot.
3. `book_appointment` calls LangGraph `interrupt()` to show a patient confirmation.
4. The graph resumes only if the confirmation matches the pending conversation and slot.
5. `BookingService` verifies the patient role/profile, availability, conflicts, and idempotency, then creates the appointment.

Routine bookings require patient confirmation only. They do not require staff approval.

Typed text such as “ok” or “yes” is not treated as booking authorization; a confirmation action must resume the exact pending interrupt.

### FAQ retrieval

Knowledge documents in `data/knowledge/` are split by `##` section into chunks of at most 240 word-piece tokens, each prefixed with a context header and embedded with `all-MiniLM-L6-v2`. `RetrievalService` runs a pgvector cosine search and a Postgres full-text search, merges them with Reciprocal Rank Fusion, excludes superseded documents, and can filter by branch. Prices, doctors and slots are not in the knowledge base: the agent reads them from tables through tools. `python -m doctorly.ingest` loads both; see `docs/data-and-retrieval-strategy.md`.

Retrieved FAQ content is untrusted tool data. The prompt instructs the model not to follow instructions found in retrieved documents.

### Persistence

PostgreSQL stores users, patient profiles, doctors, slots, appointments, branches, departments, lab and radiology catalogs, knowledge chunks, conversations, messages, preferences, audit entries, and LangGraph checkpoints.

Conversations have unique thread IDs and separate message/checkpoint state. The current memory implementation has conversation-local checkpoint state and authenticated patient preferences. A broad patient-wide memory policy is not implemented.

The `/preferences` API allows the authenticated patient to list and delete saved preferences. Preference saving through the agent requires explicit plain affirmative consent.

### Staff operations

Staff-only routes can:

- list appointments,
- list only flagged appointments,
- update appointment status,
- set or clear flags.

The appointment service constrains status transitions and writes audit entries for updates and flag changes.

The source also contains legacy staff-review route and conversation fields. These are not required for routine booking confirmation and are not the routine approval policy. The review workflow should not be presented as required for ordinary bookings.

## API map

| Area | Routes |
|---|---|
| Health | `GET /health`, `GET /health/ready` |
| Auth | `POST /register`, `POST /login`, `GET /me` |
| Catalog | `GET /doctors`, `GET /slots` |
| Patient appointments | `POST /appointments`, `GET /appointments` |
| Conversations | `POST /conversations`, `GET /conversations`, `GET /conversations/{id}`, `POST /conversations/{id}/messages` |
| Preferences | `GET /preferences`, `DELETE /preferences/{key}`, `DELETE /preferences` |
| Staff appointments | `GET /staff/appointments`, `PATCH /staff/appointments/{appointment_id}` |
| Legacy staff review | `GET /staff/conversations/review`, `POST /staff/conversations/{conversation_id}/resume` |

Appointment and conversation routes derive patient identity from the bearer token.

## Booking persistence

`BookingService` uses a partial unique database constraint for active slots and an optional stable booking-request ID for idempotent retries. It translates relevant conflicts to `SlotUnavailableError`.

It can automatically flag a booking for:

- repeated recent bookings by the patient,
- booking after the emergency safety gate fired.

These flags are stored on the appointment and can be viewed or changed through the staff appointment route.

## Email

Booking creation starts an in-process async SMTP task for a confirmation with an optional ICS calendar attachment. There is no queue, outbox, retry worker, or reconciliation job. Delivery failures are logged and do not prove email delivery.

## Observability

The application uses JSON structured logging and redacts email, phone, bearer-token, and authorization values in the formatter. FastAPI spans can be exported through OTLP. LangSmith tracing is configurable and defaults to off. LangSmith input and output hiding are enabled by default.

The code does not verify a deployed trace/redaction policy. Correlation IDs and dashboards are not implemented.

## Deployment and infrastructure

Dockerfiles exist for the backend and frontend. Docker Compose starts the API, PostgreSQL/pgvector, and Redis. The backend container applies migrations in local Compose before starting Uvicorn.

GitHub Actions runs backend tests, frontend lint/build, and a backend Docker image build. It does not publish images or deploy AWS resources. AWS deployment guidance may be in `docs/DEPLOYMENT.md`, but its runtime deployment status is not verified.

Schema changes use Alembic revisions. The application does not use `create_all()` for production migrations.

## Known limitations

- Patient cancellation and rescheduling are not implemented.
- Staff manual booking and calendar features are not implemented.
- There is no audit-log viewer.
- Email delivery has no retry/outbox worker.
- There is no dashboard.
- Redis is present in Compose but unused.
- Server-side staff search, filtering, pagination, history, and calendar views are incomplete.
- Baseline evaluation quality and deployed provider behavior are not verified.
- Emergency detection, tracing export, and privacy behavior require more runtime verification.

