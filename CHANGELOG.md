# Changelog

## Situational Policy Rules
- Loan rate cuts for customers of less than 6 months go to human review.
- Discounts above 100 bps that cite a competitor need the reference of a written offer.
- Fees blamed on the bank go to human review and, if waived, don't count towards limits.
- The third waiver of the same fee type in 12 months comes with a tip for avoiding it.
- Temporary credit limits end after 30 days and the previous limit returns.
- Approved credit limit changes now update the account instead of only being recorded.
- Fee types are normalized, so "Overdraft fee" and "overdraft" share one history.

## Faster Agent and Conversations
- The server runs all read-only checks up front, so a request takes one or two model calls instead of five or six.
- Added conversations: customers can accept a counter-offer or answer a question without starting over.
- Added a 24-case live evaluation (`scripts/run_live_evals.py`) with run-to-run comparison.

## Agent Reliability
- Moved the agent loop into one shared module (`app/agents/decision_session.py`); the Groq, Gemini and Anthropic files are now thin adapters.
- Policy checks, offers and execution use only the original request and database state (`app/agents/assessment.py`). Model-supplied amounts, IDs and evaluations are ignored.
- Each request can execute or escalate at most once. An LLM failure after an action returns that action instead of a retryable error.
- Every `escalated` outcome now has a tracked case, including when the agent hits its turn limit or stops early.
- Added `counter_offer` and `needs_information` outcomes in place of a misleading `denied`.
- Replies that state unsupported figures or claim an unperformed action are replaced with a standard message and noted in the trace.
- Fixed reviewer approval of credit increases, which set a hardcoded 50,000 limit. Cases without usable terms now require an override.
- Loan requests must identify the loan, so the principal threshold can't be skipped.

## Reliability and UX Improvements
- Added a public database readiness endpoint (`/api/ready`) for container and orchestration probes.
- Added unknown-customer validation before `/api/decide` starts LLM or idempotency processing.
- Added a customer-message character counter and deterministic payload idempotency keys in the dashboard.

## Phase 3 — HITL & Audit Demonstration
- **Pattern-based PII masking (`app/security/sanitizer.py`)**: Added reversible masking for selected identifier patterns before LLM processing. This is a demo safeguard, not comprehensive detection or PCI-DSS compliance.
- **Tamper-evident audit chain (`app/security/audit.py`)**: Linked action records with SHA-256 hashes and added a verification endpoint (`/api/audit/verify`). The hash chain is not immutable or independently anchored.
- **Human-in-the-Loop (HITL) Queue & Cockpit**: Added asynchronous underwriter escalation queue (`/api/escalations`) and review mechanism (`/api/escalations/{case_id}/review`) allowing human officers to approve, override, or reject exceptions with auto-execution.
- **Double-Entry General Ledger (`app/accounting/ledger.py`)**: Integrated financial accounting primitives enforcing $\sum \text{Debits} == \sum \text{Credits}$ for all fee waivers and retention credits.
- **API Request Idempotency**: Added `Idempotency-Key` header handling on `/api/decide` to prevent duplicate fee waivers and execution replays.
- **Deterministic policy-boundary tests (`tests/test_red_teaming.py`)**: Added 10 synthetic scenarios that check selected policy limits and escalation behavior. They do not measure general prompt-injection resistance.
- **Offline test runner (`scripts/run_evals.py`)**: Added a runner for the local pytest suite and its test-count report.
- **Three-Portal Dashboard UI**: Upgraded frontend with Customer Intake Terminal, Underwriter Cockpit, and Cryptographic Audit Inspector.

## Phase 2
- Vector RAG: replaced Phase 1's keyword-count retrieval with TF-IDF + cosine similarity over policy documents (`app/rag.py`).
- Retention offers: added `data/policies/retention_offer.yaml` with automatic escalation for full exits and delinquency.
- Multi-provider support: added Groq as third free LLM provider.
- Test suite & CI: added pytest suite and GitHub Actions workflow.

## Phase 1
- Initial architecture: SQLite customer data, deterministic policy engine, specialized agent dispatch, and ledger-console dashboard.
