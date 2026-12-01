"""Render an investigation result as JSON or Markdown."""
from __future__ import annotations

import json
import time


def to_json(result: dict, indent: int = 2) -> str:
    return json.dumps(result, indent=indent, default=str)


def _ts(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts)) + f".{int((ts % 1) * 1000):03d}"


def _cites(r: dict) -> str:
    return ", ".join(f"`{c['line_id']}`" + ("" if c["ok"] else " (rejected)") for c in r["citations"]) or "none"


def to_markdown(result: dict) -> str:
    out = [f"# LogSleuth report: {result['bundle']}", ""]
    out.append(f"Provider: `{result['provider']}` model: `{result['model']}` | tool calls: {result['tool_calls']} | "
               f"LLM calls: {result['usage'].get('calls', 0)} | latency: {result['latency_s']} s")
    out.append("")
    ff = result.get("first_fault")
    out.append("## First fault symptom")
    out.append(f"`{ff['id']}` {ff['level']} [{ff['component']}] {ff['msg']}" if ff else "No ERROR/FATAL line found.")
    out.append("")
    out.append("## Root cause (ranked, verified)")
    if not result["ranked"]:
        out.append("No claim survived verification. LogSleuth reports no root cause rather than an unsupported guess.")
    for i, r in enumerate(result["ranked"], start=1):
        c = r["claim"]
        lead = f", {r['lead_s']} s before the first fault" if r.get("lead_s") is not None else ""
        out.append(f"{i}. **{c.get('fault_type')}** (confidence {c.get('confidence', 'n/a')}{lead}): {c.get('summary', '')}")
        out.append(f"   evidence: {_cites(r)}")
    out.append("")
    out.append("## Evidence timeline")
    out.append("| time (UTC) | line | role | level | component | message |")
    out.append("|---|---|---|---|---|---|")
    for row in result["timeline"]:
        msg = row["msg"].replace("|", "\\|")
        out.append(f"| {_ts(row['ts'])} | `{row['id']}` | {row['role']} | {row['level']} | {row['component']} | {msg} |")
    out.append("")
    out.append("## Demoted to consequence")
    out.append("\n".join(f"- **{r['claim'].get('fault_type')}**: {'; '.join(r['reasons'])}" for r in result["consequences"]) or "None.")
    out.append("")
    out.append("## Dropped claims")
    out.append("\n".join(f"- **{r['claim'].get('fault_type') if isinstance(r['claim'], dict) else r['claim']}**: "
                         f"{'; '.join(r['reasons'])}" for r in result["dropped"]) or "None.")
    out.append("")
    out.append("## Agent trace")
    for t in result["trace"]:
        note = f" - {t['note']}" if t.get("note") else ""
        out.append(f"{t['step']}. {t['agent']}: `{t['tool']}` {json.dumps(t['args'])} ({t['ms']} ms){note}")
    out.append("")
    return "\n".join(out)
