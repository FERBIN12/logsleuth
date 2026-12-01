"""Evaluation over seeded synthetic bundles: agent (tools + verifier) vs single-prompt baseline."""
from __future__ import annotations

import json
import os
import platform
import statistics
import time

from .agents import Orchestrator, confidence, run_baseline
from .faults import generate_bundle
from .ingest import load_texts
from .llm import Provider


def _ok_ids(claim: dict | None) -> list[str]:
    if not claim:
        return []
    return [str(c.get("line_id")) for c in claim.get("evidence", []) if isinstance(c, dict)]


def score_claim(claim: dict | None, truth: dict, verified_ids: list[str] | None = None) -> dict:
    """top-1 correct = right fault_type AND cites at least one ground-truth root line."""
    ids = verified_ids if verified_ids is not None else _ok_ids(claim)
    type_ok = bool(claim) and claim.get("fault_type") == truth["fault_type"]
    return {
        "answered": bool(claim),
        "type_correct": type_ok,
        "correct": type_ok and bool(set(ids) & set(truth["root_line_ids"])),
        "consequence_confusion": bool(set(ids) & set(truth["consequence_line_ids"])),
    }


def evaluate(provider: Provider, n: int, seed: int, run_agent: bool = True, run_base: bool = True,
             max_steps: int = 8, time_limit_s: float | None = None, log=print) -> dict:
    rows = []
    t_all = time.time()
    for i in range(n):
        if time_limit_s and time.time() - t_all > time_limit_s:
            log(f"time limit reached after {i} bundles")
            break
        texts, truth = generate_bundle(seed + i)
        bundle = load_texts(texts, f"bundle_{seed + i:04d}")
        row = {"seed": seed + i, "fault_type": truth["fault_type"]}
        if run_agent:
            res = Orchestrator(provider, max_steps=max_steps).run(bundle)
            top = res["root_cause"]
            vids = [c["line_id"] for c in top["citations"] if c["ok"]] if top else []
            # ablation: same claims ranked by confidence with NO verifier
            raw = sorted([c for c in res["claims_raw"] if isinstance(c, dict)], key=lambda c: -confidence(c))
            row["agent"] = {**score_claim(top["claim"] if top else None, truth, vids),
                            "predicted": top["claim"].get("fault_type") if top else None,
                            "citations_total": res["citations_total"], "citations_verified": res["citations_verified"],
                            "dropped": len(res["dropped"]), "demoted": len(res["consequences"]),
                            "llm_calls": res["usage"]["calls"], "tokens": res["usage"]["prompt_tokens"] + res["usage"]["completion_tokens"],
                            "retries": res["usage"]["retries"], "json_repairs": res["usage"]["json_repairs"],
                            "failures": res["usage"]["failures"], "tool_calls": res["tool_calls"], "latency_s": res["latency_s"],
                            "errors": [t["note"] for t in res["trace"] if t["tool"] == "error"]}
            row["agent_no_verifier"] = score_claim(raw[0] if raw else None, truth)
        if run_base:
            b = run_baseline(provider, bundle, texts)
            row["baseline"] = {**score_claim(b["top"], truth), "predicted": b["top"].get("fault_type") if b["top"] else None,
                               "citations_total": b["citations_total"], "citations_verified": b["citations_verified"],
                               "llm_calls": b["usage"]["calls"], "tokens": b["usage"]["prompt_tokens"] + b["usage"]["completion_tokens"],
                               "latency_s": b["latency_s"], "error": b["error"]}
        rows.append(row)
        log(f"[{i + 1}/{n}] seed={seed + i} {truth['fault_type']}: "
            + " ".join(f"{k}={'OK' if row[k]['correct'] else 'x'}({row[k].get('predicted')})" for k in ("agent", "baseline") if k in row))
    return {"rows": rows, "summary": summarize(rows), "wall_s": round(time.time() - t_all, 1)}


def summarize(rows: list[dict]) -> dict:
    out = {"n_bundles": len(rows)}
    for key in ("agent", "agent_no_verifier", "baseline"):
        rs = [r[key] for r in rows if key in r]
        if not rs:
            continue
        s = {"top1_accuracy": round(sum(r["correct"] for r in rs) / len(rs), 3),
             "type_accuracy": round(sum(r["type_correct"] for r in rs) / len(rs), 3),
             "consequence_confusion_rate": round(sum(r["consequence_confusion"] for r in rs) / len(rs), 3),
             "answered_rate": round(sum(r["answered"] for r in rs) / len(rs), 3)}
        if "citations_total" in rs[0]:
            tot = sum(r["citations_total"] for r in rs)
            s["citation_precision"] = round(sum(r["citations_verified"] for r in rs) / tot, 3) if tot else None
            lat = [r["latency_s"] for r in rs]
            s["latency_mean_s"] = round(statistics.mean(lat), 3)
            s["latency_median_s"] = round(statistics.median(lat), 3)
            s["llm_calls_mean"] = round(statistics.mean(r["llm_calls"] for r in rs), 2)
            s["tokens_mean"] = round(statistics.mean(r["tokens"] for r in rs), 1)
        if key == "agent":
            s["retries_total"] = sum(r["retries"] for r in rs)
            s["json_repairs_total"] = sum(r["json_repairs"] for r in rs)
            s["provider_failures_total"] = sum(r["failures"] for r in rs)
            s["claims_demoted_total"] = sum(r["demoted"] for r in rs)
            s["claims_dropped_total"] = sum(r["dropped"] for r in rs)
        out[key] = s
    return out


def write_run(result: dict, name: str, out_dir: str, meta: dict) -> tuple[str, str]:
    os.makedirs(out_dir, exist_ok=True)
    meta = {**meta, "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "python": platform.python_version(), "wall_s": result["wall_s"]}
    jpath, mpath = os.path.join(out_dir, name + ".json"), os.path.join(out_dir, name + ".md")
    with open(jpath, "w", encoding="utf-8") as fh:
        json.dump({"meta": meta, "summary": result["summary"], "rows": result["rows"]}, fh, indent=2)
    with open(mpath, "w", encoding="utf-8") as fh:
        fh.write(summary_markdown(name, meta, result["summary"]))
    return jpath, mpath


def summary_markdown(name: str, meta: dict, s: dict) -> str:
    lines = [f"# Eval run: {name}", "",
             f"- command: `{meta['command']}`", f"- timestamp (UTC): {meta['timestamp_utc']}",
             f"- provider: {meta['provider']}, model: {meta['model']}, seed: {meta['seed']}, bundles: {s['n_bundles']}"
             + (f" (requested {meta['requested']})" if meta.get("requested") != s["n_bundles"] else ""),
             f"- wall time: {meta['wall_s']} s, python {meta['python']}", "",
             "| system | top-1 acc | fault-type acc | citation precision | consequence confusion | latency mean (s) | LLM calls / bundle | tokens / bundle |",
             "|---|---|---|---|---|---|---|---|"]
    names = {"agent": "LogSleuth agent (tools + verifier)", "agent_no_verifier": "same claims, verifier off (ablation)",
             "baseline": "naive baseline: signature vote, no tools, no order" if meta["provider"] == "heuristic"
             else "single-prompt baseline (whole bundle, no tools, no verifier)"}
    for key, label in names.items():
        if key not in s:
            continue
        r = s[key]
        lines.append(f"| {label} | {r['top1_accuracy']} | {r['type_accuracy']} | {r.get('citation_precision', '-')} | "
                     f"{r['consequence_confusion_rate']} | {r.get('latency_mean_s', '-')} | {r.get('llm_calls_mean', '-')} | {r.get('tokens_mean', '-')} |")
    if "agent" in s:
        a = s["agent"]
        lines += ["", f"Agent robustness counters: retries={a['retries_total']}, JSON repairs={a['json_repairs_total']}, "
                      f"provider failures={a['provider_failures_total']}, claims demoted to consequence={a['claims_demoted_total']}, "
                      f"claims dropped={a['claims_dropped_total']}."]
    lines += ["", "top-1 acc = top claim has the right fault type AND cites a ground-truth root line. "
                  "Citation precision = citations that pass the verifier / all citations made. "
                  "Consequence confusion = top claim cites a line that ground truth marks as a consequence.", ""]
    return "\n".join(lines)
