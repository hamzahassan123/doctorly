# Doctorly: standing rules

Doctorly is an existing hospital OPD appointment app (FastAPI, SQLAlchemy, Postgres/pgvector, LangGraph, React). Improve it incrementally as an Applied AI Engineering portfolio project. Do not rebuild it.

Working protocol, for every task:
1. Read the relevant code first. Never assume a feature is missing or working.
2. Before editing, explain the problem, the solution, the files to change, side effects and how you will test it. Then stop and wait for my approval.
3. Implement only what was approved.
4. Run the tests, frontend lint and build. Report real output.
5. Summarize changes, design decisions, trade-offs and open issues.

Engineering rules:
- Keep good existing code. Reuse services and repositories; do not duplicate logic.
- Add a dependency only if you can say what it solves and what the alternative was.
- Business rules live in deterministic services. The LLM calls tools; it never writes SQL or decides authorization.
- patient_id always comes from the authenticated user, never from model output.
- Never claim a booking, cancellation or reschedule succeeded unless the service confirmed it.
- The assistant never diagnoses. Emergency guidance comes from reviewed fixed text.
- Routine bookings need patient confirmation only, not staff approval.
- No real patient data. No symptoms, names or contact details in logs or traces.
- Schema changes go through Alembic.

Code style:
- Write the simplest code that meets the requirement. I must be able to explain every file in an interview.
- No new Protocol, base class, generic type, factory or wrapper unless there are two real uses today, or a test needs it. Say why before adding it.
- Prefer plain functions and direct calls. A request should be traceable: route -> agent -> tool -> service -> repository.
- Keep functions short with clear names. Comment why, not what.
- After each change, walk me through one request file by file.