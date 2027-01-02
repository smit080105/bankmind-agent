"""Server-side assessment of a request, built only from trusted data.

The LLM decides how to talk to the customer; this module decides what the
facts are. Everything here derives from the validated API request, the
database, and the policy engine, never from model-generated tool arguments.
The dispatcher uses it for policy, negotiation and execution calls, and the
decision session uses it to settle runs the model leaves unresolved.

Statuses:
  - "review"            — outside agent authority; a human must decide.
  - "needs_information" — cannot be evaluated until the customer adds details.
  - "offer"             — `offer` holds in-policy terms. `executable` is False
                          when they differ from what the customer asked for,
                          so the customer has to accept them first.
"""
from app import database as db
from app import policy_engine
from app.agents import fraud_review_agent, negotiation_agent, policy_agent
from app.agents.claims import NO_PROOF, claims_bank_error, claims_competitor_offer
from app.models import DecisionRequest, RequestType

ACTION_FOR_REQUEST = {
    RequestType.LOAN_RATE_NEGOTIATION: "loan_rate_change",
    RequestType.FEE_WAIVER: "fee_waiver",
    RequestType.CREDIT_LIMIT_INCREASE: "credit_limit_change",
    RequestType.RETENTION_OFFER: "retention_credit",
}

FRAUD_REVIEW_REASON = (
    "Fraud review screening flagged explicit control-evasion signals; "
    "this is not a fraud finding."
)


def assess_request(request: DecisionRequest) -> dict:
    customer = db.get_customer(request.customer_id)
    if not customer:
        return _result(request, missing={"customer_id": "a valid customer ID"})

    assessor = {
        RequestType.LOAN_RATE_NEGOTIATION: _assess_loan,
        RequestType.FEE_WAIVER: _assess_fee,
        RequestType.CREDIT_LIMIT_INCREASE: _assess_credit_limit,
        RequestType.RETENTION_OFFER: _assess_retention,
    }[request.request_type]
    return assessor(request, customer)


def escalation_context(request: DecisionRequest) -> dict:
    """Trusted request facts a reviewer needs to act on a case."""
    context = {"action_type": ACTION_FOR_REQUEST[request.request_type]}
    if request.requested_value is not None:
        context["requested_value"] = request.requested_value
    if request.request_type == RequestType.LOAN_RATE_NEGOTIATION:
        context["loan_id"] = request.loan_id
        context["competitor_proof"] = request.competitor_proof
    elif request.request_type == RequestType.FEE_WAIVER:
        context["fee_type"] = request.fee_type
        context["bank_error"] = is_bank_error(request)
    elif request.request_type == RequestType.RETENTION_OFFER:
        context["closing_all_accounts"] = request.closing_all_accounts
    else:
        context["account_id"] = request.account_id
        context["is_temporary"] = request.is_temporary
        account = _find(db.get_accounts(request.customer_id), "account_id", request.account_id)
        if account and account.get("credit_limit") and request.requested_value:
            # requested_value is a percentage here, so spell out the limit an
            # approval would set.
            context["current_limit"] = account["credit_limit"]
            context["requested_new_limit"] = round(
                account["credit_limit"] * (1 + request.requested_value / 100), 2
            )
    return context


def is_bank_error(request: DecisionRequest) -> bool:
    return request.bank_error or claims_bank_error(request.customer_message)


def _find(items: list[dict], key: str, value) -> dict | None:
    return next((item for item in items if value and item[key] == value), None)


def _options(items: list[dict], id_key: str, type_key: str) -> str:
    names = [f"{i[id_key]}, {i[type_key].replace('_', ' ')}" for i in items]
    return f"({'; '.join(names) or 'none on file'})"


def _result(request, evaluation=None, missing=None, offer=None,
            params=None, executable=False) -> dict:
    fraud_review = fraud_review_agent.review_request(request.customer_message)
    evaluation = evaluation or {}
    reasons = list(evaluation.get("escalation_reasons", []))
    if fraud_review["requires_human_review"]:
        reasons.insert(0, FRAUD_REVIEW_REASON)

    if reasons:
        status = "review"
    elif missing:
        status = "needs_information"
    else:
        status = "offer"
    is_offer = status == "offer"
    return {
        "status": status,
        "reasons": reasons,
        "missing_information": list((missing or {}).values()),
        "missing_fields": list(missing or {}),
        "evaluation": evaluation,
        "offer": offer if is_offer else None,
        "params": params if is_offer else None,
        "executable": executable and is_offer,
        "fraud_review": fraud_review,
    }


def _add_reason(evaluation: dict, reason: str):
    evaluation["escalation_reasons"].append(reason)
    evaluation["within_agent_authority"] = False


def _assess_loan(request, customer) -> dict:
    loans = db.get_loans(request.customer_id)
    loan = _find(loans, "loan_id", request.loan_id)
    evaluation = policy_agent.check_loan_negotiation(customer, loan, request.requested_value)
    if not loans:
        _add_reason(evaluation, "Customer has no existing loan on file to re-price.")
    if evaluation["escalation_reasons"]:
        return _result(request, evaluation)
    missing = {}
    if not loan:
        # Without the loan its principal can't be checked against the
        # underwriting threshold.
        missing["loan_id"] = "which loan you mean " + _options(loans, "loan_id", "loan_type")

    offer = negotiation_agent.negotiate_loan_rate(evaluation)
    unproven_bps = evaluation["proof_required_above_bps"]
    cites_competitor = (
        request.competitor_proof is not None
        or claims_competitor_offer(request.customer_message)
    )
    if cites_competitor and offer["discount_bps_used"] > unproven_bps:
        if not request.competitor_proof:
            missing["competitor_proof"] = (
                "the reference number of the other bank's written offer, "
                "or that you don't have one"
            )
        elif request.competitor_proof == NO_PROOF:
            evaluation["max_discount_bps"] = unproven_bps
            evaluation["floor_rate"] = round(evaluation["base_rate"] - unproven_bps / 100, 3)
            offer = negotiation_agent.negotiate_loan_rate(evaluation)
            evaluation["note"] = (
                "This is the best rate available without a written competitor offer. "
                "If you can share its reference number, a lower rate may be possible."
            )
    if missing:
        return _result(request, evaluation, missing=missing)

    rate = offer["offered_rate"]
    if rate >= loan["current_rate"]:
        _add_reason(
            evaluation,
            f"The available rate of {rate}% does not improve on the current "
            f"rate of {loan['current_rate']}%.",
        )
        return _result(request, evaluation)
    return _result(
        request, evaluation, offer=offer,
        params={"loan_id": request.loan_id, "new_rate": rate},
        executable=request.requested_value is None or rate <= request.requested_value,
    )


def _assess_fee(request, customer) -> dict:
    amount = request.requested_value or 0
    evaluation = policy_agent.check_fee_waiver(customer, request.fee_type or "", amount)
    missing = {}
    if not request.fee_type:
        missing["fee_type"] = "the type of fee (such as overdraft, late payment or ATM)"
    if not amount:
        missing["requested_value"] = "the fee amount"
    if not missing and is_bank_error(request):
        _add_reason(
            evaluation,
            "Customer says the bank caused this fee, so a person needs to confirm what happened.",
        )
    if missing or evaluation["escalation_reasons"]:
        return _result(request, evaluation, missing=missing)

    offer = negotiation_agent.negotiate_fee_waiver(evaluation, amount)
    return _result(
        request, evaluation, offer=offer,
        params={"fee_type": request.fee_type, "amount": offer["waived_amount"]},
        executable=offer["waived_amount"] >= amount,
    )


def _assess_credit_limit(request, customer) -> dict:
    accounts = db.get_accounts(request.customer_id)
    account = _find(accounts, "account_id", request.account_id)
    missing = {}
    if not account:
        missing["account_id"] = (
            "which account you mean " + _options(accounts, "account_id", "account_type")
        )
    if not request.requested_value:
        missing["requested_value"] = "the increase you'd like, as a percentage"
    if not account:
        return _result(request, missing=missing)

    evaluation = policy_agent.check_credit_limit_increase(
        customer, account, request.requested_value or 0, request.is_temporary
    )
    if not account.get("credit_limit") or account["credit_limit"] <= 0:
        _add_reason(evaluation, "The account has no existing credit limit to increase.")
    active = db.get_active_temporary_limit(account["account_id"])
    if active:
        _add_reason(
            evaluation,
            f"A temporary increase is already active until {active['reverts_on']}.",
        )
    if missing or evaluation["escalation_reasons"]:
        return _result(request, evaluation, missing=missing)

    evaluation["current_limit"] = account["credit_limit"]
    offer = negotiation_agent.negotiate_credit_limit(evaluation, account["credit_limit"])
    if request.is_temporary:
        offer["duration"] = f"{policy_engine.temporary_limit_days()} days"
    return _result(
        request, evaluation, offer=offer,
        params={
            "account_id": request.account_id,
            "new_limit": offer["new_limit"],
            "is_temporary": request.is_temporary,
        },
        executable=offer["granted_increase_pct"] >= request.requested_value,
    )


def _assess_retention(request, customer) -> dict:
    # Zero means "no amount named", which gets the best in-policy offer.
    requested = request.requested_value or None
    evaluation = policy_agent.check_retention_offer(
        customer, requested, request.closing_all_accounts
    )
    if evaluation["escalation_reasons"]:
        return _result(request, evaluation)
    offer = negotiation_agent.negotiate_retention_offer(evaluation)
    return _result(
        request, evaluation, offer=offer,
        params={"credit_amount": offer["granted_credit"]},
        executable=requested is not None and offer["granted_credit"] >= requested,
    )
