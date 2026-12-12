"""Replay solar headroom scenarios from local JSON. No database or device access."""

import argparse
import json
from pathlib import Path

from energy_optimizer.ev_session_replay import replay_session
from energy_optimizer.solar_headroom import DEFAULT_REFILL_P50_WEIGHT
from energy_optimizer.solar_headroom_replay import VehicleChargeTarget, headroom_report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_json", type=Path)
    parser.add_argument("--charger-kw", type=float, default=0, help="Modelled AC kW")
    parser.add_argument("--output-json", type=Path)
    parser.add_argument("--ev-target-percent", type=float, default=0)
    parser.add_argument("--ev-usable-kwh", type=float, default=0)
    parser.add_argument("--ev-weekday-departure", default="", metavar="HH:MM")
    parser.add_argument("--ev-weekend-departure", default="", metavar="HH:MM")
    parser.add_argument(
        "--ev-only",
        action="store_true",
        help="Consider EV charging only and hold on unplugged reviews",
    )
    parser.add_argument(
        "--refill-p50-weight",
        type=float,
        help=(
            "Override the P50 share for solar from 09:00 (0 to 1, 0 disables "
            f"the second check). Normally {DEFAULT_REFILL_P50_WEIGHT:g}, rising to "
            "1 for plugged EV-only reviews from 05:00 until 07:00 with a 100%% "
            "target and daily 07:00 departure in Brisbane."
        ),
    )
    args = parser.parse_args()
    try:
        target = VehicleChargeTarget.from_settings(
            target_percent=args.ev_target_percent,
            usable_kwh=args.ev_usable_kwh,
            weekday_departure=args.ev_weekday_departure,
            weekend_departure=args.ev_weekend_departure,
        )
    except ValueError as exc:
        parser.error(str(exc))
    if args.refill_p50_weight is not None and not 0 <= args.refill_p50_weight <= 1:
        parser.error("Use a refill P50 weight between 0 and 1")
    if args.output_json and args.input_json.resolve() == args.output_json.resolve():
        parser.error("Use a separate file for the output")
    payload = json.loads(args.input_json.read_text(encoding="utf-8-sig"))
    report = headroom_report(
        payload["snapshots"],
        charger_kw=args.charger_kw,
        ev_only=args.ev_only,
        vehicle_target=target,
        refill_p50_weight=args.refill_p50_weight,
    )
    if "session_events" in payload:
        if not args.ev_only or target is None:
            parser.error("Session replay requires --ev-only and a vehicle target")
        try:
            report["session"] = replay_session(
                report["results"], payload["session_events"]
            )
        except (ValueError, KeyError, TypeError, OverflowError):
            parser.error("Invalid EV session evidence or event order")
    text = json.dumps(report, indent=2, sort_keys=True, allow_nan=False)
    if args.output_json:
        args.output_json.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
