"""Print goal-parsing seed records as indented JSON."""

import argparse
import json
from pathlib import Path

SEEDS = Path(__file__).with_name("seed.v1.jsonl")


def load_seeds() -> list[dict]:
    return [
        json.loads(line)
        for line in SEEDS.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def select(cases: list[dict], ids: list[str]) -> list[dict]:
    by_id = {case["id"]: case for case in cases}
    missing = [item for item in ids if item not in by_id]
    if missing:
        known = ", ".join(case["id"] for case in cases)
        raise SystemExit(f"unknown case: {', '.join(missing)}\nknown: {known}")
    return [by_id[item] for item in ids]


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "cases",
        nargs="+",
        help="One or more seed ids, e.g. GP-022 or GP-004 GP-022 GP-025",
    )
    cli.add_argument(
        "--output",
        type=Path,
        help="Write the same indented JSON to this file",
    )
    args = cli.parse_args()
    if args.output and args.output.resolve() == SEEDS.resolve():
        cli.error("output must differ from the seed file")

    selected = select(load_seeds(), args.cases)
    payload = selected[0] if len(selected) == 1 else selected
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    print(text, end="")
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
