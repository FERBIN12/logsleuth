"""Deterministic investigation tools over a parsed Bundle.

Each tool has a JSON-schema spec (TOOL_SPECS) so an LLM can call it with
structured arguments. Toolbox.call() validates arguments, never raises, and
returns JSON-serialisable dicts (errors come back as {"error": ...}).
"""
from __future__ import annotations

import re
from typing import Any

from .ingest import LEVELS, Bundle, Event

NUM_RE = r"[-+]?\d+(?:\.\d+)?"

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "components",
        "description": "List components/processes with line counts and their worst level.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "first_fault",
        "description": "The earliest ERROR/FATAL event across all files (the first fault symptom).",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "search",
        "description": "Case-insensitive regex search over all lines, in time order.",
        "parameters": {
            "type": "object",
            "properties": {"regex": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}},
            "required": ["regex"],
        },
    },
    {
        "name": "timeline",
        "description": "Events at or above a level (DEBUG|INFO|WARN|ERROR|FATAL), optionally for one component, in time order.",
        "parameters": {
            "type": "object",
            "properties": {
                "level_min": {"type": "string", "enum": ["DEBUG", "INFO", "WARN", "ERROR", "FATAL"]},
                "component": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "required": [],
        },
    },
    {
        "name": "context",
        "description": "n lines before and after a line id ('file:lineno') in the same file.",
        "parameters": {
            "type": "object",
            "properties": {"line_id": {"type": "string"}, "n": {"type": "integer", "minimum": 0, "maximum": 30}},
            "required": ["line_id"],
        },
    },
    {
        "name": "metric_series",
        "description": "Numeric series over time for key=value metrics whose key matches a regex (e.g. 'cpu_temp').",
        "parameters": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}},
            "required": ["name"],
        },
    },
    {
        "name": "order",
        "description": "Causal order of two line ids: which happened first and the time gap in seconds.",
        "parameters": {
            "type": "object",
            "properties": {"a_id": {"type": "string"}, "b_id": {"type": "string"}},
            "required": ["a_id", "b_id"],
        },
    },
]
SPEC_BY_NAME = {s["name"]: s for s in TOOL_SPECS}


def ev_brief(e: Event) -> dict[str, Any]:
    return {"id": e.id, "ts": round(e.ts, 3), "level": e.level, "component": e.component, "msg": e.msg}


def validate_args(name: str, args: Any) -> str | None:
    """Return an error string if args do not satisfy the tool's schema."""
    spec = SPEC_BY_NAME.get(name)
    if spec is None:
        return f"unknown tool '{name}'"
    if not isinstance(args, dict):
        return "args must be an object"
    params = spec["parameters"]
    for req in params["required"]:
        if req not in args:
            return f"missing required argument '{req}'"
    for key, val in args.items():
        ps = params["properties"].get(key)
        if ps is None:
            return f"unexpected argument '{key}'"
        if ps["type"] == "string" and not isinstance(val, str):
            return f"argument '{key}' must be a string"
        if ps["type"] == "integer":
            if isinstance(val, bool) or not isinstance(val, int):
                return f"argument '{key}' must be an integer"
            if not ps.get("minimum", val) <= val <= ps.get("maximum", val):
                return f"argument '{key}' out of range"
        if "enum" in ps and val not in ps["enum"]:
            return f"argument '{key}' must be one of {ps['enum']}"
    return None


class Toolbox:
    def __init__(self, bundle: Bundle):
        self.bundle = bundle
        self.calls = 0

    # dispatch -----------------------------------------------------------
    def call(self, name: str, args: dict | None = None) -> dict[str, Any]:
        args = dict(args or {})
        self.calls += 1
        err = validate_args(name, args)
        if err:
            return {"error": err}
        try:
            return getattr(self, "t_" + name)(**args)
        except re.error as exc:
            return {"error": f"bad regex: {exc}"}
        except Exception as exc:  # tools must never crash the agent loop
            return {"error": f"{type(exc).__name__}: {exc}"}

    # tools --------------------------------------------------------------
    def t_components(self) -> dict[str, Any]:
        stats: dict[str, dict[str, Any]] = {}
        for e in self.bundle.events:
            key = e.component or "(none)"
            s = stats.setdefault(key, {"component": key, "lines": 0, "worst": "DEBUG", "files": set()})
            s["lines"] += 1
            s["files"].add(e.source)
            if LEVELS[e.level] > LEVELS[s["worst"]]:
                s["worst"] = e.level
        out = sorted(stats.values(), key=lambda s: (-LEVELS[s["worst"]], -s["lines"]))
        for s in out:
            s["files"] = sorted(s["files"])
        return {"components": out}

    def t_first_fault(self) -> dict[str, Any]:
        for e in self.bundle.events:
            if e.level_num >= LEVELS["ERROR"]:
                return {"first_fault": ev_brief(e)}
        return {"first_fault": None}

    def first_fault_event(self) -> Event | None:
        return next((e for e in self.bundle.events if e.level_num >= LEVELS["ERROR"]), None)

    def t_search(self, regex: str, limit: int = 20) -> dict[str, Any]:
        rx = re.compile(regex, re.I)
        hits = [e for e in self.bundle.events if rx.search(e.raw)]
        return {"total": len(hits), "matches": [ev_brief(e) for e in hits[:limit]]}

    def t_timeline(self, level_min: str = "WARN", component: str | None = None, limit: int = 60) -> dict[str, Any]:
        lv = LEVELS[level_min]
        evs = [e for e in self.bundle.events if e.level_num >= lv and (not component or e.component == component)]
        return {"total": len(evs), "events": [ev_brief(e) for e in evs[:limit]]}

    def t_context(self, line_id: str, n: int = 5) -> dict[str, Any]:
        center = self.bundle.get(line_id)
        if center is None:
            return {"error": f"no such line '{line_id}'"}
        same = [e for e in self.bundle.events if e.source == center.source]
        same.sort(key=lambda e: e.lineno)
        idx = next(i for i, e in enumerate(same) if e.id == line_id)
        return {"center": line_id, "lines": [ev_brief(e) for e in same[max(0, idx - n): idx + n + 1]]}

    def t_metric_series(self, name: str, limit: int = 60) -> dict[str, Any]:
        rx = re.compile(r"(?P<key>[A-Za-z_][\w.]*)=(?P<val>" + NUM_RE + r")")
        name_rx = re.compile(name, re.I)
        series: dict[str, list[dict[str, Any]]] = {}
        for e in self.bundle.events:
            for m in rx.finditer(e.msg):
                if name_rx.search(m.group("key")):
                    series.setdefault(m.group("key"), []).append(
                        {"ts": round(e.ts, 3), "value": float(m.group("val")), "id": e.id}
                    )
        out = {}
        for key, pts in series.items():
            vals = [p["value"] for p in pts]
            peak = max(pts, key=lambda p: p["value"])
            low = min(pts, key=lambda p: p["value"])
            out[key] = {"n": len(pts), "min": low, "max": peak, "first": pts[0], "last": pts[-1], "points": pts[:limit],
                        "mean": round(sum(vals) / len(vals), 3)}
        return {"series": out}

    def t_order(self, a_id: str, b_id: str) -> dict[str, Any]:
        a, b = self.bundle.get(a_id), self.bundle.get(b_id)
        if a is None or b is None:
            return {"error": f"no such line '{a_id if a is None else b_id}'"}
        ka, kb = (a.ts, a.source, a.lineno), (b.ts, b.source, b.lineno)
        first = a_id if ka <= kb else b_id
        return {"a": a_id, "b": b_id, "first": first, "a_before_b": ka <= kb, "gap_s": round(b.ts - a.ts, 3)}
