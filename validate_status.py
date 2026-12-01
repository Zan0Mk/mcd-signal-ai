#!/usr/bin/env python3
"""Validate signal_status.json (used by the GitHub workflow and by the tests).

Usage: python validate_status.py [path]      (exit code 1 when invalid)
"""

import json
import math
import sys
from pathlib import Path

REQUIRED = (
    "signal", "score", "data_status", "reason", "updated_utc", "indicators",
    "active_setups", "signal_history", "performance", "news_impact",
)
PERFORMANCE_KEYS = ("tp_hits", "sl_hits", "win_rate_percent", "decided_entries")


def _num(value):
    return (
        isinstance(value, (int, float)) and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _walk(obj, path, problems):
    if isinstance(obj, float) and not math.isfinite(obj):
        problems.append(f"non-finite number at {path}")
    elif isinstance(obj, dict):
        for key, value in obj.items():
            _walk(value, f"{path}.{key}", problems)
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            _walk(value, f"{path}[{index}]", problems)


def validate(data):
    """Return a list of problems (empty list = valid)."""
    if not isinstance(data, dict):
        return ["root is not a JSON object"]

    problems = []
    missing = [key for key in REQUIRED if key not in data]
    if missing:
        problems.append(f"missing fields: {missing}")
        return problems

    signal = data["signal"]
    if signal not in ("BUY", "SELL", "WAIT"):
        problems.append(f"invalid signal: {signal!r}")
    if data["data_status"] not in ("FRESH", "DATA_ERROR"):
        problems.append(f"invalid data_status: {data['data_status']!r}")
    if not isinstance(data["active_setups"], list):
        problems.append("active_setups must be a list")
    if not isinstance(data["signal_history"], list):
        problems.append("signal_history must be a list")
    if "tp2" in data or "tp3" in data:
        problems.append("only one TP is permitted (tp2/tp3 found)")

    reason = data["reason"]
    if not isinstance(reason, str) or not reason.strip():
        problems.append("reason must be a non-empty string")
    elif data["data_status"] == "FRESH" and reason.strip() == "Menunggu data.":
        problems.append("placeholder reason 'Menunggu data.' on FRESH data")

    if signal in ("BUY", "SELL"):
        if data["data_status"] != "FRESH":
            problems.append("a BUY/SELL signal requires FRESH data")
        entry, sl, tp = (data.get(key) for key in ("entry", "sl", "tp1"))
        if not all(_num(value) for value in (entry, sl, tp)):
            problems.append("BUY/SELL requires numeric entry, sl and tp1")
        elif signal == "BUY" and not sl < entry < tp:
            problems.append("BUY geometry must satisfy sl < entry < tp1")
        elif signal == "SELL" and not sl > entry > tp:
            problems.append("SELL geometry must satisfy sl > entry > tp1")

    performance = data["performance"]
    if not isinstance(performance, dict):
        problems.append("performance must be an object")
    else:
        absent = [key for key in PERFORMANCE_KEYS if key not in performance]
        if absent:
            problems.append(f"performance missing: {absent}")

    _walk(data, "$", problems)
    return problems


def main(argv):
    path = Path(argv[1] if len(argv) > 1 else "signal_status.json")
    if not path.exists():
        print(f"{path} missing")
        return 1
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        print(f"{path} is not valid JSON: {exc}")
        return 1

    problems = validate(data)
    if problems:
        for problem in problems:
            print("INVALID:", problem)
        return 1

    perf = data["performance"]
    print("JSON validation passed")
    print("Signal:", data["signal"], "| Score:", data["score"], "/10",
          "| Data:", data["data_status"])
    print("Active setups:", len(data["active_setups"]),
          "| History rows:", len(data["signal_history"]),
          "| Win rate:", perf.get("win_rate_percent"),
          "| Avg R:", perf.get("avg_r"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
