"""Replay a JSON charging bundle locally, without accessing Home Assistant."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from energy_optimizer.charging_replay import replay_bundle


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate field in charging bundle")
    return fields


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "input_json", type=Path, help="Local file or - for standard input"
    )
    parser.add_argument(
        "--output-json", type=Path, help="Write JSON here instead of stdout"
    )
    args = parser.parse_args(argv)
    try:
        text = (
            sys.stdin.read()
            if args.input_json == Path("-")
            else args.input_json.read_text(encoding="utf-8-sig")
        )
        result = replay_bundle(json.loads(text, object_pairs_hook=_unique_fields))
        rendered = json.dumps(result, indent=2, sort_keys=True, allow_nan=False) + "\n"
        if args.output_json:
            args.output_json.write_text(rendered, encoding="utf-8")
        else:
            sys.stdout.write(rendered)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
