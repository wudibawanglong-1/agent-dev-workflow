#!/usr/bin/env python3
"""Summarize native Antigravity CLI and desktop response counters for a calendar month."""

import argparse
import json
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--month", help="Calendar month in YYYY-MM format")
    parser.add_argument("--timezone", default="Asia/Singapore")
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--brain-dir", type=Path, help="Scan only this brain directory")
    options.add_argument("--source", choices=("cli", "desktop", "all"), default="all")
    args = parser.parse_args()
    try:
        timezone = ZoneInfo(args.timezone)
        current = datetime.now(timezone).replace(day=1)
        month = args.month or (current - timedelta(days=1)).strftime("%Y-%m")
        start = datetime.strptime(month, "%Y-%m").replace(tzinfo=timezone)
    except (ValueError, KeyError):
        parser.error("expected a YYYY-MM month and a valid IANA timezone")
    end = (start + timedelta(days=32)).replace(day=1)

    base = Path.home() / ".gemini"
    roots = {"cli": base / "antigravity-cli/brain", "desktop": base / "antigravity/brain"}
    if args.brain_dir:
        roots = {"custom": args.brain_dir}
    elif args.source != "all":
        roots = {args.source: roots[args.source]}

    sources = {}
    combined = Counter()
    coverage = Counter()
    previous = Counter()
    duplicates = 0
    for name, root in roots.items():
        counts, stats, records = scan(root, start, end)
        sources[name] = dict(usage=usage(counts, stats), coverage=stats, directory_exists=root.is_dir())
        combined.update(counts)
        coverage.update(stats)
        # Match copies across sources only. Preserve repeated events within one source.
        for key, copies in (previous & records).items():
            duplicates += copies
            for field, value in zip(fields, key[-1]):
                combined[field] -= copies * value
        previous = records
    coverage["counted_responses"] -= duplicates
    coverage["duplicates_removed"] = duplicates
    print(json.dumps(dict(month=start.strftime("%Y-%m"), timezone=args.timezone,
                          usage=usage(combined, coverage), coverage=coverage, sources=sources), indent=2))


fields = ("input_tokens", "cache_read_tokens", "output_tokens")


def usage(totals, coverage):
    if not coverage["counted_responses"]:
        return None
    return {**totals, "total_tokens": sum(totals.values())}


def scan(root, start, end):
    records = Counter()
    totals = dict.fromkeys(fields, 0)
    transcripts = list(root.glob("*/.system_generated/logs/transcript.jsonl"))
    coverage = dict(transcript_files=len(transcripts), counted_responses=0,
                    responses_without_counters=0, unreadable_lines_or_files=0)
    for transcript in transcripts:
        try:
            with transcript.open(encoding="utf-8") as stream:
                for line in stream:
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict):
                            raise ValueError
                        if (row.get("type") or row.get("event")) != "PLANNER_RESPONSE":
                            continue
                        timestamp = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
                        if timestamp.tzinfo is None:
                            raise ValueError
                    except (ValueError, KeyError, AttributeError):
                        coverage["unreadable_lines_or_files"] += 1
                        continue
                    if not start <= timestamp < end:
                        continue
                    values = {field: row.get(field, 0) for field in fields}
                    if not {"input_tokens", "output_tokens"} <= row.keys() or any(
                        type(value) is not int or value < 0 for value in values.values()
                    ):
                        coverage["responses_without_counters"] += 1
                        continue
                    key = (transcript.parents[2].name, str(row.get("step_index")), timestamp,
                           tuple(values.values()))
                    records[key] += 1
                    for field, value in values.items():
                        totals[field] += value
                    coverage["counted_responses"] += 1
        except (OSError, UnicodeError):
            coverage["unreadable_lines_or_files"] += 1

    return totals, coverage, records


if __name__ == "__main__":
    main()
