"""Command line entry point: ``survive-cap demo`` and ``survive-cap forecast``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from survive_cap.demo import run_demo
from survive_cap.optimizer import (
    SnapshotError,
    optimize_snapshot,
    snapshot_from_payload,
)

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_INPUT = 1


def _read_snapshot(path: str) -> object:
    if path == "-":
        return json.load(sys.stdin)
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _forecast(args: argparse.Namespace) -> int:
    try:
        payload = _read_snapshot(args.snapshot)
        snapshot = snapshot_from_payload(payload)
        result = optimize_snapshot(snapshot, authenticated_owner_id=args.owner)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: cannot read snapshot: {exc}", file=sys.stderr)
        return EXIT_INPUT
    except SnapshotError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_INPUT

    if args.json:
        print(
            json.dumps(
                {
                    "source_snapshot_digest": result.source_snapshot_digest,
                    "input_digest": result.input_digest,
                    "output_digest": result.output_digest,
                    "horizon_start": result.horizon_start.isoformat(),
                    "horizon_days": result.horizon_days,
                    "recommended_start_count": result.recommended_start_count,
                    "recommendations": [
                        {
                            "lane_id": row.lane_id,
                            "worker_id": row.workflow_id,
                            "recommended_new_items": row.recommended_new_items,
                            "allocated_effort": str(row.allocated_effort),
                        }
                        for row in result.recommendations
                    ],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return EXIT_OK

    print(f"owner                  : {args.owner}")
    print(f"source digest          : {result.source_snapshot_digest}")
    print(f"output digest          : {result.output_digest}")
    print(f"recommended new items  : {result.recommended_start_count}")
    for row in result.recommendations:
        print(
            f"  {row.lane_id:<24} {row.recommended_new_items:>4} new  "
            f"({row.allocated_effort} effort)"
        )
    for attention in result.attention:
        print(
            f"  attention: {attention.code} on {attention.day.isoformat()} "
            f"({attention.observed_effort} > {attention.plannable_effort})"
        )
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="survive-cap",
        description="Fail-closed capacity forecasting for multi-step workflows.",
    )
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser("demo", help="run the synthetic end-to-end demonstration")

    forecast = subparsers.add_parser(
        "forecast",
        help="optimize a digest-verified immutable snapshot (JSON)",
    )
    forecast.add_argument(
        "--snapshot",
        required=True,
        help="path to the snapshot JSON file, or '-' to read standard input",
    )
    forecast.add_argument(
        "--owner",
        required=True,
        help="the authenticated owner id the snapshot targets",
    )
    forecast.add_argument("--json", action="store_true", help="emit JSON instead of text")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "forecast":
        return _forecast(args)
    return run_demo()


if __name__ == "__main__":
    raise SystemExit(main())
