"""SQLite data layer for customer data, cryptographic audit ledger, and general ledger.

Supports:
- Mock customer data (customers, accounts, loans, fee_waivers).
- Cryptographically chained audit ledger (SHA-256 hash chain preventing tampering).
- Double-entry General Ledger journal entries.
- Human-in-the-Loop (HITL) escalation queue for underwriters.
- Idempotency records.
"""
import datetime
import json
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path

from app.config import DATABASE_PATH
from app.security import audit

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    customer_id TEXT PRIMARY KEY,
    full_name TEXT NOT NULL,
    tier TEXT NOT NULL CHECK(tier IN ('platinum','gold','silver','standard')),
    credit_score INTEGER NOT NULL,
    account_status TEXT NOT NULL DEFAULT 'active',
    relationship_start_date TEXT NOT NULL,   -- ISO date
    has_active_delinquency INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS accounts (
    account_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(customer_id),
    account_type TEXT NOT NULL,      -- checking, savings, credit_card
    balance REAL NOT NULL DEFAULT 0,
    credit_limit REAL,
    current_utilization_pct REAL,
    opened_date TEXT NOT NULL,
    missed_payments_last_6mo INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS loans (
    loan_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(customer_id),
    loan_type TEXT NOT NULL,         -- personal, auto, mortgage
    principal REAL NOT NULL,
    current_rate REAL NOT NULL,
    origination_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active'
);

CREATE TABLE IF NOT EXISTS fee_waiver_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL REFERENCES customers(customer_id),
    fee_type TEXT NOT NULL,
    amount REAL NOT NULL,
    waived_on TEXT NOT NULL          -- ISO date
);

CREATE TABLE IF NOT EXISTS action_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    action_type TEXT NOT NULL,
    details TEXT NOT NULL,           -- JSON blob
    executed_on TEXT NOT NULL,       -- ISO timestamp
    outcome TEXT NOT NULL,           -- executed | escalated | denied
    prev_hash TEXT NOT NULL DEFAULT '0000000000000000000000000000000000000000000000000000000000000000',
    record_hash TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS general_ledger_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    transaction_id TEXT NOT NULL,
    account_name TEXT NOT NULL,
    debit REAL NOT NULL DEFAULT 0.0,
    credit REAL NOT NULL DEFAULT 0.0,
    timestamp TEXT NOT NULL,
    description TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS escalation_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT UNIQUE NOT NULL,
    customer_id TEXT NOT NULL,
    request_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', -- pending | approved | rejected | overridden
    reasons TEXT NOT NULL,                 -- JSON array
    context TEXT NOT NULL,                 -- JSON object
    requested_value REAL,
    created_at TEXT NOT NULL,
    reviewed_at TEXT,
    reviewer_decision TEXT,
    reviewer_notes TEXT,
    overridden_terms TEXT                  -- JSON object
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    idempotency_key TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    response_body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'completed'
);

CREATE TABLE IF NOT EXISTS temporary_limits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    previous_limit REAL,             -- restored when the increase ends
    temporary_limit REAL NOT NULL,
    reverts_on TEXT NOT NULL,        -- ISO date
    status TEXT NOT NULL DEFAULT 'active' -- active | reverted | superseded
);

CREATE TABLE IF NOT EXISTS conversations (
    conversation_id TEXT PRIMARY KEY,
    request TEXT NOT NULL,           -- JSON, with PII masked
    decision TEXT NOT NULL,          -- JSON, the latest decision
    status TEXT NOT NULL,            -- open | processing | closed
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


# FULL survives power loss. Only the tests, whose databases are thrown away,
# change this.
SYNCHRONOUS = "FULL"


@contextmanager
def get_conn():
    Path(DATABASE_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATABASE_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA secure_delete = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute(f"PRAGMA synchronous = {SYNCHRONOUS}")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_schema():
    with get_conn() as conn:
        conn.executescript(SCHEMA)
        # Handle migration if action_ledger exists without hash columns
        cols = [col["name"] for col in conn.execute("PRAGMA table_info(action_ledger)").fetchall()]
        if "prev_hash" not in cols:
            conn.execute("ALTER TABLE action_ledger ADD COLUMN prev_hash TEXT NOT NULL DEFAULT '0000000000000000000000000000000000000000000000000000000000000000'")
        if "record_hash" not in cols:
            conn.execute("ALTER TABLE action_ledger ADD COLUMN record_hash TEXT NOT NULL DEFAULT ''")
        waiver_cols = [
            col["name"]
            for col in conn.execute("PRAGMA table_info(fee_waiver_history)").fetchall()
        ]
        if "counts_toward_limit" not in waiver_cols:
            conn.execute(
                "ALTER TABLE fee_waiver_history "
                "ADD COLUMN counts_toward_limit INTEGER NOT NULL DEFAULT 1"
            )
        idempotency_cols = [
            col["name"]
            for col in conn.execute("PRAGMA table_info(idempotency_keys)").fetchall()
        ]
        if "status" not in idempotency_cols:
            conn.execute(
                "ALTER TABLE idempotency_keys "
                "ADD COLUMN status TEXT NOT NULL DEFAULT 'completed'"
            )


def get_customer(customer_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM customers WHERE customer_id = ?", (customer_id,)
        ).fetchone()
        return dict(row) if row else None


def get_accounts(customer_id: str) -> list[dict]:
    revert_expired_limits()  # so no decision is ever based on an expired limit
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM accounts WHERE customer_id = ?", (customer_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def get_active_temporary_limit(account_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM temporary_limits WHERE account_id = ? AND status = 'active'",
            (account_id,),
        ).fetchone()
        return dict(row) if row else None


def revert_expired_limits() -> int:
    """Restores the old limit wherever a temporary increase has ended."""
    query = "SELECT * FROM temporary_limits WHERE status = 'active' AND reverts_on <= ?"
    today = datetime.date.today().isoformat()
    with get_conn() as conn:
        if not conn.execute(query, (today,)).fetchone():
            return 0
        conn.execute("BEGIN IMMEDIATE")
        expired = conn.execute(query, (today,)).fetchall()
        for row in expired:
            conn.execute(
                "UPDATE temporary_limits SET status = 'reverted' WHERE id = ?", (row["id"],)
            )
            # Leave the limit alone if something else has changed it since.
            changed = conn.execute(
                "UPDATE accounts SET credit_limit = ? WHERE account_id = ? AND credit_limit = ?",
                (row["previous_limit"], row["account_id"], row["temporary_limit"]),
            ).rowcount
            if changed:
                record_action_on_conn(
                    conn, row["customer_id"], "credit_limit_reverted",
                    json.dumps({
                        "account_id": row["account_id"],
                        "old_limit": row["temporary_limit"],
                        "new_limit": row["previous_limit"],
                    }),
                    datetime.datetime.now().isoformat(), "executed",
                )
        return len(expired)


def apply_credit_limit_on_conn(conn, customer_id: str, account_id: str | None,
                               new_limit: float, reverts_on: str | None) -> float | None:
    """Sets the account's limit and returns the old one. `reverts_on` makes it temporary."""
    account = conn.execute(
        "SELECT credit_limit FROM accounts WHERE account_id = ? AND customer_id = ?",
        (account_id, customer_id),
    ).fetchone()
    if not account:
        raise LookupError("The account was not found for this customer.")
    active = conn.execute(
        "SELECT * FROM temporary_limits WHERE account_id = ? AND status = 'active'",
        (account_id,),
    ).fetchone()
    if active:
        conn.execute(
            "UPDATE temporary_limits SET status = 'superseded' WHERE id = ?", (active["id"],)
        )
    if reverts_on:
        # Replacing one temporary limit with another must still end at the original.
        original = active["previous_limit"] if active else account["credit_limit"]
        conn.execute(
            """INSERT INTO temporary_limits
               (customer_id, account_id, previous_limit, temporary_limit, reverts_on)
               VALUES (?, ?, ?, ?, ?)""",
            (customer_id, account_id, original, new_limit, reverts_on),
        )
    conn.execute(
        "UPDATE accounts SET credit_limit = ? WHERE account_id = ?", (new_limit, account_id)
    )
    return account["credit_limit"]


def get_loans(customer_id: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM loans WHERE customer_id = ?", (customer_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def get_fee_waiver_count_last_12_months(customer_id: str,
                                        fee_type: str | None = None) -> int:
    """Counts waivers, optionally of one type. Bank errors don't count."""
    today = datetime.date.today()
    try:
        cutoff = today.replace(year=today.year - 1)
    except ValueError:
        cutoff = today.replace(year=today.year - 1, day=28)

    with get_conn() as conn:
        row = conn.execute(
            """SELECT COUNT(*) as cnt FROM fee_waiver_history
               WHERE customer_id = ? AND counts_toward_limit = 1
                 AND date(waived_on) >= ? AND date(waived_on) <= ?
                 AND (? IS NULL OR fee_type = ?)""",
            (customer_id, cutoff.isoformat(), today.isoformat(), fee_type, fee_type),
        ).fetchone()
        return row["cnt"] if row else 0


def has_ever_waived(customer_id: str, fee_type: str) -> bool:
    with get_conn() as conn:
        row = conn.execute(
            """SELECT COUNT(*) as cnt FROM fee_waiver_history
               WHERE customer_id = ? AND fee_type = ? AND counts_toward_limit = 1""",
            (customer_id, fee_type),
        ).fetchone()
        return (row["cnt"] if row else 0) > 0


def record_fee_waiver(customer_id: str, fee_type: str, amount: float, waived_on: str):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO fee_waiver_history (customer_id, fee_type, amount, waived_on)
               VALUES (?, ?, ?, ?)""",
            (customer_id, fee_type, amount, waived_on),
        )


def record_fee_waiver_on_conn(conn, customer_id: str, fee_type: str,
                              amount: float, waived_on: str,
                              counts_toward_limit: bool = True):
    conn.execute(
        """INSERT INTO fee_waiver_history
           (customer_id, fee_type, amount, waived_on, counts_toward_limit)
           VALUES (?, ?, ?, ?, ?)""",
        (customer_id, fee_type, amount, waived_on, int(counts_toward_limit)),
    )


def record_action(customer_id: str, action_type: str, details_json: str,
                   executed_on: str, outcome: str) -> dict:
    """Records an action in the cryptographic tamper-evident audit ledger."""
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return record_action_on_conn(
            conn, customer_id, action_type, details_json, executed_on, outcome
        )


def record_action_on_conn(conn, customer_id: str, action_type: str,
                          details_json: str, executed_on: str, outcome: str) -> dict:
    row = conn.execute(
        "SELECT record_hash FROM action_ledger ORDER BY id DESC LIMIT 1"
    ).fetchone()
    prev_hash = row["record_hash"] if (row and row["record_hash"]) else audit.GENESIS_HASH

    record_hash = audit.compute_record_hash(
        prev_hash=prev_hash,
        customer_id=customer_id,
        action_type=action_type,
        details_json=details_json,
        executed_on=executed_on,
        outcome=outcome,
    )
    cur = conn.execute(
        """INSERT INTO action_ledger
           (customer_id, action_type, details, executed_on, outcome, prev_hash, record_hash)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (customer_id, action_type, details_json, executed_on, outcome, prev_hash, record_hash),
    )
    return {
        "id": cur.lastrowid,
        "customer_id": customer_id,
        "action_type": action_type,
        "details": details_json,
        "executed_on": executed_on,
        "outcome": outcome,
        "prev_hash": prev_hash,
        "record_hash": record_hash,
    }


def get_action_ledger(limit: int | None = 50) -> list[dict]:
    with get_conn() as conn:
        if limit is None:
            rows = conn.execute("SELECT * FROM action_ledger ORDER BY id ASC").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM action_ledger ORDER BY id ASC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Double-Entry General Ledger
# ---------------------------------------------------------------------------

def record_general_ledger_entry(tx_id: str, lines: list, description: str, timestamp: str):
    with get_conn() as conn:
        record_general_ledger_entry_on_conn(
            conn, tx_id, lines, description, timestamp
        )


def record_general_ledger_entry_on_conn(conn, tx_id: str, lines: list,
                                        description: str, timestamp: str):
    for line in lines:
        account = line.account if hasattr(line, "account") else line["account"]
        debit = line.debit if hasattr(line, "debit") else line.get("debit", 0.0)
        credit = line.credit if hasattr(line, "credit") else line.get("credit", 0.0)
        conn.execute(
            """INSERT INTO general_ledger_entries
               (transaction_id, account_name, debit, credit, timestamp, description)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (tx_id, account, debit, credit, timestamp, description)
        )


def get_general_ledger_entries(tx_id: str | None = None) -> list[dict]:
    with get_conn() as conn:
        if tx_id:
            rows = conn.execute("SELECT * FROM general_ledger_entries WHERE transaction_id = ? ORDER BY id ASC", (tx_id,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM general_ledger_entries ORDER BY id DESC LIMIT 100").fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Human-in-the-Loop (HITL) Escalation Queue
# ---------------------------------------------------------------------------

def create_escalation_case(customer_id: str, request_type: str, reasons: list[str],
                           context: dict, requested_value: float | None = None) -> dict:
    case_id = f"ESC-{datetime.date.today().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
    now = datetime.datetime.now().isoformat()
    reasons_json = json.dumps(reasons)
    context_json = json.dumps(context)
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO escalation_queue
               (case_id, customer_id, request_type, status, reasons, context, requested_value, created_at)
               VALUES (?, ?, ?, 'pending', ?, ?, ?, ?)""",
            (case_id, customer_id, request_type, reasons_json, context_json, requested_value, now)
        )
    return {
        "case_id": case_id,
        "customer_id": customer_id,
        "request_type": request_type,
        "status": "pending",
        "reasons": reasons,
        "context": context,
        "requested_value": requested_value,
        "created_at": now,
    }


def get_escalations(status: str | None = None) -> list[dict]:
    with get_conn() as conn:
        if status:
            rows = conn.execute("SELECT * FROM escalation_queue WHERE status = ? ORDER BY id DESC", (status,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM escalation_queue ORDER BY id DESC").fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["reasons"] = json.loads(d["reasons"]) if d["reasons"] else []
            d["context"] = json.loads(d["context"]) if d["context"] else {}
            d["overridden_terms"] = json.loads(d["overridden_terms"]) if d.get("overridden_terms") else None
            result.append(d)
        return result


def get_escalation_by_id(case_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM escalation_queue WHERE case_id = ?", (case_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["reasons"] = json.loads(d["reasons"]) if d["reasons"] else []
        d["context"] = json.loads(d["context"]) if d["context"] else {}
        d["overridden_terms"] = json.loads(d["overridden_terms"]) if d.get("overridden_terms") else None
        return d


def resolve_escalation(case_id: str, reviewer_decision: str, reviewer_notes: str,
                       overridden_terms: dict | None = None) -> dict | None:
    now = datetime.datetime.now().isoformat()
    terms_json = json.dumps(overridden_terms) if overridden_terms else None
    status = "approved" if reviewer_decision == "approve" else ("overridden" if reviewer_decision == "override" else "rejected")
    with get_conn() as conn:
        conn.execute(
            """UPDATE escalation_queue
               SET status = ?, reviewer_decision = ?, reviewer_notes = ?, overridden_terms = ?, reviewed_at = ?
               WHERE case_id = ? AND status = 'pending'""",
            (status, reviewer_decision, reviewer_notes, terms_json, now, case_id)
        )
        if conn.execute("SELECT changes()").fetchone()[0] == 0:
            return None
    return get_escalation_by_id(case_id)


def resolve_escalation_atomically(case_id: str, reviewer_decision: str,
                                  reviewer_notes: str,
                                  overridden_terms: dict | None,
                                  execute_callback):
    now = datetime.datetime.now().isoformat()
    terms_json = json.dumps(overridden_terms) if overridden_terms else None
    status = (
        "approved" if reviewer_decision == "approve"
        else "overridden" if reviewer_decision == "override"
        else "rejected"
    )
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM escalation_queue WHERE case_id = ?",
            (case_id,),
        ).fetchone()
        if not row or row["status"] != "pending":
            return None, None

        case = dict(row)
        case["reasons"] = json.loads(case["reasons"]) if case["reasons"] else []
        case["context"] = json.loads(case["context"]) if case["context"] else {}
        case["overridden_terms"] = (
            json.loads(case["overridden_terms"]) if case["overridden_terms"] else None
        )

        cur = conn.execute(
            """UPDATE escalation_queue
               SET status = ?, reviewer_decision = ?, reviewer_notes = ?,
                   overridden_terms = ?, reviewed_at = ?
               WHERE case_id = ? AND status = 'pending'""",
            (status, reviewer_decision, reviewer_notes, terms_json, now, case_id),
        )
        if cur.rowcount == 0:
            return None, None

        execution_result = execute_callback(conn, case, reviewer_decision, overridden_terms)
        updated = dict(case)
        updated.update({
            "status": status,
            "reviewer_decision": reviewer_decision,
            "reviewer_notes": reviewer_notes,
            "overridden_terms": overridden_terms,
            "reviewed_at": now,
        })
        return updated, execution_result


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------

def get_idempotency_record(key: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM idempotency_keys WHERE idempotency_key = ?", (key,)).fetchone()
        return dict(row) if row else None


def save_idempotency_record(key: str, request_hash: str, response_body: str) -> dict | None:
    now = datetime.datetime.now().isoformat()
    with get_conn() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO idempotency_keys (idempotency_key, request_hash, response_body, created_at)
               VALUES (?, ?, ?, ?)""",
            (key, request_hash, response_body, now)
        )
        if conn.execute("SELECT changes()").fetchone()[0] == 0:
            row = conn.execute(
                "SELECT * FROM idempotency_keys WHERE idempotency_key = ?",
                (key,),
            ).fetchone()
            return dict(row) if row else None
    return None


def start_idempotency_request(key: str, request_hash: str) -> tuple[str, dict | None]:
    now = datetime.datetime.now().isoformat()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM idempotency_keys WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
        if row:
            existing = dict(row)
            if existing["request_hash"] != request_hash:
                return "conflict", existing
            if existing.get("status") == "processing":
                return "processing", existing
            return "completed", existing

        conn.execute(
            """INSERT INTO idempotency_keys
               (idempotency_key, request_hash, response_body, created_at, status)
               VALUES (?, ?, '', ?, 'processing')""",
            (key, request_hash, now),
        )
        return "started", None


def complete_idempotency_request(key: str, request_hash: str,
                                 response_body: str) -> dict | None:
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """UPDATE idempotency_keys
               SET response_body = ?, status = 'completed'
               WHERE idempotency_key = ? AND request_hash = ?""",
            (response_body, key, request_hash),
        )
        if cur.rowcount == 0:
            return None
        row = conn.execute(
            "SELECT * FROM idempotency_keys WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
        return dict(row) if row else None


def fail_idempotency_request(key: str, request_hash: str):
    with get_conn() as conn:
        conn.execute(
            """DELETE FROM idempotency_keys
               WHERE idempotency_key = ? AND request_hash = ?
                 AND status = 'processing'""",
            (key, request_hash),
        )
