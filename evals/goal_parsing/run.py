"""Evaluate parse_result on the annotated goal parsing seeds."""

import argparse
import json
from collections import Counter
from contextlib import ExitStack
from pathlib import Path

from enterprise_agent.contracts.goals import GoalSpec, InputMaterial
from enterprise_agent.orchestration.routing.capabilities import artifact_capability
from enterprise_agent.orchestration.routing.parser import request_constraints

from .parsers import open_parser

SEEDS = Path(__file__).with_name("seed.v1.jsonl")


def grade(case: dict, spec: GoalSpec) -> dict:
    expected, request = case["expected"], case["request"]
    checks = {}

    def compare(field, wanted, actual):
        checks[field] = {
            "status": "ok" if actual == wanted else "fail",
            "expected": wanted,
            "actual": actual,
        }

    compare("goal_count", expected["goal_count"], len(spec.goals))
    compare("is_waiting_input", expected["is_waiting_input"], spec.is_waiting_input)
    compare(
        "caller_inputs",
        [InputMaterial(**v).model_dump() for v in request["inputs"]],
        [v.model_dump() for v in spec.inputs],
    )
    compare(
        "caller_constraints",
        request_constraints(request["constraints"]).model_dump(),
        spec.constraints.model_dump(),
    )

    if len(spec.goals) == expected["goal_count"] == 1:
        effective = set(spec.goals[0].required_capabilities)
        for item in spec.deliverables:
            if item.delivery_mode == "artifact" and (cap := artifact_capability(item.format)):
                effective.add(cap)
        compare(
            "effective_capabilities", sorted(expected["capabilities_by_goal"][0]), sorted(effective)
        )

    expected_outputs = sorted((d["format"], d["delivery_mode"]) for d in expected["deliverables"])
    compare(
        "deliverables",
        expected_outputs,
        sorted((d.format, d.delivery_mode) for d in spec.deliverables),
    )
    criteria = [item.description for item in spec.acceptance_criteria]
    if not expected["acceptance_criteria"] or not criteria:
        compare("acceptance_criteria", expected["acceptance_criteria"], criteria)
    else:
        checks["acceptance_criteria"] = {
            "status": "review",
            "expected": expected["acceptance_criteria"],
            "actual": criteria,
        }

    # Goal indexes are unambiguous for a single goal. Named materials can encode
    # a comparison as two separate requirements, which needs semantic review.
    if expected["goal_count"] == len(spec.goals) == 1:
        actual = [
            r.model_dump(include={"kind", "status", "required", "minimum_items", "goal_ids"})
            for r in spec.input_requirements
        ]
        for index, label in enumerate(expected["requirements"]):
            wanted = {k: v for k, v in label.items() if k != "goal_indexes"}
            wanted["goal_ids"] = [spec.goals[i].id for i in label["goal_indexes"]]
            key = f"requirement_{index + 1}"
            if wanted in actual:
                compare(key, wanted, wanted)
                actual.remove(wanted)
            else:
                alt = wanted["kind"] == "comparison_subject" and any(
                    r["kind"] == "material" for r in actual
                )
                checks[key] = {
                    "status": "review" if alt else "fail",
                    "expected": wanted,
                    "actual": list(actual),
                }
    return checks


def evaluate(parser, case):
    record = {
        "id": case["id"],
        "family": case["family"],
        "request": case["request"],
        "expected": case["expected"],
        "annotation_notes": case["annotation_notes"],
    }
    try:
        result = parser.parse_result(**case["request"])
    except Exception as exc:
        return {**record, "status": "error", "error": type(exc).__name__}
    checks = grade(case, result.spec)
    status = "fail" if any(c["status"] == "fail" for c in checks.values()) else "review"
    return {**record, **result.model_dump(mode="json"), "checks": checks, "status": status}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--case", help="Run one seed, e.g. GP-022 (default: all)")
    cli.add_argument("--parser", choices=["rules", "llm"], default="rules")
    cli.add_argument("--output", type=Path, help="Write one JSON report record per seed")
    args = cli.parse_args()
    cases = [json.loads(line) for line in SEEDS.read_text(encoding="utf-8").splitlines()]
    if args.case:
        cases = [c for c in cases if c["id"] == args.case]
        if not cases:
            cli.error(f"unknown case: {args.case}")
    if args.output and args.output.resolve() == SEEDS.resolve():
        cli.error("output must differ from the seed file")
    counts, sources, failures = Counter(), Counter(), Counter()
    with ExitStack() as stack:
        parser = stack.enter_context(open_parser(args.parser))
        report = None
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            report = stack.enter_context(args.output.open("w", encoding="utf-8"))
        for case in cases:
            record = evaluate(parser, case)
            counts[record["status"]] += 1
            if "provenance" in record:
                sources[record["provenance"]["parser"]] += 1
            wrong = [k for k, v in record.get("checks", {}).items() if v["status"] == "fail"]
            failures.update(wrong)
            if report:
                print(json.dumps(record, ensure_ascii=False), file=report, flush=True)
            if args.case:
                print(json.dumps(record, ensure_ascii=False, indent=2))
            else:
                print(record["id"], record["status"], ", ".join(wrong) or record.get("error", ""))
    print(
        f"total={len(cases)} fail={counts['fail']} review={counts['review']} error={counts['error']}"
    )
    print("Parser provenance:", dict(sources))
    print("Failed checks (one case may have several):", dict(failures))
    return int(bool(counts["fail"] or counts["error"]))


if __name__ == "__main__":
    raise SystemExit(main())
