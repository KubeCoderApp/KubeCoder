#!/usr/bin/env python3
"""Sub-agent token/cost report from Claude Code session logs.

Walks one or more `~/.claude/projects/<slug>` folders, reads every sub-agent
transcript (`<session>/subagents/agent-*.jsonl`), and sums the raw `usage`
numbers off each assistant turn. Reports, cumulatively:

    per ISO week  ×  model / thinking  ×  sub-agent type

the token totals per token type (input / output / cache-write / cache-read)
and a derived USD cost.

Deliberately simple: it just adds up the raw values already in the logs. There
is no de-duplication of repeated cache reads — a cache_read on every turn is a
real billed read, so summing is the correct "tokens processed" measure and also
what cost is billed on.

Notes / caveats:
  * The logs carry NO cost field, so $ cost is *derived* from the price table
    below (public Anthropic sticker prices), not read from the logs. Edit
    PRICES to correct rates or add models.
  * The logs do NOT record the thinking *level* (low/medium/high/…). The only
    observable signal is whether a turn emitted a thinking block, so the
    "thinking" column is thinking present (`think`) vs absent (`none`), per turn.
  * The sub-agent type comes from each transcript's sibling `.meta.json`
    (`agentType`), falling back to the per-line `attributionAgent`.

Usage:
    python3 tools/subagent_tokens.py                         # default: ~/.claude/projects/-work-KubeCoder*
    python3 tools/subagent_tokens.py ~/.claude/projects/-work-KubeCoder*
    python3 tools/subagent_tokens.py /path/to/projects/Foo /path/to/projects/Bar
    python3 tools/subagent_tokens.py --csv > report.csv     # machine-readable
    python3 tools/subagent_tokens.py --by-project           # add a project column

Runs on the stdlib alone (no uv/deps needed), but also works as a module:
    uv run python -m tools.subagent_tokens
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

# --- Price table (USD per 1,000,000 tokens) --------------------------------
# NOT from the logs — derived. Cache-write = 1.25x input (5-minute TTL),
# cache-read = 0.1x input (Anthropic prompt-caching economics). Edit freely.
#   input / output are the published sticker prices per model.
PRICES: dict[str, dict[str, float]] = {
    "claude-opus-4-8":            {"input": 5.0,  "output": 25.0},
    "claude-sonnet-5":           {"input": 3.0,  "output": 15.0},  # intro $2/$10 through 2026-08-31
    "claude-haiku-4-5-20251001": {"input": 1.0,  "output": 5.0},
    "claude-haiku-4-5":          {"input": 1.0,  "output": 5.0},
    "claude-fable-5":            {"input": 10.0, "output": 50.0},
}
CACHE_WRITE_MULT = 1.25   # 5-minute ephemeral write premium
CACHE_READ_MULT = 0.10    # cache read discount

# Token types we accumulate, mapped to the usage keys in the logs.
USAGE_KEYS = {
    "input": "input_tokens",
    "output": "output_tokens",
    "cache_write": "cache_creation_input_tokens",
    "cache_read": "cache_read_input_tokens",
}


def rates_for(model: str) -> dict[str, float] | None:
    """Per-1M rates for each token type, or None if the model is unpriced."""
    base = PRICES.get(model)
    if base is None:
        return None
    return {
        "input": base["input"],
        "output": base["output"],
        "cache_write": base["input"] * CACHE_WRITE_MULT,
        "cache_read": base["input"] * CACHE_READ_MULT,
    }


def cost_for(model: str, tokens: dict[str, int]) -> float | None:
    rates = rates_for(model)
    if rates is None:
        return None
    return sum(tokens[t] / 1_000_000 * rates[t] for t in USAGE_KEYS)


def iso_week(ts: str) -> str:
    """'2026-06-20T07:36:17.815Z' -> '2026-W25' (ISO week, Mon-Sun)."""
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return "unknown"
    y, w, _ = dt.isocalendar()
    return f"{y}-W{w:02d}"


def agent_type_for(jsonl_path: Path) -> str | None:
    """agentType from the sibling <agent>.meta.json, if present."""
    meta = jsonl_path.with_suffix(".meta.json")
    if meta.exists():
        try:
            return json.loads(meta.read_text()).get("agentType")
        except (json.JSONDecodeError, OSError):
            pass
    return None


def find_subagent_logs(folders: list[str]) -> list[Path]:
    """Expand folder args (globs allowed) to every subagents/agent-*.jsonl."""
    logs: list[Path] = []
    for spec in folders:
        for root in glob.glob(os.path.expanduser(spec)):
            logs.extend(Path(root).glob("*/subagents/agent-*.jsonl"))
    return sorted(set(logs))


def project_of(jsonl_path: Path) -> str:
    """The `-work-KubeCoder...` project folder name owning this transcript."""
    # .../projects/<PROJECT>/<session>/subagents/agent-*.jsonl
    return jsonl_path.parents[2].name


# Aggregation key: (project, week, model, thinking, agent_type)
Key = tuple


def accumulate(logs: list[Path], *, by_project: bool) -> dict[Key, dict[str, int]]:
    totals: dict[Key, dict[str, int]] = defaultdict(
        lambda: {k: 0 for k in USAGE_KEYS} | {"turns": 0}
    )
    for path in logs:
        agent_type = agent_type_for(path)
        project = project_of(path) if by_project else None
        try:
            lines = path.read_text().splitlines()
        except OSError:
            continue
        for line in lines:
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("type") != "assistant":
                continue
            msg = obj.get("message") or {}
            usage = msg.get("usage")
            if not usage:
                continue
            model = msg.get("model", "unknown")
            thinking = "think" if any(
                isinstance(b, dict) and b.get("type") == "thinking"
                for b in msg.get("content", [])
            ) else "none"
            atype = agent_type or obj.get("attributionAgent") or "unknown"
            week = iso_week(obj.get("timestamp", ""))

            key = (project, week, model, thinking, atype)
            bucket = totals[key]
            for t, uk in USAGE_KEYS.items():
                bucket[t] += usage.get(uk, 0) or 0
            bucket["turns"] += 1
    return totals


def rows(totals: dict[Key, dict[str, int]], *, by_project: bool) -> list[dict]:
    out = []
    for (project, week, model, thinking, atype), tok in sorted(totals.items(),
                                                               key=lambda kv: kv[0]):
        row = {
            "week": week,
            "model": model,
            "think": thinking,
            "agent": atype,
            "turns": tok["turns"],
            "input": tok["input"],
            "output": tok["output"],
            "cache_write": tok["cache_write"],
            "cache_read": tok["cache_read"],
            "total_tokens": sum(tok[t] for t in USAGE_KEYS),
            "cost_usd": cost_for(model, tok),
        }
        if by_project:
            row = {"project": project, **row}
        out.append(row)
    return out


COLUMNS = ["week", "model", "think", "agent", "turns",
           "input", "output", "cache_write", "cache_read", "total_tokens", "cost_usd"]


def print_table(data: list[dict], *, by_project: bool) -> None:
    cols = (["project"] if by_project else []) + COLUMNS

    def fmt(col, val):
        if val is None:
            return "n/a"
        if col in ("input", "output", "cache_write", "cache_read", "total_tokens", "turns"):
            return f"{val:,}"
        if col == "cost_usd":
            return f"${val:,.2f}"
        return str(val)

    # totals row (cost summed only over priced rows)
    tot = {c: 0 for c in ("turns", "input", "output", "cache_write", "cache_read", "total_tokens")}
    tot_cost = 0.0
    any_unpriced = False
    for r in data:
        for c in tot:
            tot[c] += r[c]
        if r["cost_usd"] is None:
            any_unpriced = True
        else:
            tot_cost += r["cost_usd"]

    rendered = [{c: fmt(c, r.get(c)) for c in cols} for r in data]
    total_row = {c: "" for c in cols}
    total_row[cols[0]] = "TOTAL"
    for c in tot:
        total_row[c] = fmt(c, tot[c])
    total_row["cost_usd"] = ("~" if any_unpriced else "") + f"${tot_cost:,.2f}"
    rendered.append(total_row)

    widths = {c: max(len(c), *(len(r[c]) for r in rendered)) for c in cols}
    numeric = {"turns", "input", "output", "cache_write", "cache_read", "total_tokens", "cost_usd"}

    def line(r):
        return "  ".join(
            (r[c].rjust(widths[c]) if c in numeric else r[c].ljust(widths[c]))
            for c in cols
        )

    header = "  ".join(c.rjust(widths[c]) if c in numeric else c.ljust(widths[c]) for c in cols)
    print(header)
    print("  ".join("-" * widths[c] for c in cols))
    for r in rendered[:-1]:
        print(line(r))
    print("  ".join("-" * widths[c] for c in cols))
    print(line(rendered[-1]))
    if any_unpriced:
        print("\nNote: ~ = total excludes rows with an unpriced model (cost n/a). "
              "Add the model to PRICES to include it.")


def print_csv(data: list[dict], *, by_project: bool) -> None:
    cols = (["project"] if by_project else []) + COLUMNS
    w = csv.DictWriter(sys.stdout, fieldnames=cols)
    w.writeheader()
    for r in data:
        row = dict(r)
        if row["cost_usd"] is not None:
            row["cost_usd"] = f"{row['cost_usd']:.4f}"
        w.writerow(row)


DEFAULT_FOLDERS = ["~/.claude/projects/-work-KubeCoder*"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Cumulative sub-agent token/cost report from Claude Code logs.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("folders", nargs="*", default=DEFAULT_FOLDERS,
                    help="project folders or globs (default: %(default)s)")
    ap.add_argument("--csv", action="store_true", help="emit CSV instead of a table")
    ap.add_argument("--by-project", action="store_true",
                    help="break totals down per project folder too")
    args = ap.parse_args(argv)

    logs = find_subagent_logs(args.folders)
    if not logs:
        print("No sub-agent logs found under: " + ", ".join(args.folders), file=sys.stderr)
        return 1

    totals = accumulate(logs, by_project=args.by_project)
    data = rows(totals, by_project=args.by_project)

    if args.csv:
        print_csv(data, by_project=args.by_project)
    else:
        print(f"# {len(logs)} sub-agent transcripts across "
              f"{len({project_of(p) for p in logs})} project(s)\n")
        print_table(data, by_project=args.by_project)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
