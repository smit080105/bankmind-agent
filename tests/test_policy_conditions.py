"""New-customer, competitor-proof, bank-error, repeat-fee and temporary-limit rules."""
import datetime

import pytest

from app import conversations, database as db
from app.agents import execution_agent
from app.agents.assessment import assess_request
from app.agents.claims import claims_bank_error, claims_competitor_offer
from app.agents.decision_session import run_agent
from app.database import get_action_ledger, get_conn, get_escalations, revert_expired_limits
from tests.test_conversations import post, start  # noqa: F401 - `post` is a fixture
from tests.test_decision_session import (  # noqa: F401 - `bank` is a fixture
    ScriptedModel, bank, credit, execute, fee, loan,
)

TODAY = datetime.date.today()
COMPETITOR = "Another bank offered me 9.8%, can you match it?"


def joined(days_ago, customer="CUST1001"):
    with get_conn() as conn:
        conn.execute("UPDATE customers SET relationship_start_date = ? WHERE customer_id = ?",
                     ((TODAY - datetime.timedelta(days=days_ago)).isoformat(), customer))


def limit_of(account="ACC2002"):
    with get_conn() as conn:
        return conn.execute("SELECT credit_limit FROM accounts WHERE account_id = ?",
                            (account,)).fetchone()[0]


def expire_temporary_limits():
    with get_conn() as conn:
        conn.execute("UPDATE temporary_limits SET reverts_on = ?", (TODAY.isoformat(),))


# --- New customers ---------------------------------------------------------

@pytest.mark.parametrize("days, status", [(150, "review"), (200, "offer")])
def test_rate_cuts_need_six_months_with_the_bank(bank, days, status):
    joined(days)
    assert assess_request(loan(requested_value=10.5))["status"] == status


def test_new_customers_can_still_get_fee_waivers(bank):
    joined(30, "CUST1005")
    assert assess_request(fee())["status"] == "offer"


# --- Competitor offers -----------------------------------------------------

def test_proof_is_needed_only_above_the_threshold(bank):
    ask = assess_request(loan(customer_message=COMPETITOR))
    assert ask["missing_fields"] == ["competitor_proof"]
    at_threshold = loan(customer_message=COMPETITOR, requested_value=10)
    assert assess_request(at_threshold)["executable"]


def test_proof_allows_the_match_and_is_recorded(bank):
    call = execute("loan_rate_change", "CUST1001", loan_id="LOAN3001", new_rate=9.8)
    decision = run_agent(loan(customer_message=COMPETITOR, competitor_proof="HDFC-1"),
                         ScriptedModel([call], "Done."), 5)
    assert decision.outcome == "approved"
    assert "HDFC-1" in get_action_ledger()[0]["details"]


@pytest.mark.parametrize("typed", ["none", "None", " N/A "])
def test_without_proof_the_best_offer_is_the_threshold(bank, typed):
    assessed = assess_request(loan(customer_message=COMPETITOR, competitor_proof=typed))
    assert assessed["offer"]["offered_rate"] == 10
    assert not assessed["executable"]


def test_customer_without_proof_can_accept_the_smaller_discount(post):  # noqa: F811
    question = start(post, loan(customer_message=COMPETITOR, loan_id=None))
    path = f"/conversations/{question['conversation_id']}"
    reply = "It's LOAN3001 but I don’t have anything in writing"
    offer = post(f"{path}/reply", {"message": reply}).json()
    assert (offer["outcome"], offer["terms"]["offered_rate"]) == ("counter_offer", 10)
    assert post(f"{path}/accept").json()["terms"]["new_rate"] == 10


@pytest.mark.parametrize("message, expected", [
    ("The reference is HDFC-48213", "HDFC-48213"),
    ("offer number: 99120", "99120"),
    ("letter no. AX/2026/17", "AX/2026/17"),
    ("No, it was only verbal", "none"),
    ("I can't find it", "none"),
    ("they offered 9.8%", None),
    ("the letter says 9.85%", None),
    ("I'll send the letter tomorrow", None),
])
def test_reading_proof_from_a_reply(message, expected):
    assert conversations._proof(message) == expected


@pytest.mark.parametrize("message, expected", [
    (COMPETITOR, True), ("A competitor has better rates", True),
    ("HSBC bank quoted me 9%", True), ("I was offered 9% elsewhere", True),
    ("Can the bank offer me a better rate?", False), ("Please lower my rate", False),
])
def test_competitor_claims(message, expected):
    assert claims_competitor_offer(message) is expected


# --- Bank errors -----------------------------------------------------------

@pytest.mark.parametrize("message, expected", [
    ("This was your mistake", True), ("It's the bank’s fault", True),
    ("I was wrongly charged", True), ("You charged me twice", True),
    ("Your app was down when I tried to pay", True), ("It's a bank error", True),
    ("It wasn't your fault, I forgot", False), ("I know it's not your mistake", False),
    ("It was my mistake", False), ("First time this happens", False),
])
def test_bank_error_claims(message, expected):
    assert claims_bank_error(message) is expected


def test_bank_error_is_reviewed_and_does_not_use_the_allowance(post):  # noqa: F811
    decision = start(post, fee(bank_error=True))
    assert decision["outcome"] == "escalated"
    result = post(f"/escalations/{decision['case_id']}/review",
                  {"decision": "approve", "reviewer_notes": "App outage confirmed."}).json()
    assert result["execution"]["status"] == "executed"
    assert db.get_fee_waiver_count_last_12_months("CUST1005") == 0
    assert not db.has_ever_waived("CUST1005", "overdraft")


def test_normal_reviewed_waiver_still_counts(post):  # noqa: F811
    decision = start(post, fee(requested_value=9000))
    post(f"/escalations/{decision['case_id']}/review",
         {"decision": "approve", "reviewer_notes": "ok"})
    assert db.get_fee_waiver_count_last_12_months("CUST1005") == 1


def test_bank_error_still_asks_for_missing_details_first(bank):
    assert assess_request(fee(bank_error=True, requested_value=None))["status"] == "needs_information"


# --- Repeated fees ---------------------------------------------------------

@pytest.mark.parametrize("earlier, has_tip", [(1, False), (2, True)])
def test_third_waiver_of_a_type_brings_a_tip(bank, earlier, has_tip):
    db.record_fee_waiver("CUST1005", "atm", 100, TODAY.isoformat())
    for _ in range(earlier):
        db.record_fee_waiver("CUST1005", "overdraft", 100, TODAY.isoformat())
    model = ScriptedModel([execute()], "Done.")
    run_agent(fee(), model, 5)
    assert ("low-balance alerts" in model.briefing) is has_tip


def test_standard_reply_includes_the_tip(bank):
    for _ in range(2):
        db.record_fee_waiver("CUST1005", "overdraft", 100, TODAY.isoformat())
    assert "low-balance alerts" in run_agent(fee(), ScriptedModel([execute()], ""), 5).reasoning


def test_fee_type_spelling_does_not_split_history(bank):
    assert fee(fee_type="Overdraft Fee").fee_type == "overdraft"
    assert fee(fee_type="late fee").fee_type == fee(fee_type="Late-Payment").fee_type


# --- Temporary limits ------------------------------------------------------

def raise_limit(pct=40, **kwargs):
    request = credit(pct, **kwargs)
    params = assess_request(request)["params"]
    return run_agent(request, ScriptedModel(
        [execute("credit_limit_change", "CUST1002", **params)], ""), 5)


def test_temporary_limit_is_applied_then_reverted_once(bank):
    decision = raise_limit()
    ends = (TODAY + datetime.timedelta(days=30)).isoformat()
    assert decision.terms["reverts_on"] == ends and ends in decision.reasoning
    assert limit_of() == 700000
    assert revert_expired_limits() == 0

    expire_temporary_limits()
    assert db.get_accounts("CUST1002")[0]["credit_limit"] == 500000
    assert revert_expired_limits() == 0
    assert [r["action_type"] for r in get_action_ledger()] == [
        "credit_limit_change", "credit_limit_reverted"]


def test_permanent_limit_is_applied_and_stays(bank):
    assert "reverts_on" not in raise_limit(20, is_temporary=False).terms
    assert revert_expired_limits() == 0
    assert limit_of() == 600000


def test_no_stacking_while_a_temporary_limit_is_active(bank):
    raise_limit()
    assert "already active" in assess_request(credit(10))["reasons"][0]
    expire_temporary_limits()
    assert assess_request(credit(10))["status"] == "offer"


def test_replacing_a_temporary_limit_still_returns_to_the_original(bank):
    raise_limit()
    execution_agent.execute_credit_limit_change("CUST1002", "ACC2002", 800000, True)
    expire_temporary_limits()
    revert_expired_limits()
    assert limit_of() == 500000


def test_permanent_change_cancels_the_pending_reversion(bank):
    raise_limit()
    execution_agent.execute_credit_limit_change("CUST1002", "ACC2002", 550000, False)
    expire_temporary_limits()
    revert_expired_limits()
    assert limit_of() == 550000


def test_limit_change_needs_the_customers_own_account(bank):
    with pytest.raises(LookupError):
        execution_agent.execute_credit_limit_change("CUST1001", "ACC2002", 1, False)
    assert limit_of() == 500000 and get_action_ledger() == []


def test_existing_database_gains_the_new_column(temp_db):
    with get_conn() as conn:
        conn.execute("ALTER TABLE fee_waiver_history DROP COLUMN counts_toward_limit")
        conn.execute("""INSERT INTO customers VALUES
            ('C1', 'A', 'gold', 700, 'active', '2018-01-01', 0)""")
        conn.execute("""INSERT INTO fee_waiver_history (customer_id, fee_type, amount, waived_on)
            VALUES ('C1', 'atm', 1, ?)""", (TODAY.isoformat(),))
    db.init_schema()
    assert db.get_fee_waiver_count_last_12_months("C1") == 1
    assert get_escalations() == []
