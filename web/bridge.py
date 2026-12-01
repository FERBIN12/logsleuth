"""Glue between the browser worker and the logsleuth package (runs inside Pyodide)."""
import json
import urllib.error

from logsleuth import report
from logsleuth.agents import Orchestrator
from logsleuth.faults import FAULT_TYPES, generate_bundle
from logsleuth.ingest import _guess_year, load_texts
from logsleuth.llm import HeuristicProvider, OpenAICompatProvider


class _Resp:
    def __init__(self, body: str):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.body.encode("utf-8")


def js_urlopen(req, timeout=120):
    """urllib-style opener on top of synchronous XMLHttpRequest (allowed inside a Web Worker)."""
    from js import XMLHttpRequest

    x = XMLHttpRequest.new()
    x.open(req.get_method(), req.full_url, False)
    for k, v in req.header_items():
        x.setRequestHeader(k, v)
    x.send(req.data.decode("utf-8") if req.data else None)
    if x.status == 0:
        raise urllib.error.URLError("network or CORS error (the endpoint must allow browser requests)")
    if x.status >= 400:
        raise urllib.error.HTTPError(req.full_url, x.status, str(x.statusText), {}, None)
    return _Resp(str(x.responseText))


def fault_types():
    return json.dumps(FAULT_TYPES)


def generate(seed, fault_type):
    texts, truth = generate_bundle(int(seed), fault_type or None)
    return json.dumps({"files": texts, "truth": truth})


def investigate(files_json, provider, model="", base_url="", api_key="", max_steps=8):
    files = json.loads(files_json)
    bundle = load_texts(files, name="browser-bundle", year=_guess_year(files))
    if provider == "openai":
        prov = OpenAICompatProvider(model or "gpt-4o-mini", base_url, api_key, urlopen=js_urlopen)
    else:
        prov = HeuristicProvider()
    result = Orchestrator(prov, max_steps=int(max_steps)).run(bundle)
    return report.to_json(result)


def verify_claims(files_json, claims_json):
    """Run only the deterministic Verifier on hand-written claims (the 'try to fool it' panel)."""
    from logsleuth.agents import Verifier
    from logsleuth.tools import Toolbox

    files = json.loads(files_json)
    bundle = load_texts(files, name="browser-bundle", year=_guess_year(files))
    ff = Toolbox(bundle).first_fault_event()
    claims = json.loads(claims_json)
    if isinstance(claims, dict):
        claims = claims.get("claims", [claims])
    out = Verifier(bundle, ff).run(claims)
    out["first_fault"] = ff.to_dict() if ff else None
    return json.dumps(out, default=str)
