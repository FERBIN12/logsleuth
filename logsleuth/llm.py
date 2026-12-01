"""Model providers.

Provider is the interface the agents talk to:
  plan(state)        -> {"tool": name|"finish", "args": {...}, "reason": str}
  hypothesize(state) -> {"claims": [{fault_type, summary, evidence:[{line_id, quote}], confidence}]}
  baseline(texts)    -> same shape as hypothesize, from ONE prompt with the raw logs (no tools, no verifier)

LLM providers (Ollama, any OpenAI-compatible endpoint) share prompt building,
robust JSON extraction/repair, schema validation with a repair re-ask, HTTP
retry with exponential backoff, and usage accounting. HeuristicProvider is a
rule-based planner/hypothesizer that uses NO language model.

Only urllib is used so the package also runs under Pyodide (where the
provider's transport can be swapped via the `urlopen` argument).
"""
from __future__ import annotations

import json
import re
import socket
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from typing import Any, Callable

from .faults import FAULT_TYPES
from .tools import TOOL_SPECS

FAULT_DESCRIPTIONS = {
    "disk_full": "a filesystem ran out of space",
    "oom_kill": "the kernel OOM killer killed a process",
    "clock_skew": "system clock jumped / NTP step broke timestamps",
    "dds_partition": "network link loss partitioned DDS/ROS 2 participants",
    "config_typo": "a misspelled or unknown config key left a parameter unset",
    "lidar_dropout": "the lidar sensor stopped publishing data",
    "thermal_throttle": "CPU overheated and was throttled",
    "dns_failure": "DNS name resolution failed",
    "tls_expiry": "a TLS certificate expired",
    "motor_overcurrent": "a motor driver tripped on overcurrent",
    "deadlock_timeout": "threads deadlocked on a lock, requests timed out",
    "battery_brownout": "battery voltage dropped below cutoff",
}

ACTION_SCHEMA = {
    "type": "object",
    "required": ["tool"],
    "properties": {"tool": {"type": "string"}, "args": {"type": "object"}, "reason": {"type": "string"}},
}
CLAIMS_SCHEMA = {
    "type": "object",
    "required": ["claims"],
    "properties": {
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["fault_type", "evidence"],
                "properties": {
                    "fault_type": {"type": "string"},
                    "summary": {"type": "string"},
                    "confidence": {"type": "number"},
                    "evidence": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["line_id", "quote"],
                            "properties": {"line_id": {"type": "string"}, "quote": {"type": "string"}},
                        },
                    },
                },
            },
        }
    },
}

RETRY_HTTP = {408, 429, 500, 502, 503, 504}


class ProviderError(RuntimeError):
    pass


@dataclass
class Usage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    seconds: float = 0.0
    retries: int = 0
    json_repairs: int = 0
    failures: int = 0

    def to_dict(self) -> dict:
        d = asdict(self)
        d["seconds"] = round(d["seconds"], 3)
        return d


# ---------------------------------------------------------------- JSON utils
def extract_json(text: str) -> Any:
    """Pull the first JSON object/array out of model text and repair common damage.

    Handles code fences, prose before/after, trailing commas, single quotes,
    Python literals (True/False/None) and truncated closing brackets.
    """
    if text is None:
        raise ValueError("empty response")
    s = text.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I | re.M)
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass
    start = min([i for i in (s.find("{"), s.find("[")) if i >= 0], default=-1)
    if start < 0:
        raise ValueError("no JSON object found")
    frag = _balanced(s, start)
    for candidate in (frag, _repair(frag)):
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue
    raise ValueError("could not repair JSON")


def _balanced(s: str, start: int) -> str:
    """Substring from start to its matching bracket; closes brackets if truncated."""
    stack, in_str, esc = [], False, False
    for i in range(start, len(s)):
        ch = s[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if stack:
                stack.pop()
            if not stack:
                return s[start: i + 1]
    tail = s[start:]
    if in_str:
        tail += '"'
    return tail + "".join(reversed(stack))


def _repair(s: str) -> str:
    s = re.sub(r",\s*([}\]])", r"\1", s)
    s = re.sub(r"\bTrue\b", "true", s)
    s = re.sub(r"\bFalse\b", "false", s)
    s = re.sub(r"\bNone\b", "null", s)
    if "'" in s and '"' not in s:
        s = s.replace("'", '"')
    s = re.sub(r"([{,]\s*)([A-Za-z_]\w*)(\s*:)", r'\1"\2"\3', s)  # unquoted keys
    return s


def validate(obj: Any, schema: dict, path: str = "$") -> list[str]:
    """Minimal JSON-schema subset: type, required, properties, items, enum."""
    errs: list[str] = []
    t = schema.get("type")
    types = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float), "boolean": bool}
    if t and not isinstance(obj, types[t]) or (t in ("integer", "number") and isinstance(obj, bool)):
        return [f"{path}: expected {t}"]
    if "enum" in schema and obj not in schema["enum"]:
        errs.append(f"{path}: must be one of {schema['enum']}")
    if t == "object":
        for r in schema.get("required", []):
            if r not in obj:
                errs.append(f"{path}: missing '{r}'")
        for k, sub in schema.get("properties", {}).items():
            if k in obj:
                errs.extend(validate(obj[k], sub, f"{path}.{k}"))
    if t == "array" and "items" in schema:
        for i, item in enumerate(obj):
            errs.extend(validate(item, schema["items"], f"{path}[{i}]"))
    return errs


# ---------------------------------------------------------------- HTTP
def post_json(url: str, payload: dict, headers: dict | None = None, timeout: float = 120.0, retries: int = 4,
              base_delay: float = 1.0, sleep: Callable[[float], None] = time.sleep, urlopen: Callable | None = None,
              usage: Usage | None = None) -> dict:
    """POST JSON with retry + exponential backoff on 408/429/5xx, connection errors and timeouts."""
    opener = urlopen or urllib.request.urlopen
    data = json.dumps(payload).encode()
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    last: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
        try:
            with opener(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code not in RETRY_HTTP:
                raise ProviderError(f"HTTP {exc.code} from {url}") from exc
            ra = exc.headers.get("Retry-After") if exc.headers else None
            delay = float(ra) if ra and ra.replace(".", "", 1).isdigit() else base_delay * (2 ** attempt)
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as exc:
            last = exc
            delay = base_delay * (2 ** attempt)
        if attempt < retries:
            if usage is not None:
                usage.retries += 1
            sleep(min(delay, 30.0))
    raise ProviderError(f"giving up after {retries + 1} attempts: {last}")


# ---------------------------------------------------------------- base
class Provider:
    name = "base"
    model = ""

    def __init__(self) -> None:
        self.usage = Usage()

    def plan(self, state: dict) -> dict:
        raise NotImplementedError

    def hypothesize(self, state: dict) -> dict:
        raise NotImplementedError

    def baseline(self, texts: dict[str, str]) -> dict:
        raise NotImplementedError


def compact(result: Any, max_chars: int = 1500) -> str:
    """Render a tool result as dense text lines for a prompt."""
    lines: list[str] = []

    def ev(e: dict) -> str:
        return f"{e['id']} | {e['level']} | {e['component']} | {e['msg']}"

    if isinstance(result, dict):
        if "error" in result:
            lines.append(f"ERROR: {result['error']}")
        for key in ("matches", "events", "lines"):
            for e in result.get(key, []):
                lines.append(ev(e))
        if "first_fault" in result:
            lines.append("first fault: " + (ev(result["first_fault"]) if result["first_fault"] else "none"))
        if "components" in result:
            lines.append(", ".join(f"{c['component']}({c['worst']},{c['lines']})" for c in result["components"]))
        if "series" in result:
            for k, s in result["series"].items():
                lines.append(f"{k}: n={s['n']} first={s['first']['value']} max={s['max']['value']}@{s['max']['id']} "
                             f"min={s['min']['value']}@{s['min']['id']} last={s['last']['value']}")
        if "a_before_b" in result:
            lines.append(json.dumps(result))
        if "total" in result:
            lines.append(f"(total {result['total']})")
    text = "\n".join(lines) if lines else json.dumps(result)[:max_chars]
    return text if len(text) <= max_chars else text[:max_chars] + "\n...(truncated)"


def _tool_doc() -> str:
    out = []
    for s in TOOL_SPECS:
        props = s["parameters"]["properties"]
        args = ", ".join(f"{k}:{v['type']}" + ("" if k in s["parameters"]["required"] else "?") for k, v in props.items())
        out.append(f"- {s['name']}({args}): {s['description']}")
    return "\n".join(out)


def _fault_doc() -> str:
    return "\n".join(f"- {k}: {v}" for k, v in FAULT_DESCRIPTIONS.items())


PLANNER_SYSTEM = """You are the Planner agent of LogSleuth, an incident investigator for robot and service logs.
You investigate by calling ONE tool per turn. Tools:
{tools}
- finish(): stop when you have enough evidence for a root cause.
Strategy: find what happened shortly BEFORE the first fault; warnings AFTER the first fault are usually consequences.
Useful moves: timeline with level_min WARN, context around the first fault id, search for keywords, metric_series.
Never repeat a call that is already in the notes; finish when you have evidence.
Reply with ONLY a JSON object: {{"tool": "<name>", "args": {{...}}, "reason": "<short>"}}"""

HYPO_SYSTEM = """You are the Hypothesizer agent of LogSleuth. From the investigation notes, propose up to 3 root-cause claims.
Allowed fault_type values:
{faults}
Rules:
- Every claim MUST cite evidence: line ids exactly as shown (e.g. "ros.log:42") and a quote copied VERBATIM from that line.
- The root cause must happen at or BEFORE the first fault. Lines after the first fault are consequences, not causes.
- Order claims from most to least likely. confidence is 0..1.
Reply with ONLY JSON: {{"claims": [{{"fault_type": "...", "summary": "...", "evidence": [{{"line_id": "...", "quote": "..."}}], "confidence": 0.8}}]}}"""

BASELINE_SYSTEM = """You are a log analyst. Read the log bundle and name the single root cause.
Allowed fault_type values:
{faults}
Cite the line(s) that show the root cause using the ids shown before each line, with a verbatim quote.
Reply with ONLY JSON: {{"claims": [{{"fault_type": "...", "summary": "...", "evidence": [{{"line_id": "...", "quote": "..."}}], "confidence": 0.8}}]}}"""


def bundle_prompt_text(texts: dict[str, str], max_chars: int = 30000) -> str:
    out = []
    for fname in sorted(texts):
        for i, line in enumerate(texts[fname].splitlines(), start=1):
            if line.strip():
                out.append(f"{fname}:{i} | {line}")
    text = "\n".join(out)
    return text if len(text) <= max_chars else text[:max_chars] + "\n...(truncated)"


class LLMProvider(Provider):
    """Shared logic for chat-model providers. Subclasses implement _chat()."""

    def __init__(self, model: str, temperature: float = 0.0, max_obs_chars: int = 1500, sleep=time.sleep, urlopen=None):
        super().__init__()
        self.model = model
        self.temperature = temperature
        self.max_obs_chars = max_obs_chars
        self.sleep = sleep
        self.urlopen = urlopen
        self.baseline_ctx = 12288

    def _chat(self, messages: list[dict], num_ctx: int) -> tuple[str, int, int]:
        raise NotImplementedError

    def _ask_json(self, messages: list[dict], schema: dict, num_ctx: int = 8192, tries: int = 2) -> dict:
        """Call the model, extract + validate JSON, re-ask with the error on failure."""
        msgs = list(messages)
        err = ""
        for attempt in range(tries + 1):
            t0 = time.time()
            text, ptok, ctok = self._chat(msgs, num_ctx)
            self.usage.calls += 1
            self.usage.prompt_tokens += ptok
            self.usage.completion_tokens += ctok
            self.usage.seconds += time.time() - t0
            try:
                obj = extract_json(text)
                errs = validate(obj, schema)
                if not errs:
                    return obj
                err = "; ".join(errs[:5])
            except ValueError as exc:
                err = str(exc)
            self.usage.json_repairs += 1
            msgs = list(messages) + [
                {"role": "assistant", "content": (text or "")[:2000]},
                {"role": "user", "content": f"Your reply was invalid ({err}). Reply again with ONLY the JSON object."},
            ]
        self.usage.failures += 1
        raise ProviderError(f"invalid JSON after {tries + 1} attempts: {err}")

    def plan(self, state: dict) -> dict:
        notes = "\n\n".join(
            f"[{i}] {o['tool']}({json.dumps(o['args'])}):\n{compact(o['result'], self.max_obs_chars)}"
            for i, o in enumerate(state["observations"][-6:])
        )
        user = (f"Step {state['step'] + 1} of {state['max_steps']}. Notes so far:\n{notes}\n\n"
                "Which tool next? (or finish)")
        msgs = [{"role": "system", "content": PLANNER_SYSTEM.format(tools=_tool_doc())}, {"role": "user", "content": user}]
        return self._ask_json(msgs, ACTION_SCHEMA)

    def hypothesize(self, state: dict) -> dict:
        notes = "\n\n".join(
            f"{o['tool']}({json.dumps(o['args'])}):\n{compact(o['result'], self.max_obs_chars)}" for o in state["observations"]
        )
        user = f"First fault: {state.get('first_fault_text', 'unknown')}\n\nInvestigation notes:\n{notes[-9000:]}"
        msgs = [{"role": "system", "content": HYPO_SYSTEM.format(faults=_fault_doc())}, {"role": "user", "content": user}]
        return self._ask_json(msgs, CLAIMS_SCHEMA)

    def baseline(self, texts: dict[str, str]) -> dict:
        msgs = [{"role": "system", "content": BASELINE_SYSTEM.format(faults=_fault_doc())},
                {"role": "user", "content": bundle_prompt_text(texts)}]
        return self._ask_json(msgs, CLAIMS_SCHEMA, num_ctx=self.baseline_ctx, tries=1)


class OllamaProvider(LLMProvider):
    name = "ollama"

    def __init__(self, model: str = "qwen2.5:3b", host: str = "http://localhost:11434", timeout: float = 180.0, **kw):
        super().__init__(model, **kw)
        self.host = host.rstrip("/")
        self.timeout = timeout

    def _chat(self, messages, num_ctx):
        payload = {"model": self.model, "messages": messages, "stream": False, "format": "json",
                   "options": {"temperature": self.temperature, "num_ctx": num_ctx, "num_predict": 600, "seed": 7}}
        out = post_json(self.host + "/api/chat", payload, timeout=self.timeout, sleep=self.sleep, urlopen=self.urlopen,
                        usage=self.usage)
        return out.get("message", {}).get("content", ""), int(out.get("prompt_eval_count", 0)), int(out.get("eval_count", 0))


class OpenAICompatProvider(LLMProvider):
    """Any OpenAI-compatible /chat/completions endpoint. Bring your own key: base_url and api_key are arguments."""

    name = "openai"

    def __init__(self, model: str, base_url: str, api_key: str, timeout: float = 120.0, **kw):
        super().__init__(model, **kw)
        if not base_url or not api_key:
            raise ProviderError("OpenAICompatProvider needs base_url and api_key")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _chat(self, messages, num_ctx):
        payload = {"model": self.model, "messages": messages, "temperature": self.temperature,
                   "response_format": {"type": "json_object"}}
        out = post_json(self.base_url + "/chat/completions", payload, headers={"Authorization": f"Bearer {self.api_key}"},
                        timeout=self.timeout, sleep=self.sleep, urlopen=self.urlopen, usage=self.usage)
        usage = out.get("usage") or {}
        content = (out.get("choices") or [{}])[0].get("message", {}).get("content", "")
        return content, int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))


# ---------------------------------------------------------------- heuristic
SIGNATURES: dict[str, str] = {
    "disk_full": r"no space left on device|ENOSPC|Errno 28|\b(?:9[5-9]|100)% (?:full|used)",
    "oom_kill": r"out of memory|oom-kill|killed process",
    "clock_skew": r"clock wrong by|time jump|stepping clock",
    "dds_partition": r"link is down|deauthenticated|participant lost|lease duration expired",
    "config_typo": r"unknown key|unrecognised parameter|did you mean",
    "lidar_dropout": r"packet timeout from|lidar stopped publishing|no scan received",
    "thermal_throttle": r"temperature above threshold|clock throttled|critical temperature",
    "dns_failure": r"name resolution|not responding, all servers|name or service not known|dns server \S+ ?, no response",
    "tls_expiry": r"certificate has expired|certificate expired|handshake (?:failed|aborted)",
    "motor_overcurrent": r"overcurrent|drive fault",
    "deadlock_timeout": r"deadlock|worker pool exhausted|blocked waiting on lock",
    "battery_brownout": r"below cutoff|under cutoff|under-voltage|voltage sag",
}
SIG_GROUPS = [
    ["disk_full", "oom_kill", "thermal_throttle", "deadlock_timeout"],
    ["clock_skew", "dds_partition", "dns_failure", "tls_expiry"],
    ["config_typo", "lidar_dropout", "motor_overcurrent", "battery_brownout"],
]


class HeuristicProvider(Provider):
    """Rule-based planner + hypothesizer. No language model.

    Plan: fixed investigation script over the tools (timeline, signature
    searches, context around the first fault, metrics). Hypothesize: for each
    fault signature found in the tool outputs, propose its hit nearest in time
    to the first fault (in EITHER direction, on purpose: deciding causal order
    is the Verifier's job). Rules were written against the synthetic fault
    taxonomy in faults.py, so its accuracy there is an upper bound, not a
    claim about real-world logs.
    """

    name = "heuristic"
    model = "rules-v1"

    def _script(self, state: dict) -> list[dict]:
        ff = state.get("first_fault_id")
        steps = [{"tool": "timeline", "args": {"level_min": "WARN", "limit": 200}, "reason": "all warnings and errors"}]
        for group in SIG_GROUPS:
            rx = "|".join(f"(?:{SIGNATURES[f]})" for f in group)
            steps.append({"tool": "search", "args": {"regex": rx, "limit": 100}, "reason": "signatures: " + ", ".join(group)})
        if ff:
            steps.append({"tool": "context", "args": {"line_id": ff, "n": 4}, "reason": "what surrounds the first fault"})
        if state.get("has_metrics"):
            steps.append({"tool": "metric_series", "args": {"name": "."}, "reason": "resource trends"})
        return steps

    def plan(self, state: dict) -> dict:
        done = len([o for o in state["observations"] if o.get("by") == "planner"])
        script = self._script(state)
        return script[done] if done < len(script) else {"tool": "finish", "args": {}, "reason": "script complete"}

    def hypothesize(self, state: dict) -> dict:
        seen: dict[str, dict] = {}
        for o in state["observations"]:
            for e in o["result"].get("matches", []) + o["result"].get("events", []) if isinstance(o["result"], dict) else []:
                seen[e["id"]] = e
        ff_ts = state.get("first_fault_ts")
        hits: dict[str, list[tuple[dict, str]]] = {}
        for e in sorted(seen.values(), key=lambda e: (e["ts"], e["id"])):
            for ftype, sig in SIGNATURES.items():
                m = re.search(sig, e["msg"], re.I)
                if m:
                    hits.setdefault(ftype, []).append((e, m.group(0)))
        ranked = []
        for ftype, hs in hits.items():
            # nearest hit to the first fault, plus the earliest hit of the same burst (within 30 s before it)
            near_e, near_q = min(hs, key=lambda h: abs(h[0]["ts"] - ff_ts) if ff_ts is not None else 0.0)
            gap = abs(near_e["ts"] - ff_ts) if ff_ts is not None else 0.0
            burst = [h for h in hs if near_e["ts"] - 30.0 <= h[0]["ts"] <= near_e["ts"]]
            evidence = [{"line_id": burst[0][0]["id"], "quote": burst[0][1]}]
            if burst[0][0]["id"] != near_e["id"]:
                evidence.append({"line_id": near_e["id"], "quote": near_q})
            ranked.append((gap, ftype, near_e, evidence))
        claims = []
        for gap, ftype, e, evidence in sorted(ranked, key=lambda r: (r[0], r[1]))[:4]:
            claims.append({
                "fault_type": ftype,
                "summary": f"{FAULT_DESCRIPTIONS[ftype]} ({e['component']}: {e['msg'][:80]})",
                "evidence": evidence,
                "confidence": round(1.0 / (1.0 + gap / 30.0), 3),
            })
        return {"claims": claims}

    def baseline(self, texts: dict[str, str]) -> dict:
        """Naive single pass, no tools and no ordering: majority vote of signature hits."""
        votes: dict[str, list[tuple[str, str]]] = {}
        for fname in sorted(texts):
            for i, line in enumerate(texts[fname].splitlines(), start=1):
                for ftype, sig in SIGNATURES.items():
                    m = re.search(sig, line, re.I)
                    if m:
                        votes.setdefault(ftype, []).append((f"{fname}:{i}", m.group(0)))
        if not votes:
            return {"claims": []}
        ftype = max(sorted(votes), key=lambda k: len(votes[k]))
        lid, quote = votes[ftype][0]
        return {"claims": [{"fault_type": ftype, "summary": "most frequent signature", "confidence": 0.5,
                            "evidence": [{"line_id": lid, "quote": quote}]}]}


def make_provider(name: str, model: str | None = None, base_url: str | None = None, api_key: str | None = None,
                  host: str | None = None) -> Provider:
    if name == "heuristic":
        return HeuristicProvider()
    if name == "ollama":
        return OllamaProvider(model or "qwen2.5:3b", host=host or "http://localhost:11434")
    if name == "openai":
        return OpenAICompatProvider(model or "gpt-4o-mini", base_url or "", api_key or "")
    raise ValueError(f"unknown provider '{name}'")
