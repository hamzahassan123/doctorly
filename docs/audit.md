# Doctorly Corrected Repository Audit

Date: 2026-12-14

This audit is source-grounded and does not replace runtime or deployment verification. Items labeled **executed** were checked with focused Python execution. Items labeled **from code reading** are conclusions from source inspection and have not been separately executed.

## Executive decisions

- Routine bookings require patient confirmation only; no staff approval is needed.
- Replace the separate intent router and `booking_node` with one tool-calling agent.
- Remove unnecessary `Protocol`, factory, and model-parser abstractions after the replacement is complete.
- Keep `interrupt()` only for patient confirmation of booking, cancellation, and rescheduling. It must not be used for staff approval of routine bookings.
- Emergency handling must remain a mandatory safety gate outside normal booking state and must cover booking mode, because booking mode can bypass the intent router.
- The roadmap is ordered around observability and safety before architectural replacement and feature expansion.

## Exact trace re-check

### “Do you have anything next week instead?”

**Evidence: executed and from code reading.**

After slots are listed, `booking_node` has `booking_active=True`, so `_route_initial_message` sends the message directly to `booking_node`; it skips the intent router.

The node first calls `_choose_slot`. The text contains no slot number, first/second/third word, or slot UUID, so no slot is selected.

It then calls the structured booking parser. The parser is not guaranteed to extract `specialty`, `doctor_name`, or next-week dates because it is an LLM extraction step. If it returns no specialty and no doctor name, the node evaluates:

```python
if extracted.specialty is None and extracted.doctor_name is None:
```

It does **not** evaluate `merged.specialty` and `merged.doctor_name`. Therefore, existing preferences in `booking_preferences` are ignored by this guard even if they were merged successfully.

A direct execution of the relevant branch with `extracted` set to `None/None` and `merged` set to `Cardiology/Dr Test` produced:

```text
extracted_specialty: None
extracted_doctor_name: None
condition_for_asking_doctor: True
merged_specialty: Cardiology
merged_doctor_name: Dr Test
response: Which doctor or specialty would you like to see?
```

This means the node can ask for the doctor or specialty again instead of continuing the search with the existing doctor/specialty preference.

Relevant code:

- `src/doctorly/agents/nodes.py::make_booking_node`
- `src/doctorly/agents/nodes.py::_choose_slot`
- `src/doctorly/agents/nodes.py::_booking_result`
- `src/doctorly/agents/graph.py::_route_initial_message`

### “What are the visiting hours?”

**Evidence: from code reading.**

Because booking mode bypasses FAQ routing, this message enters `booking_node`, not `make_faq_node`.

`_choose_slot` finds no slot selection. The booking parser has no visiting-hours preference, so it commonly extracts neither a specialty nor a doctor. The existing bug above therefore can cause:

```text
Which doctor or specialty would you like to see?
```

instead of an FAQ answer. FAQ retrieval is not consulted in this branch.

Relevant code:

- `src/doctorly/agents/graph.py::_route_initial_message`
- `src/doctorly/agents/nodes.py::make_booking_node`
- `src/doctorly/agents/nodes.py::make_faq_node`
- `scripts/data/hospital_kb.json`, `Visiting Hours and Visitor Policy`

### “Can you do it after 3 pm?”

**Evidence: executed.**

The text contains the digit `3`. `_choose_slot` runs before preference parsing and applies this regex:

```python
r"\b(?:option\s*)?(\d{1,2})\b"
```

It therefore extracts `3` and converts it to slot 3, not an afternoon preference or a post-3pm time filter.

The actual `_choose_slot` function was executed with three slots and returned:

```text
{'id': 'slot-3', 'doctor_name': 'C', 'specialty': 'Cardiology'}
```

The returned result is selection of slot 3 and then the confirmation prompt; it is not a time refinement. If fewer than three slots exist, `_choose_slot` returns no selection, and the text is then handled by the parser.

Relevant code:

- `src/doctorly/agents/nodes.py::_choose_slot`
- `src/doctorly/agents/nodes.py::make_booking_node`
- `src/doctorly/schemas/agent.py::BookingPreferences.time_of_day`

### “Ok” after picking a slot

**Evidence: from code reading.**

When `pending_booking_slot` already exists and the latest text is not a confirmation, `_choose_slot` also runs.

For “ok”:

- `_choose_slot` returns `None`.
- `_is_confirmation` returns `False`.
- The node does not book the slot.
- It responds: “Please choose one of the numbered available slots, or say cancel booking to stop.”

In the “slots listed, not yet picked” state, “ok” behaves the same way and is not converted into a selection or confirmation.

Relevant code:

- `src/doctorly/agents/nodes.py::_is_confirmation`
- `src/doctorly/agents/nodes.py::_choose_slot`
- `src/doctorly/agents/nodes.py::make_booking_node`

## Emergency detection re-check

### Direct runtime results

**Evidence: executed.**

The following direct calls to `is_emergency` and `mentions_symptom_or_pain` produced:

```text
"I think I'm having a heart attack" False False
"I took an overdose" False False
"my child swallowed poison" False False
```

The existing pattern list contains chest pain, breathing difficulty, bleeding, stroke, seizure, unconsciousness, allergy, severe pain, and some multilingual terms. It does not contain the phrases `heart attack`, `overdose`, or `poison` in these messages.

Relevant code:

- `src/doctorly/agents/safety.py::is_emergency`
- `src/doctorly/agents/safety.py::mentions_symptom_or_pain`
- `src/doctorly/agents/safety.py::_EMERGENCY_PATTERNS`

### Emergency message during booking

**Evidence: from code reading.**

Before booking mode is entered, `_route_initial_message` checks `is_emergency` and bypasses booking for a matching phrase. It then calls `emergency_node`.

However, once `booking_active=True`, `_route_initial_message` checks booking state **after** only the emergency regex. The regex misses many urgent phrases, including the heart-attack, overdose, and poisoning examples. Those missed messages enter `booking_node` instead of a safety node. Therefore, booking mode skips the model intent router and has no complete emergency check around all message paths.

The existing state may remain partially active because the emergency response does not deliberately clear `booking_active`, `booking_slots`, or `pending_booking_slot`. The target implementation should use a safety gate that returns before booking tools and clears or suspends booking state.

Relevant code:

- `src/doctorly/agents/graph.py::_route_initial_message`
- `src/doctorly/agents/nodes.py::emergency_node`
- `src/doctorly/agents/nodes.py::make_booking_node`

### Emergency message during pending staff review

**Evidence: from code reading.**

While `conversation.review_status == "pending_review"`, `send_conversation_message` rejects the request with HTTP `409` before graph execution.

An emergency message in this state does not reach `is_emergency`, `_route_initial_message`, or an emergency response. It receives the pending-review conflict instead.

The routine staff-review interrupt must be removed. `interrupt()` remains acceptable for a patient’s explicit confirmation of booking, cancellation, or rescheduling. The patient confirmation interrupt must not be converted into staff approval.

Relevant code:

- `src/doctorly/api/routes/chat.py::send_conversation_message`
- `src/doctorly/api/routes/staff.py::resume_booking_review`
- `src/doctorly/agents/nodes.py::make_booking_node`

## Memory isolation

**Evidence: from code reading.**

No memory is shared across conversations.

Each `Conversation` has a separate unique `thread_id`. LangGraph checkpoints are keyed by that thread ID. Conversation messages are stored as rows tied to one `conversation_id`. The agent receives prior messages or graph state only through the current thread.

Starting a new conversation creates a new thread and does not seed it with another conversation’s messages or booking state. The repository can list and reopen prior conversations, but it does not merge them into agent context.

A patient-wide memory layer does not currently exist.

Relevant code:

- `src/doctorly/models/entities.py::Conversation`
- `src/doctorly/models/entities.py::ConversationMessage`
- `src/doctorly/repositories/conversations.py::ConversationRepository`
- `src/doctorly/api/routes/chat.py::_run_graph`
- `src/doctorly/main.py` `AsyncPostgresSaver` setup

## Classification summary

| Area | Corrected status | Evidence |
|---|---|---|
| Patient chat | **Needs improvement** | SSE persistence is usable, but active booking context can override FAQ routing and poor regex parsing affects slot selection. |
| FAQ | **Needs improvement** | Retrieval is implemented, but FAQ routing is bypassed while booking mode is active. |
| Doctor/slot search | **Good** | Doctor and slot repositories and routes work for the current scope. |
| Routine booking | **Partial** | Core booking, idempotency, and slot locking exist. Confirmation UX and active-booking context need replacement. |
| Appointment status | **Partial** | Listing exists; patient cancellation/reschedule lifecycle is absent. |
| Emergency handling | **Not adequate** | The fixed regex misses clear high-risk inputs and pending-review or active-booking paths are unsafe. |
| Staff list/flag/cancel | **Partial** | Basic queue, flag, and cancel are implemented; search, filtering, pagination, history, and calendar are incomplete. |
| Staff review | **Replace/remove** | Routine staff approval must not remain in the booking workflow. |
| Agent orchestration | **Needs replacement** | Separate router and booking node are over-specific and bypass safety/routing in booking mode. |
| Memory | **Partial** | Conversation-local checkpoint and message memory exist, with no deliberate cross-conversation memory policy. |
| Reliability | **Partial** | Retry and conflict handling exist; durable jobs and transactional outbox are absent. |
| Tracing/logging | **Partial** | JSON logs and optional tracing exist, but operational correlation and verification need work. |
| Tests/evaluation | **Needs improvement** | Unit and integration tests exist, but baseline and full model evaluation suites are incomplete. |

## Gap table

| Gap | Current state | Weakness | Fix | Risk | Priority |
|---|---|---|---|---|---|
| Emergency detection | Regex-only | Misses heart attack, overdose, poisoning, and many variants | Expand reviewed rules, add deterministic emergency gate and emergency golden suite | Severe; unsafe guidance or missed urgent escalation | P0 |
| Booking-mode routing | Active booking bypasses router | FAQ and emergency handling are bypassed inconsistently | Safety gate first, then one tool-calling agent with bounded conversation context | Wrong booking state or missed emergency | P0 |
| Slot-number parsing | `_choose_slot` regex matches arbitrary digits | “after 3 pm” is interpreted as slot 3 | Tool arguments must distinguish date/time intent from slot selection; selection IDs only | Wrong slot selected | P0 |
| Next-week preference merge | Guard checks `extracted`, not `merged` | Existing preferences are discarded in a false missing-preference check | Merge preferences first; guard on merged preferences or ask only when both remain missing | Repeated questions and lost booking context | P1 |
| Staff review interrupt | Present for routine booking | Adds unnecessary approval and blocks emergency messages | Remove routine staff approval; keep interrupt only for patient confirmation/cancel/reschedule | Operational delay and unsafe review state | P0 |
| `ok` handling | Not recognized | User receives repeated selection prompt | Accept context-specific affirmative responses or clarify slot selection explicitly | Booking abandonment | P1 |
| Patient appointment lifecycle | Booking and list mostly implemented | Cancel/reschedule missing | Add patient-owned cancel/reschedule tools and deterministic services | Stale appointments and no self-service | P1 |
| FAQ context switching | FAQ works outside active booking | Active booking blocks FAQ routing | Add FAQ tool and route based on tool call/context | Wrong assistant mode | P1 |
| Conversation memory | Checkpoint and message history exist | No bounded summary or cross-turn policy | Add explicit short-term memory and later patient-consented memory policy | Context loss or sensitive accumulation | P2 |
| Staff features | Basic queue exists | No search, filter, pagination, history, or calendar | Build read-only and operational staff workflows incrementally | Poor usability and scalability | P2 |
| Reliability | SMTP task is in-process | Delivery and retries are not durable | Add outbox/queue/worker | Lost confirmations | P1 |
| Tracing | Optional LangSmith/OpenTelemetry | No verified deployment, redaction policy, or dashboards | Add trace correlation and operational tracing policy | Slow incident diagnosis and PII risk | P1 |
| Evaluation | Unit tests exist | No baseline or full quality gate | Add deterministic baseline first, then model and retrieval evals | Silent regressions | P1 |

## Over-engineered or redundant code to remove

- `RouteDecision`, `make_router_node`, `route_from_decision`, `StructuredRouter`, and the separate intent-router graph branch should be removed after replacement by the tool-calling agent.
- `BookingPreferences`, `StructuredBookingParser`, and the large `make_booking_node` factory should be replaced by explicit tool argument schemas and deterministic tool implementations.
- `manual_review_required`, `needs_staff_review`, staff review interrupts, pending-conversation review endpoints, and review UI methods are no longer needed for routine bookings. They may be removed only after migration/testing confirms no approved workflow depends on them.
- `SessionFactory`, `retrieval_factory`, `router_model`, and `preferences_model` injection are testing/compatibility seams. Keep only a simple session or repository dependency pattern when tests need it; remove factory wrappers that have no real second implementation.
- The legacy `/chat` endpoint and conversation SSE endpoint can coexist temporarily, but they should share the same agent implementation and be documented or consolidated.
- Redis and `IngestionJob` remain deferred because no queue or ingestion worker consumes them.
- The `IngestionJob` model should not gain a worker before there is a real asynchronous ingestion requirement.

## Roadmap

### 1. Tracing

- Add request, conversation, tool-call, provider, and booking correlation IDs.
- Record phase boundaries and failures without raw symptoms or PII.
- Verify OpenTelemetry and optional LangSmith behavior in deployed-like environments.
- Add sensitive-data redaction tests.

**From code reading:** tracing configuration is optional and runtime collection/export is unverified.

### 2. Baseline evals

- Create small deterministic fixtures for emergency, slot selection, FAQ, confirmation, cancel, and reschedule messages.
- Establish pass/fail tests before replacing agent code.
- Cover the exact failing cases: “next week,” “visiting hours,” “after 3 pm,” and “ok.”
- Add non-emergency phrases to catch false positives.

**Executed:** the emergency three-case baseline and `_choose_slot("can you do it after 3 pm")` were checked directly.

### 3. Emergency safety

- Expand reviewed emergency phrases and multilingual rules for heart attack, overdose, poisoning, and children.
- Add a mandatory pre-agent safety gate that cannot be bypassed by booking state or pending conversations.
- Ensure pending-review state does not block emergency processing.
- Use fixed reviewed emergency text and an explicit escalation response.
- Build a false-negative and false-positive golden suite.

**From code reading:** the current regex misses three clear high-risk examples and pending booking-review state blocks chat messages.

### 4. Tool-calling agent

- Replace `make_router_node`, `make_booking_node`, and the separate graph routing branch with one tool-calling agent.
- Add explicit tools for FAQ retrieval, doctor/slot search, slot selection, booking, cancel, and reschedule.
- Keep patient confirmation with `interrupt()` for booking, cancellation, and rescheduling.
- Remove routine staff approval and `manual_review_required`/`needs_staff_review`.
- Remove unused `Protocol`, parser, and factory abstractions once tests prove the replacement.
- Tool calls must be deterministic for identity and authorization; the LLM supplies intent and arguments only.

### 5. Appointment lifecycle

- Implement patient-owned cancellation and rescheduling as deterministic services.
- Add atomic slot checks and slot release/replace operations.
- Preserve idempotency and booking-request conflict protection.
- Add confirmation interrupts and route `patient_id` only from authentication.
- Add lifecycle transition tests and concurrency tests.

### 6. Conversation and FAQ

- Fix active-conversation context switching so FAQ questions use the FAQ tool.
- Rework preference merging so existing doctor/specialty/date/time preferences survive refinements.
- Replace arbitrary digit parsing with exact slot UUID or explicit slot-selection tool arguments.
- Add bounded conversation context and replay-safe message handling.
- Add FAQ citations or sources in UI responses.

### 7. Reliability

- Add transactional outbox or a managed queue for email and other external work.
- Add retries, dead-letter handling, reconciliation, and operational metrics.
- Verify integration tests against PostgreSQL and pgvector.
- Add provider timeout/fallback policies and safe degradation.

### 8. Audit log after reliability

- Implement an auditable event stream for booking, cancellation, reschedule, confirmation, tool failures, and staff actions.
- Add audit filtering and read-only staff access after the reliable event model exists.
- Define actor, target, action, details, and created-time conventions consistently.
- Prevent raw symptoms, names, phone numbers, or tokens in audit details.

### 9. Memory

- Keep conversation-local memory as the default.
- Add explicit bounded summary or window rules rather than unlimited message accumulation.
- Do not add patient-wide memory until tenant isolation, retention, consent, and deletion are defined.
- Test that reopening or creating conversations does not leak state across threads.

### 10. Staff features

- Add server-side staff search, filtering, pagination, and sorting.
- Add manual booking only after appointment lifecycle and patient lookup are complete.
- Add patient detail and appointment history.
- Add calendar/schedule aggregation.
- Remove pending staff booking-review workflows for routine appointments.

### 11. Rule-based flagging for staff

- Add deterministic rule-based flagging after staff features are stable.
- Initial flags may include repeated cancellations, slot conflicts, urgent-review escalation, or manually selected risk indicators.
- Rule reasons and matched fields must be auditable and explainable.
- Do not use the LLM to decide authorization or create the patient’s profile/identity.

### 12. Dashboard

- Add staff queue, appointment, audit, and operational summary views.
- Add paginated list views and actionable filters.
- Show only the minimum patient details required for operations.
- Add calendar or day-planner view after the read APIs exist.

### 13. Full evals

- Create held-out routing/tool-use, FAQ retrieval, emergency, booking, cancellation, and reschedule datasets.
- Measure false emergency negatives, false positives, tool precision/recall, wrong-slot prevention, retrieval precision/recall, and confirmation compliance.
- Run golden evals in CI and require promotion thresholds.
- Re-run provider/model changes against the same suite.

### 14. Docs

- Document request flows, tool contracts, confirmation interrupts, emergency policy, memory boundaries, audit data, and retention.
- Add deployment and migration instructions.
- Remove stale staff-review and intent-router documentation.
- Include operational runbooks for tracing, email, LLM outage, and database rollback.

## Platform gaps and dependencies

- Authentication and role enforcement are implemented and should be retained.
- Data access is repository-based and patient-owned in core workflows.
- Schema changes must continue through Alembic.
- `PostgresSaver` requires PostgreSQL in production.
- Redis should remain absent until an actual queue/cache consumer exists.
- OpenTelemetry/LangSmith collection and PII policy must be verified before enabling trace content for real conversations.
- Staff provisioning remains external until a secure staff administration workflow is designed.

## Verification note

The following were directly executed:

- Three emergency detection phrases through `is_emergency` and `mentions_symptom_or_pain`.
- The `extracted` versus `merged` branch using the relevant values.
- `_choose_slot("can you do it after 3 pm", slots)` using the actual function in the selected Python environment.

The following are marked **from code reading**:

- “Next week” after re-entering `_choose_slot` and parser behavior in a full graph context.
- “What are the visiting hours?” routing and response behavior.
- “Ok” after slot selection.
- Emergency behavior during booking and pending review.
- Cross-conversation memory isolation.
