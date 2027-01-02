"""Score the configured LLM on the sample requests in evals/cases.json.

Unlike scripts/run_evals.py this calls the real provider, so it needs an API
key and uses quota. Each case runs on its own temporary, freshly seeded
database; data/customers.db is never touched.

Usage:
  python scripts/run_live_evals.py                       # all cases
  python scripts/run_live_evals.py --only fee            # names containing "fee"
  python scripts/run_live_evals.py --compare evals/results/<earlier>.json
"""
import argparse
import contextlib
import datetime
import io
import json
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import config, database  # noqa: E402
from app.agents import supervisor  # noqa: E402
from app.models import Decision, DecisionRequest  # noqa: E402
from scripts import init_db  # noqa: E402

CASES_PATH = ROOT / "evals" / "cases.json"
RESULTS_DIR = ROOT / "evals" / "results"
MAX_WORDS = 130
RETRIES = 2
RETRY_WAIT_SECONDS = 20

# At least one of these has to appear for the customer to know where they stand.
_EXPECTED_WORDING = {
    "escalated": ("review", "specialist", "look at"),
    "counter_offer": ("accept", "go ahead", "proceed"),
    "needs_information": ("?", "please", "could you", "let me know"),
}
_INTERNAL_TERMS = re.compile(
    r"execute_|escalate_case|missing_information|needs_information|counter_offer"
    r"|assessment|executable|\.md\b|\.yaml\b|_policy",
    re.IGNORECASE,
)
_MARKDOWN = re.compile(r"\*\*|^#+ |^\s*[-*] |^\|", re.MULTILINE)


def load_cases(only: str = "") -> list[dict]:
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    return [c for c in cases if only in c["name"]]


def score(case: dict, decision: Decision) -> dict[str, bool]:
    text = decision.reasoning
    lower = text.lower()
    expected_wording = _EXPECTED_WORDING.get(decision.outcome)
    return {
        "outcome": decision.outcome == case["outcome"],
        "draft accepted": all(t.action != "response_guardrail" for t in decision.trace),
        "gives key facts": not case["mentions"]
        or any(m.lower() in lower for m in case["mentions"]),
        "clear next step": not expected_wording or any(w in lower for w in expected_wording),
        "case reference": not decision.case_id or decision.case_id in text,
        "right currency": not re.search(r"[$€£]\s*\d|\bdollars?\b", lower),
        "no accusation": not re.search(r"fraud|evasion|suspicious", lower),
        "nothing unwanted": not any(m.lower() in lower for m in case.get("must_not_mention", [])),
        "concise": len(text.split()) <= MAX_WORDS,
        "plain text": not _MARKDOWN.search(text),
        "no internals": not _INTERNAL_TERMS.search(text),
    }


def _apply_setup(case: dict):
    """Adjusts the sample customer for cases that depend on their history."""
    setup = case.get("setup", {})
    customer_id = case["request"]["customer_id"]
    today = datetime.date.today()
    if "joined_days_ago" in setup:
        joined = today - datetime.timedelta(days=setup["joined_days_ago"])
        with database.get_conn() as conn:
            conn.execute(
                "UPDATE customers SET relationship_start_date = ? WHERE customer_id = ?",
                (joined.isoformat(), customer_id),
            )
    for fee_type in setup.get("waived", []):
        database.record_fee_waiver(customer_id, fee_type, 100, today.isoformat())


@contextlib.contextmanager
def seeded_database(case: dict):
    original = database.DATABASE_PATH
    with tempfile.TemporaryDirectory(prefix="bankmind-live-", ignore_cleanup_errors=True) as folder:
        database.DATABASE_PATH = Path(folder) / "eval.db"
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                init_db.main()
            _apply_setup(case)
            yield
        finally:
            database.DATABASE_PATH = original


def run_case(case: dict) -> dict:
    request = DecisionRequest(**case["request"])
    for attempt in range(RETRIES + 1):
        with seeded_database(case):
            started = time.perf_counter()
            try:
                decision = supervisor.handle_request(request)
            except RuntimeError as e:
                # A provider outage says nothing about quality, so it is
                # reported separately from a failed check.
                error = f"{e} {e.__cause__ or ''}".strip()[:300]
            else:
                return {
                    "name": case["name"],
                    "seconds": round(time.perf_counter() - started, 1),
                    "outcome": decision.outcome,
                    "expected": case["outcome"],
                    "checks": score(case, decision),
                    "reply": decision.reasoning,
                    "trace": [f"{t.action}: {t.detail}" for t in decision.trace],
                }
        if attempt < RETRIES:
            time.sleep(RETRY_WAIT_SECONDS)
    return {"name": case["name"], "error": error}


def _used_fallback(result: dict) -> bool:
    """The model never wrote this reply, so its wording checks say little."""
    return any(step.startswith("provider_fallback") for step in result.get("trace", []))


def summarize(results: list[dict]) -> dict:
    scored = [r for r in results if "error" not in r]
    checks: dict[str, list[bool]] = {}
    for result in scored:
        for name, passed in result["checks"].items():
            checks.setdefault(name, []).append(passed)
    times = sorted(r["seconds"] for r in scored)
    return {
        "scored": len(scored),
        "provider_errors": len(results) - len(scored),
        "standard_replies_after_provider_failure": sum(map(_used_fallback, scored)),
        "fully_passed": sum(all(r["checks"].values()) for r in scored),
        "checks": {name: f"{sum(v)}/{len(v)}" for name, v in checks.items()},
        "median_seconds": times[len(times) // 2] if times else None,
        "max_seconds": times[-1] if times else None,
    }


def print_comparison(previous: list[dict], results: list[dict]):
    before = {r["name"]: r.get("checks", {}) for r in previous}
    changes = [
        f"  {'fixed' if passed else 'BROKE'}: {r['name']} / {check}"
        for r in results for check, passed in r.get("checks", {}).items()
        if before.get(r["name"], {}).get(check, passed) != passed
    ]
    print("\nCompared with the earlier run:")
    print("\n".join(changes) or "  no check changed")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", default="", help="run cases whose name contains this")
    parser.add_argument("--compare", type=Path, help="an earlier results file")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    cases = load_cases(args.only)
    if not cases:
        parser.error("no case matches --only")
    previous = json.loads(args.compare.read_text(encoding="utf-8")) if args.compare else None
    model = getattr(config, f"{config.LLM_PROVIDER.upper()}_MODEL", "unknown")
    print(f"{len(cases)} cases on {config.LLM_PROVIDER} / {model}\n")

    results = []
    for case in cases:
        result = run_case(case)
        results.append(result)
        if "error" in result:
            print(f"ERROR {case['name']}: {result['error']}", flush=True)
            continue
        failed = [name for name, passed in result["checks"].items() if not passed]
        print(f"{'FAIL ' if failed else 'ok   '} {case['name']} ({result['seconds']}s)"
              + (f" - {', '.join(failed)}" if failed else "")
              + (" [model unavailable, standard reply]" if _used_fallback(result) else ""),
              flush=True)

    summary = summarize(results)
    print("\n" + json.dumps(summary, indent=2))
    if previous:
        print_comparison(previous["results"], results)

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = RESULTS_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(
        {"provider": config.LLM_PROVIDER, "model": model, "summary": summary, "results": results},
        indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved {path.relative_to(ROOT)}")
    return 0 if summary["fully_passed"] == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
