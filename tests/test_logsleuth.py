import io
import json
import urllib.error

import pytest

from logsleuth import cli
from logsleuth.agents import Orchestrator, Verifier
from logsleuth.eval import evaluate
from logsleuth.faults import FAULT_TYPES, generate_bundle, write_bundle
from logsleuth.ingest import load_bundle, load_texts, parse_line, parse_text
from logsleuth.llm import (HeuristicProvider, LLMProvider, OllamaProvider, ProviderError, extract_json, post_json,
                           validate, CLAIMS_SCHEMA)
from logsleuth.tools import Toolbox

APP = """2026-12-01T10:00:00.000Z INFO [api] GET /v1/status 200 12ms
2026-12-01T10:00:05.500Z WARN [storage] filesystem /data is 99% full (12 MB free)
2026-12-01T10:00:09.000Z ERROR [recorder] write failed: [Errno 28] No space left on device
2026-12-01T10:00:30.000Z WARN [db] sqlite: database or disk is full, retrying commit
"""
ROS = """[INFO] [1796119200.100000] [amcl]: pose estimate updated
[WARN] [1796119215.000000] [collision_monitor]: no scan received on /scan for 2.0 s
continuation line without a timestamp
"""
SYS = """Dec  1 10:00:01 robot01 systemd[1]: Started Session 4 of user robot.
Dec  1 10:00:20 robot01 kernel: e1000e eth1: Link is Down
"""
METRICS = """2026-12-01T10:00:00.000Z INFO [metrics] disk_used_pct=90.1 cpu_temp_c=55.0
2026-12-01T10:00:10.000Z INFO [metrics] disk_used_pct=99.9 cpu_temp_c=56.0
"""


@pytest.fixture
def bundle():
    return load_texts({"app.log": APP, "ros.log": ROS, "syslog": SYS, "metrics.log": METRICS}, "tiny")


# ---------------------------------------------------------------- parsers
def test_parse_iso():
    e = parse_line("2026-12-01T10:00:09.250Z ERROR [recorder] write failed", "app.log", 3)
    assert (e.id, e.level, e.component, e.msg, e.fmt) == ("app.log:3", "ERROR", "recorder", "write failed", "iso8601")
    assert e.ts == pytest.approx(1796119209.25)


def test_parse_iso_offset():
    e = parse_line("2026-12-01T05:00:00-05:00 INFO [x] hi", "a.log", 1)
    assert e.ts == pytest.approx(1796119200.0)


def test_parse_syslog_infers_level():
    e = parse_line("Dec  1 10:00:20 robot01 kernel: Out of memory: Killed process 42 (planner)", "syslog", 2, year=2026)
    assert e.fmt == "syslog" and e.component == "kernel" and e.level == "ERROR"
    assert e.ts == pytest.approx(1796119220.0)
    e2 = parse_line("Dec  1 10:00:20 robot01 CRON[77]: (root) CMD (true)", "syslog", 3)
    assert e2.component == "CRON" and e2.level == "INFO"


def test_parse_ros2():
    e = parse_line("[WARN] [1796119215.5] [lidar_driver]: packet timeout", "ros.log", 9)
    assert (e.level, e.component, e.fmt, e.ts) == ("WARN", "lidar_driver", "ros2", 1796119215.5)


def test_plain_fallback_inherits_timestamp():
    evs = parse_text(ROS, "ros.log")
    assert evs[-1].fmt == "plain" and evs[-1].ts == evs[-2].ts and evs[-1].id == "ros.log:3"


def test_bundle_sorted_and_year_guess(tmp_path):
    for name, text in {"app.log": APP, "syslog": SYS, "ground_truth.json": "{}"}.items():
        (tmp_path / name).write_text(text)
    b = load_bundle(str(tmp_path))
    assert [e.ts for e in b.events] == sorted(e.ts for e in b.events)
    assert "ground_truth.json" not in b.files
    assert b.get("syslog:2").ts == pytest.approx(1796119220.0)


# ---------------------------------------------------------------- tools
def test_first_fault_and_components(bundle):
    tb = Toolbox(bundle)
    assert tb.call("first_fault")["first_fault"]["id"] == "app.log:3"
    comps = {c["component"]: c for c in tb.call("components")["components"]}
    assert comps["recorder"]["worst"] == "ERROR"


def test_search_and_timeline(bundle):
    tb = Toolbox(bundle)
    r = tb.call("search", {"regex": "no space|disk", "limit": 10})
    assert [m["id"] for m in r["matches"]] == ["metrics.log:1", "app.log:3", "metrics.log:2", "app.log:4"]
    t = tb.call("timeline", {"level_min": "ERROR"})
    assert [e["id"] for e in t["events"]] == ["app.log:3"]
    t2 = tb.call("timeline", {"level_min": "WARN", "component": "collision_monitor"})
    assert [e["id"] for e in t2["events"]] == ["ros.log:2"]


def test_context(bundle):
    r = Toolbox(bundle).call("context", {"line_id": "app.log:3", "n": 1})
    assert [e["id"] for e in r["lines"]] == ["app.log:2", "app.log:3", "app.log:4"]
    assert "error" in Toolbox(bundle).call("context", {"line_id": "app.log:99"})


def test_metric_series(bundle):
    s = Toolbox(bundle).call("metric_series", {"name": "disk"})["series"]["disk_used_pct"]
    assert s["n"] == 2 and s["max"]["value"] == 99.9 and s["max"]["id"] == "metrics.log:2"


def test_order(bundle):
    r = Toolbox(bundle).call("order", {"a_id": "app.log:2", "b_id": "app.log:3"})
    assert r["a_before_b"] and r["first"] == "app.log:2" and r["gap_s"] == 3.5


def test_tool_arg_validation(bundle):
    tb = Toolbox(bundle)
    assert "error" in tb.call("search", {})
    assert "error" in tb.call("search", {"regex": "("})
    assert "error" in tb.call("search", {"regex": "x", "limit": "5"})
    assert "error" in tb.call("nope", {})
    assert "error" in tb.call("timeline", {"level_min": "LOUD"})


# ---------------------------------------------------------------- verifier
def claim(ft, *cites, conf=0.5):
    return {"fault_type": ft, "evidence": [{"line_id": l, "quote": q} for l, q in cites], "confidence": conf}


def test_verifier_accepts_good_claim(bundle):
    v = Verifier(bundle, Toolbox(bundle).first_fault_event())
    r = v.check(claim("disk_full", ("app.log:2", "99% full"), ("app.log:3", "No space left on device")))
    assert r["status"] == "verified" and r["root_event"]["id"] == "app.log:2" and r["lead_s"] == 3.5


def test_verifier_rejects_missing_line(bundle):
    r = Verifier(bundle, None).check(claim("disk_full", ("app.log:42", "No space left")))
    assert r["status"] == "dropped" and any("does not exist" in x for x in r["reasons"])


def test_verifier_rejects_wrong_quote(bundle):
    r = Verifier(bundle, None).check(claim("disk_full", ("app.log:3", "out of memory")))
    assert r["status"] == "dropped" and any("quote not found" in x for x in r["reasons"])


def test_verifier_rejects_empty_quote_and_unknown_type(bundle):
    assert Verifier(bundle, None).check(claim("disk_full", ("app.log:3", " ")))["status"] == "dropped"
    r = Verifier(bundle, None).check(claim("gremlins", ("app.log:3", "No space")))
    assert r["status"] == "dropped" and "unknown fault_type" in r["reasons"][0]
    assert Verifier(bundle, None).check({"fault_type": "disk_full"})["status"] == "dropped"


def test_verifier_demotes_consequence(bundle):
    v = Verifier(bundle, Toolbox(bundle).first_fault_event())
    r = v.check(claim("lidar_dropout", ("ros.log:2", "no scan received")))
    assert r["status"] == "consequence" and "AFTER the first fault" in r["reasons"][0]


def test_verifier_ranks_by_confidence(bundle):
    v = Verifier(bundle, Toolbox(bundle).first_fault_event())
    out = v.run([claim("disk_full", ("app.log:3", "No space"), conf=0.4), claim("disk_full", ("app.log:2", "99% full"), conf=0.9),
                 claim("dns_failure", ("app.log:1", "zzzz"))])
    assert [r["claim"]["confidence"] for r in out["ranked"]] == [0.9, 0.4]
    assert out["citations_total"] == 3 and out["citations_verified"] == 2 and len(out["dropped"]) == 1


# ---------------------------------------------------------------- generator
def test_generator_deterministic():
    assert generate_bundle(7) == generate_bundle(7)
    assert generate_bundle(7) != generate_bundle(8)


def test_generator_covers_all_types_and_truth_is_consistent():
    assert len(FAULT_TYPES) >= 10
    for seed in range(len(FAULT_TYPES) * 3):
        texts, truth = generate_bundle(seed)
        assert 3 <= len(texts) <= 4
        b = load_texts(texts)
        for lid in truth["root_line_ids"] + truth["consequence_line_ids"] + [truth["first_fault_id"]]:
            assert b.get(lid) is not None
        ff = b.get(truth["first_fault_id"])
        assert all(b.get(l).ts <= ff.ts for l in truth["root_line_ids"])
        assert all(b.get(l).ts > ff.ts for l in truth["consequence_line_ids"])
        assert truth["herring_line_ids"]
    assert {generate_bundle(s)[1]["fault_type"] for s in range(len(FAULT_TYPES))} == set(FAULT_TYPES)


# ---------------------------------------------------------------- end to end
def test_end_to_end_heuristic(tmp_path):
    path = write_bundle(str(tmp_path), 5)
    truth = json.load(open(f"{path}/ground_truth.json"))
    res = Orchestrator(HeuristicProvider()).run(load_bundle(path))
    top = res["root_cause"]
    assert top["claim"]["fault_type"] == truth["fault_type"]
    assert {c["line_id"] for c in top["citations"]} & set(truth["root_line_ids"])
    assert [t["agent"] for t in res["trace"]][:2] == ["recon", "recon"] and res["trace"][-1]["agent"] == "verifier"


def test_eval_heuristic_small():
    out = evaluate(HeuristicProvider(), 12, 0, log=lambda m: None)
    s = out["summary"]
    assert s["n_bundles"] == 12 and s["agent"]["top1_accuracy"] >= 0.9 and s["agent"]["citation_precision"] == 1.0


def test_cli_investigate_and_eval(tmp_path, capsys):
    path = write_bundle(str(tmp_path), 2)
    assert cli.main(["investigate", path, "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["root_cause"] is not None
    assert cli.main(["eval", "--n", "3", "--seed", "0", "--name", "t", "--out-dir", str(tmp_path / "runs")]) == 0
    assert (tmp_path / "runs" / "t.json").exists() and (tmp_path / "runs" / "t.md").exists()


# ---------------------------------------------------------------- llm plumbing
def test_extract_json_repairs():
    assert extract_json('```json\n{"a": 1,}\n```') == {"a": 1}
    assert extract_json('Sure! Here it is: {"tool": "search", "args": {"regex": "x"}} hope that helps') == {"tool": "search", "args": {"regex": "x"}}
    assert extract_json("{'a': True, 'b': None}") == {"a": True, "b": None}
    assert extract_json('{"claims": [{"fault_type": "disk_full"') == {"claims": [{"fault_type": "disk_full"}]}
    with pytest.raises(ValueError):
        extract_json("no json here")


def test_validate_schema():
    assert validate({"claims": [{"fault_type": "x", "evidence": []}]}, CLAIMS_SCHEMA) == []
    assert validate({"claims": [{"evidence": [{"line_id": 3}]}]}, CLAIMS_SCHEMA)


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_post_json_retries_then_succeeds():
    calls, sleeps = [], []

    def opener(req, timeout):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.HTTPError(req.full_url, 429, "slow down", {"Retry-After": "2"}, None)
        if len(calls) == 2:
            raise urllib.error.HTTPError(req.full_url, 503, "busy", {}, None)
        return FakeResp(b'{"ok": true}')

    assert post_json("http://x/api", {}, sleep=sleeps.append, urlopen=opener, base_delay=1.0) == {"ok": True}
    assert sleeps == [2.0, 2.0]  # Retry-After honoured, then 1.0 * 2**1


def test_post_json_gives_up_and_no_retry_on_400():
    def busy(req, timeout):
        raise urllib.error.URLError("refused")

    with pytest.raises(ProviderError):
        post_json("http://x", {}, retries=2, sleep=lambda s: None, urlopen=busy)

    def bad(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 400, "bad", {}, None)

    with pytest.raises(ProviderError, match="HTTP 400"):
        post_json("http://x", {}, sleep=lambda s: None, urlopen=bad)


class ScriptedLLM(LLMProvider):
    """Feeds canned model replies to exercise the real LLM code paths without a server."""

    name = "scripted"

    def __init__(self, replies):
        super().__init__("scripted")
        self.replies = list(replies)

    def _chat(self, messages, num_ctx):
        return self.replies.pop(0), 100, 10


def test_llm_agent_loop_with_repair_and_verifier():
    texts, truth = generate_bundle(0)
    b = load_texts(texts)
    root = truth["root_line_ids"][0]
    root_text = b.line_text(root)
    quote = root_text.split(": ", 1)[-1][:30] if b.get(root).fmt != "iso8601" else b.get(root).msg[:30]
    bad_ff = truth["consequence_line_ids"][0]
    replies = [
        "not json at all",  # planner -> repaired
        '{"tool": "search", "args": {"regex": "error"}, "reason": "look"}',
        '{"tool": "search", "args": {"regex": "error"}}',  # duplicate call -> tool error, loop continues
        '{"tool": "finish"}',
        json.dumps({"claims": [
            {"fault_type": truth["fault_type"], "evidence": [{"line_id": root, "quote": quote}], "confidence": 0.7},
            {"fault_type": "disk_full", "evidence": [{"line_id": "nope.log:1", "quote": "abc def"}], "confidence": 0.9},
            {"fault_type": "lidar_dropout", "evidence": [{"line_id": bad_ff, "quote": b.get(bad_ff).msg[:20]}], "confidence": 0.8},
        ]}),
    ]
    p = ScriptedLLM(replies)
    res = Orchestrator(p, max_steps=5).run(b)
    assert res["root_cause"]["claim"]["fault_type"] == truth["fault_type"]
    assert len(res["dropped"]) == 1 and len(res["consequences"]) == 1
    assert res["usage"]["calls"] == 5 and res["usage"]["json_repairs"] == 1
    assert any("duplicate" in t["result_preview"] for t in res["trace"])


def test_ollama_provider_payload_and_usage():
    seen = {}

    def opener(req, timeout):
        seen["body"] = json.loads(req.data)
        return FakeResp(json.dumps({"message": {"content": '{"tool": "finish"}'}, "prompt_eval_count": 50,
                                    "eval_count": 5}).encode())

    p = OllamaProvider("qwen2.5:3b", urlopen=opener, sleep=lambda s: None)
    assert p.plan({"observations": [], "step": 0, "max_steps": 3}) == {"tool": "finish"}
    assert seen["body"]["format"] == "json" and seen["body"]["model"] == "qwen2.5:3b"
    assert p.usage.prompt_tokens == 50 and p.usage.calls == 1
