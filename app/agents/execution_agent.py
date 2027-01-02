"""Executes an approved action.

Performs:
1. Immutable cryptographic audit ledger append (with SHA-256 hash chaining).
2. Double-entry General Ledger balancing (debits == credits).
3. Updates customer records (fee waiver history).
"""
import datetime
import json
import uuid

from app import database as db
from app import policy_engine
from app.accounting import ledger


def execute_loan_rate_change(customer_id: str, loan_id: str | None,
                             new_rate: float, conn=None,
                             competitor_proof: str | None = None) -> dict:
    now = datetime.datetime.now().isoformat()
    details = {"loan_id": loan_id, "new_rate": new_rate}
    if competitor_proof:
        details["competitor_proof"] = competitor_proof
    if conn is None:
        with db.get_conn() as owned_conn:
            owned_conn.execute("BEGIN IMMEDIATE")
            record = db.record_action_on_conn(
                owned_conn, customer_id, "loan_rate_change",
                json.dumps(details), now, "executed"
            )
    else:
        record = db.record_action_on_conn(
            conn, customer_id, "loan_rate_change",
            json.dumps(details), now, "executed"
        )
    return {
        "status": "executed",
        "action": "loan_rate_change",
        "record_id": record["id"],
        "record_hash": record["record_hash"][:16] + "...",
        **details,
    }


def execute_fee_waiver(customer_id: str, fee_type: str, amount: float,
                       conn=None, bank_error: bool = False) -> dict:
    """`bank_error` waivers don't use up the customer's allowance."""
    now = datetime.datetime.now().isoformat()
    today = datetime.date.today().isoformat()
    tx_id = f"TX-WAIVER-{uuid.uuid4().hex[:8].upper()}"
    journal_entry = ledger.create_fee_waiver_entry(tx_id, customer_id, fee_type, amount)
    details = {
        "fee_type": fee_type,
        "amount": amount,
        "bank_error": bank_error,
        "transaction_id": tx_id,
        "accounting": [
            {"account": l.account, "debit": l.debit, "credit": l.credit} for l in journal_entry.lines
        ],
    }

    def execute_on_conn(active_conn):
        db.record_fee_waiver_on_conn(active_conn, customer_id, fee_type, amount, today,
                                     counts_toward_limit=not bank_error)
        db.record_general_ledger_entry_on_conn(
            active_conn, tx_id, journal_entry.lines, journal_entry.description, now
        )
        return db.record_action_on_conn(
            active_conn, customer_id, "fee_waiver",
            json.dumps(details), now, "executed"
        )

    if conn is None:
        with db.get_conn() as owned_conn:
            owned_conn.execute("BEGIN IMMEDIATE")
            record = execute_on_conn(owned_conn)
    else:
        record = execute_on_conn(conn)

    return {
        "status": "executed",
        "action": "fee_waiver",
        "transaction_id": tx_id,
        "record_id": record["id"],
        "record_hash": record["record_hash"][:16] + "...",
        "fee_type": fee_type,
        "amount": amount,
    }


def execute_credit_limit_change(customer_id: str, account_id: str | None,
                                 new_limit: float, is_temporary: bool,
                                 conn=None) -> dict:
    """Updates the account. A temporary limit is undone by `revert_expired_limits`."""
    now = datetime.datetime.now()
    details = {"account_id": account_id, "new_limit": new_limit, "is_temporary": is_temporary}
    if is_temporary:
        days = policy_engine.temporary_limit_days()
        details["reverts_on"] = (now.date() + datetime.timedelta(days=days)).isoformat()

    def execute_on_conn(active_conn):
        details["previous_limit"] = db.apply_credit_limit_on_conn(
            active_conn, customer_id, account_id, new_limit, details.get("reverts_on")
        )
        return db.record_action_on_conn(
            active_conn, customer_id, "credit_limit_change",
            json.dumps(details), now.isoformat(), "executed"
        )

    if conn is None:
        with db.get_conn() as owned_conn:
            owned_conn.execute("BEGIN IMMEDIATE")
            record = execute_on_conn(owned_conn)
    else:
        record = execute_on_conn(conn)
    return {
        "status": "executed",
        "action": "credit_limit_change",
        "record_id": record["id"],
        "record_hash": record["record_hash"][:16] + "...",
        **details,
    }


def execute_retention_credit(customer_id: str, credit_amount: float, conn=None) -> dict:
    now = datetime.datetime.now().isoformat()
    tx_id = f"TX-RETENTION-{uuid.uuid4().hex[:8].upper()}"
    journal_entry = ledger.create_retention_credit_entry(tx_id, customer_id, credit_amount)
    details = {
        "credit_amount": credit_amount,
        "transaction_id": tx_id,
        "accounting": [
            {"account": l.account, "debit": l.debit, "credit": l.credit} for l in journal_entry.lines
        ],
    }

    def execute_on_conn(active_conn):
        db.record_general_ledger_entry_on_conn(
            active_conn, tx_id, journal_entry.lines, journal_entry.description, now
        )
        return db.record_action_on_conn(
            active_conn, customer_id, "retention_credit",
            json.dumps(details), now, "executed"
        )

    if conn is None:
        with db.get_conn() as owned_conn:
            owned_conn.execute("BEGIN IMMEDIATE")
            record = execute_on_conn(owned_conn)
    else:
        record = execute_on_conn(conn)

    return {
        "status": "executed",
        "action": "retention_credit",
        "transaction_id": tx_id,
        "record_id": record["id"],
        "record_hash": record["record_hash"][:16] + "...",
        "credit_amount": credit_amount,
    }
