"""Agents: Planner (tool loop), Hypothesizer (claims), Verifier (deterministic), Orchestrator."""
from __future__ import annotations

import json
import re
import time
from typing import Any

from .faults import FAULT_TYPES
from .ingest import Bundle, Event
from .llm import Provider, ProviderError
from .tools import Toolbox, ev_brief

MIN_QUOTE_CHARS = 4


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().strip("\"'`").casefold()


def confidence(claim: dict) -> float:
    c = claim.get("confidence")
    return float(c) if isinstance(c, (int, float)) and not isinstance(c, bool) else 0.0


def _key(e: Event) -> tuple[float, str, int]:
    return (e.ts, e.source, e.lineno)


class Verifier:
    """Checks every claim against the bundle. No model involved.

    1. fault_type must be in the taxonomy
    2. every cited line id must exist
    3. the quoted evidence must appear verbatim (case/whitespace-insensitive) in that line
    4. causal order: the earliest verified citation must not come after the first
       fault symptom; if it does, the claim is demoted to CONSEQUENCE
    """

    def __init__(self, bundle: Bundle, first_fault: Event | None):
        self.bundle = bundle
        self.first_fault = first_fault

    def check_citation(self, cite: Any) -> dict:
        if not isinstance(cite, dict):
            return {"line_id": str(cite), "quote": "", "ok": False, "reason": "citation is not an object"}
        lid, quote = str(cite.get("line_id", "")).strip(), str(cite.get("quote", ""))
        m = re.match(r"^`?([\w.\-/]+:\d+)\b", lid)  # models often copy "app.log:27 | ERROR | ..."; keep only the id
        lid = m.group(1) if m else lid
        out = {"line_id": lid, "quote": quote, "ok": False}
        text = self.bundle.line_text(lid)
        if text is None:
            out["reason"] = f"cited line {lid!r} does not exist"
        elif len(_norm(quote)) < MIN_QUOTE_CHARS:
            out["reason"] = f"quote for {lid} is empty or too short"
        elif _norm(quote) not in _norm(text):
            out["reason"] = f"quote not found in {lid}"
        else:
            out["ok"] = True
        return out

    def check(self, claim: Any) -> dict:
        if not isinstance(claim, dict):
            return {"claim": claim, "status": "dropped", "reasons": ["claim is not an object"], "citations": []}
        res = {"claim": claim, "status": "dropped", "reasons": [], "citations": []}
        if claim.get("fault_type") not in FAULT_TYPES:
            res["reasons"].append(f"unknown fault_type {claim.get('fault_type')!r}")
        evidence = claim.get("evidence") or []
        if not isinstance(evidence, list) or not evidence:
            res["reasons"].append("no evidence cited")
            evidence = []
        res["citations"] = [self.check_citation(c) for c in evidence]
        res["reasons"].extend(c["reason"] for c in res["citations"] if not c["ok"])
        good = [self.bundle.get(c["line_id"]) for c in res["citations"] if c["ok"]]
        good = [e for e in good if e is not None]
        if res["reasons"] and claim.get("fault_type") not in FAULT_TYPES:
            return res
        if not good:
            if "no evidence cited" not in res["reasons"]:
                res["reasons"].append("no verified evidence")
            return res
        root = min(good, key=_key)
        res["root_event"] = ev_brief(root)
        ff = self.first_fault
        if ff is not None and _key(root) > _key(ff):
            res["status"] = "consequence"
            res["reasons"].append(
                f"earliest evidence {root.id} is {root.ts - ff.ts:.1f}s AFTER the first fault {ff.id}: a consequence, not the cause")
            return res
        res["status"] = "verified"
        res["lead_s"] = round(ff.ts - root.ts, 3) if ff else None
        return res

    def run(self, claims: list) -> dict:
        results = [self.check(c) for c in claims]
        verified = [r for r in results if r["status"] == "verified"]
        verified.sort(key=lambda r: -confidence(r["claim"]))
        cites = [c for r in results for c in r["citations"]]
        return {
            "ranked": verified,
            "consequences": [r for r in results if r["status"] == "consequence"],
            "dropped": [r for r in results if r["status"] == "dropped"],
            "citations_total": len(cites),
            "citations_verified": sum(c["ok"] for c in cites),
        }


class Orchestrator:
    """Runs recon -> Planner loop -> Hypothesizer -> Verifier and keeps a full trace."""

    def __init__(self, provider: Provider, max_steps: int = 8, time_budget_s: float = 600.0, verify_order: bool = True):
        self.provider = provider
        self.max_steps = max_steps
        self.time_budget_s = time_budget_s
        self.verify_order = verify_order

    def run(self, bundle: Bundle) -> dict:
        t_start = time.time()
        tb = Toolbox(bundle)
        trace: list[dict] = []
        obs: list[dict] = []
        usage0 = self.provider.usage.to_dict()

        def record(agent: str, tool: str, args: dict, result: Any, t0: float, note: str = "") -> None:
            trace.append({"step": len(trace) + 1, "agent": agent, "tool": tool, "args": args,
                          "result_preview": json.dumps(result)[:300], "ms": round((time.time() - t0) * 1000, 1),
                          **({"note": note} if note else {})})

        # recon (deterministic, same for every provider)
        for tool in ("components", "first_fault"):
            t0 = time.time()
            r = tb.call(tool, {})
            obs.append({"tool": tool, "args": {}, "result": r, "by": "recon"})
            record("recon", tool, {}, r, t0)
        ff = tb.first_fault_event()
        state = {"observations": obs, "step": 0, "max_steps": self.max_steps,
                 "first_fault_id": ff.id if ff else None, "first_fault_ts": ff.ts if ff else None,
                 "first_fault_text": f"{ff.id} | {ff.level} | {ff.component} | {ff.msg}" if ff else "none",
                 "has_metrics": any(e.component == "metrics" for e in bundle.events)}

        # planner loop
        seen_calls = set()
        for step in range(self.max_steps):
            state["step"] = step
            if time.time() - t_start > self.time_budget_s:
                record("planner", "stop", {}, {}, time.time(), "time budget exhausted")
                break
            t0 = time.time()
            try:
                action = self.provider.plan(state)
            except ProviderError as exc:
                record("planner", "error", {}, {"error": str(exc)}, t0, "planner failed, moving on to hypotheses")
                break
            tool = str(action.get("tool", "")).strip()
            args = action.get("args") if isinstance(action.get("args"), dict) else {}
            if tool in ("finish", "done", "stop", ""):
                record("planner", "finish", {}, {"reason": action.get("reason", "")}, t0)
                break
            sig = (tool, json.dumps(args, sort_keys=True))
            result = {"error": "duplicate call: choose a different tool or finish"} if sig in seen_calls else tb.call(tool, args)
            seen_calls.add(sig)
            obs.append({"tool": tool, "args": args, "result": result, "by": "planner"})
            record("planner", tool, args, result, t0, str(action.get("reason", ""))[:200])

        # hypothesizer
        t0 = time.time()
        try:
            hyp = self.provider.hypothesize(state)
            claims = hyp.get("claims", []) if isinstance(hyp, dict) else []
        except ProviderError as exc:
            claims = []
            record("hypothesizer", "error", {}, {"error": str(exc)}, t0, "no claims produced")
        else:
            record("hypothesizer", "claims", {}, {"n": len(claims)}, t0)

        # verifier
        t0 = time.time()
        ver = Verifier(bundle, ff if self.verify_order else None).run(claims)
        record("verifier", "verify", {}, {"verified": len(ver["ranked"]), "consequences": len(ver["consequences"]),
                                          "dropped": len(ver["dropped"])}, t0)

        usage1 = self.provider.usage.to_dict()
        usage = {k: round(usage1[k] - usage0[k], 3) for k in usage1}
        top = ver["ranked"][0] if ver["ranked"] else None
        return {
            "bundle": bundle.name,
            "provider": self.provider.name,
            "model": self.provider.model,
            "first_fault": ev_brief(ff) if ff else None,
            "root_cause": top,
            "ranked": ver["ranked"],
            "consequences": ver["consequences"],
            "dropped": ver["dropped"],
            "claims_raw": claims,
            "citations_total": ver["citations_total"],
            "citations_verified": ver["citations_verified"],
            "timeline": evidence_timeline(bundle, ver, ff),
            "trace": trace,
            "tool_calls": tb.calls,
            "usage": usage,
            "latency_s": round(time.time() - t_start, 3),
        }


def evidence_timeline(bundle: Bundle, ver: dict, ff: Event | None) -> list[dict]:
    rows: dict[str, dict] = {}
    for kind, group in (("root-cause evidence", ver["ranked"]), ("consequence", ver["consequences"])):
        for r in group:
            for c in r["citations"]:
                e = bundle.get(c["line_id"]) if c["ok"] else None
                if e and e.id not in rows:
                    rows[e.id] = {**ev_brief(e), "role": kind, "fault_type": r["claim"].get("fault_type")}
    if ff:
        rows.setdefault(ff.id, {**ev_brief(ff), "role": "first fault", "fault_type": None})
        rows[ff.id]["role"] = "first fault" if rows[ff.id]["role"] != "root-cause evidence" else "root-cause evidence + first fault"
    return sorted(rows.values(), key=lambda r: (r["ts"], r["id"]))


def run_baseline(provider: Provider, bundle: Bundle, texts: dict[str, str]) -> dict:
    """Single prompt, no tools, no verifier selection. The verifier is used only to SCORE its citations."""
    t0 = time.time()
    u0 = provider.usage.to_dict()
    error = None
    try:
        out = provider.baseline(texts)
        claims = out.get("claims", []) if isinstance(out, dict) else []
    except ProviderError as exc:
        claims, error = [], str(exc)
    tb = Toolbox(bundle)
    ver = Verifier(bundle, tb.first_fault_event()).run(claims)
    u1 = provider.usage.to_dict()
    return {"bundle": bundle.name, "top": claims[0] if claims else None, "claims_raw": claims, "error": error,
            "citations_total": ver["citations_total"], "citations_verified": ver["citations_verified"],
            "usage": {k: round(u1[k] - u0[k], 3) for k in u1}, "latency_s": round(time.time() - t0, 3)}
