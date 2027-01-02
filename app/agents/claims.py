"""Spots claims in a customer's message that change how policy applies.

Pattern-based, so it can miss unusual wording. Staff can also set the matching
request fields (`bank_error`, `competitor_proof`) directly.
"""
import re

NO_PROOF = "none"  # the customer said they can't show a competitor's offer

_BANK_ERROR = re.compile(
    r"(?<!not )(?<!n't )(?<!never )\b(?:your|the bank(?:'s)?|bank(?:'s)?)\s+(?:own\s+)?"
    r"(?:mistake|error|fault)\b"
    r"|\b(?:wrongly|incorrectly|mistakenly|wrongfully)\s+(?:charged|billed|debited)\b"
    r"|\b(?:charged|billed|debited)\b[^.?!]{0,30}\b(?:by mistake|in error|twice|wrongly|incorrectly)\b"
    r"|\byour\s+(?:app|site|website|system|server|atm|machine|online banking)\b[^.?!]{0,20}"
    r"\b(?:down|broken|crashed|failed|offline|not working|wasn't working|stopped working)\b",
    re.IGNORECASE,
)
_COMPETITOR = re.compile(
    r"\bcompetitors?\b"
    r"|\b(?:another|other|different|rival)\s+(?:bank|lender)s?\b"
    r"|\b(?:bank|lender)\b[^.?!]{0,30}\b(?:offered|quoted|offering|quoting)\b"
    r"|\b(?:offer|offered|quote|quoted|rate)\b[^.?!]{0,20}\belsewhere\b",
    re.IGNORECASE,
)


def claims_bank_error(message: str) -> bool:
    return bool(_BANK_ERROR.search(message.replace("’", "'")))


def claims_competitor_offer(message: str) -> bool:
    return bool(_COMPETITOR.search(message))
