# Interview notes

These notes explain the implementation choices visible in the current source. “Not verified” means the behavior was not checked through deployed or end-to-end runtime execution.

## Agent flow

**Problem:** The assistant needs to answer hospital FAQ questions and perform only validated appointment operations without letting model text choose identity or authorization.

**Choice made:** One LangGraph tool-calling flow first runs the safety gate, then gives the model bounded conversation context and structured state. FAQ and appointment operations are separate tools; appointment identity comes from injected authenticated state.

**Alternative rejected:** A separate intent router plus a large booking node. This was replaced in the active graph because routing branches can bypass FAQ or safety behavior and booking preferences can become inconsistent.

**Trade-off:** Tool calling is more maintainable and traceable, but provider output and tool-call quality remain model-dependent. The graph limits tool steps, and tool arguments are validated.

**Verification:** The graph and tool definitions were checked in source. End-to-end provider routing is not verified by a successful complete eval run.

## Emergency detection

**Problem:** Urgent medical or safety language must bypass normal booking/FAQ behavior and receive fixed guidance.

**Choice made:** A mandatory safety gate runs before the normal agent. It uses reviewed regex patterns, then a structured model classifier for phrases not matched by rules. If classification fails, it can caution rather than silently returning normal routing. The returned emergency response is fixed, with no diagnosis or LLM-generated medical advice.

**Alternative rejected:** Using only the model or only regexes. The model alone is not deterministic enough, while regex alone misses many variants and language forms.

**Trade-off:** Reviewed patterns are fast and predictable but cannot cover every emergency phrase. The model classifier improves coverage but can fail or be unavailable. The system is not a substitute for emergency services.

**Verification:** Some direct safety checks and a baseline report were reviewed. Deployed and complete-language accuracy are not verified.

## Tool calling and confirmation

**Problem:** The model can be useful for interpreting a request, but it must not decide authorization or claim an appointment existed unless the database service confirmed it.

**Choice made:** Tools for FAQ search and real-slot lookup return structured data. `book_appointment` requires the slot to have been offered, then calls `interrupt()` and resumes only with an exact patient confirmation, conversation ID, and slot ID. `BookingService` performs availability and idempotency checks and reports success only after the database commit.

**Alternative rejected:** Letting typed “yes” text or the model directly create an appointment. The code instead requires a confirmation resume action and checks the pending slot.

**Trade-off:** The extra confirmation step prevents accidental bookings but adds graph and frontend complexity. Typed “yes” is intentionally not booking authorization.

**Verification:** Tool and route code were checked. A complete successful confirmation browser flow is not verified.

## Memory and consent

**Problem:** Repeated conversations should not silently accumulate sensitive patient-wide memory or leak state across users.

**Choice made:** Each conversation has a separate LangGraph thread and stored message history. The default memory boundary is the current conversation. Three preference types can be saved only after the patient explicitly confirms. Preferences can be listed or deleted through patient-authenticated routes.

**Alternative rejected:** Automatically storing all conversation text or creating patient-wide memory with no consent and deletion policy.

**Trade-off:** Conversation-local memory protects isolation but gives less continuity across conversations. Preference storage is bounded and explicit, but it has only a small allowed set of values.

**Verification:** The conversation, checkpoint, and preference code was inspected. Cross-conversation and deletion behavior is not end-to-end verified.

## Tracing and privacy

**Problem:** Diagnosing agent/provider failures needs operational context without storing unnecessary prompts, symptoms, secrets, or patient identifiers.

**Choice made:** Structured JSON logs redact emails, phone-like values, bearer tokens, and authorization strings. FastAPI can export OTLP spans and LangSmith tracing can be enabled separately, with input and output hiding enabled by default.

**Alternative rejected:** Always-on prompt tracing or raw trace/log data for real conversations.

**Trade-off:** Redaction lowers privacy risk and sensitive-data exposure, but it also removes useful debugging detail. Trace output, formatting, and retention still need a verified policy.

**Verification:** Logging and tracing configuration was checked in source. Real OTLP/LangSmith export and a deployed PII audit are not verified.

## Flagging

**Problem:** Staff need to notice potentially unusual or urgent appointments while preserving deterministic, explainable rules.

**Choice made:** `BookingService` deterministically flags repeated bookings within 24 hours or bookings made after the emergency safety gate fired. `is_flagged` and `flag_reason` are stored on the appointment; staff can list and manually set or clear flags.

**Alternative rejected:** Asking the LLM to classify risk or decide authorization.

**Trade-off:** The initial rules are explainable and do not grant the model booking authority, but they do not provide a complete risk model. Manual staff flags and rule labels need filtering and audit review improvements.

**Verification:** Booking-service and staff-update code was checked. Operational staff UX and rule false-positive rates are not verified.
