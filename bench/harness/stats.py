"""Paired comparisons of two evaluation runs: bootstrap intervals and a permutation test.

Both runs must cover the same cases. Each case is a unit, with all its repeats, because repeats of one case are
not independent. Cases can be grouped further (``--group gpualert``: the outside logs come ten to a failure type),
so that one failure type that is easy for one system does not count as many independent wins.

    uv run python -m bench.harness.stats reports/A.json reports/B.json --metric passed_wrong
"""

from __future__ import annotations

import argparse
import json
import random
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

Result = dict[str, Any]


def right(r: Result) -> bool:
    return bool(r["correct_top1"])


def passed_wrong(r: Result) -> bool:
    """Wrong, and handed to a person as an answer: not escalated and not ``unknown``."""
    return not r["correct_top1"] and r["status"] != "ESCALATED" and r["predicted"] != "unknown"


def accepted_and_right(r: Result) -> bool:
    """What a user receives without a person stepping in."""
    return bool(r["correct_top1"]) and r["status"] != "ESCALATED"


METRICS: dict[str, Callable[[Result], bool]] = {
    "right": right,
    "passed_wrong": passed_wrong,
    "accepted_and_right": accepted_and_right,
}


def by_case(path: Path) -> dict[str, list[Result]]:
    cases: dict[str, list[Result]] = defaultdict(list)
    for r in json.loads(path.read_text(encoding="utf-8"))["results"]:
        cases[r["case_id"]].append(r)
    return dict(cases)


def gpualert_group(case_id: str) -> str:
    """EXT-001 to EXT-010 share a failure type, EXT-011 to EXT-020 the next, and so on."""
    return str((int(case_id.split("-")[1]) - 1) // 10) if case_id.startswith("EXT-") else case_id


GROUPS: dict[str, Callable[[str], str]] = {"case": lambda c: c, "gpualert": gpualert_group}


@dataclass(frozen=True)
class Comparison:
    difference: float  # A minus B, in points
    low: float  # 95% bootstrap interval
    high: float
    p_value: float  # two-sided paired permutation test
    units: int
    a_better: int
    b_better: int


def compare(
    a: dict[str, list[Result]],
    b: dict[str, list[Result]],
    metric: Callable[[Result], bool],
    group: Callable[[str], str] = GROUPS["case"],
    samples: int = 10_000,
    seed: int = 0,
) -> Comparison:
    shared = sorted(set(a) & set(b))
    if not shared:
        raise ValueError("the two runs have no case in common")
    units: dict[str, list[str]] = defaultdict(list)
    for case in shared:
        units[group(case)].append(case)
    clusters = list(units.values())

    def rate(run: dict[str, list[Result]], chosen: Sequence[list[str]]) -> float:
        values = [metric(r) for unit in chosen for case in unit for r in run[case]]
        return sum(values) / len(values)

    def difference(chosen: Sequence[list[str]]) -> float:
        return rate(a, chosen) - rate(b, chosen)

    observed = difference(clusters)
    rng = random.Random(seed)
    boot = sorted(difference([rng.choice(clusters) for _ in clusters]) for _ in range(samples))
    # Permutation test: under no difference, swapping A and B inside a unit changes nothing.
    per_unit = [rate(a, [u]) - rate(b, [u]) for u in clusters]
    mean = sum(per_unit) / len(per_unit)
    extreme = sum(
        abs(sum(d if rng.random() < 0.5 else -d for d in per_unit) / len(per_unit)) >= abs(mean) - 1e-12
        for _ in range(samples)
    )
    return Comparison(
        difference=round(100 * observed, 1),
        low=round(100 * boot[int(0.025 * samples)], 1),
        high=round(100 * boot[int(0.975 * samples) - 1], 1),
        p_value=round(extreme / samples, 4),
        units=len(clusters),
        a_better=sum(d > 0 for d in per_unit),
        b_better=sum(d < 0 for d in per_unit),
    )


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("a", type=Path, help="report JSON of the first run")
    parser.add_argument("b", type=Path, help="report JSON of the second run")
    parser.add_argument("--metric", choices=sorted(METRICS), default="right")
    parser.add_argument("--group", choices=sorted(GROUPS), default="case")
    parser.add_argument("--samples", type=int, default=10_000)
    args = parser.parse_args(argv)
    out = compare(by_case(args.a), by_case(args.b), METRICS[args.metric], GROUPS[args.group], args.samples)
    print(
        f"{args.metric}: A - B = {out.difference:+.1f} points, 95% interval {out.low:+.1f} to {out.high:+.1f}, "
        f"p = {out.p_value:.4f} ({out.units} units; A better in {out.a_better}, B better in {out.b_better})"
    )


if __name__ == "__main__":
    main()
