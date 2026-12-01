"""Command line: investigate | eval | generate."""
from __future__ import annotations

import argparse
import os
import shlex
import sys

from . import report
from .agents import Orchestrator
from .eval import evaluate, write_run
from .faults import generate_suite
from .ingest import load_bundle
from .llm import make_provider


def _provider_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--provider", choices=["heuristic", "ollama", "openai"], default="heuristic")
    p.add_argument("--model", default=None, help="model name (ollama default qwen2.5:3b)")
    p.add_argument("--base-url", default=os.environ.get("LOGSLEUTH_BASE_URL"), help="OpenAI-compatible base URL")
    p.add_argument("--api-key-env", default="LOGSLEUTH_API_KEY", help="env var holding the API key (never pass keys on the command line)")
    p.add_argument("--ollama-host", default="http://localhost:11434")
    p.add_argument("--max-steps", type=int, default=8)


def _make(args):
    return make_provider(args.provider, args.model, args.base_url, os.environ.get(args.api_key_env), args.ollama_host)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="logsleuth", description="Multi-agent incident investigator for log bundles")
    sub = ap.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("investigate", help="investigate one bundle directory")
    pi.add_argument("bundle_dir")
    _provider_args(pi)
    pi.add_argument("--format", choices=["md", "json"], default="md")
    pi.add_argument("--out", default=None, help="write report here instead of stdout")

    pe = sub.add_parser("eval", help="evaluate on seeded synthetic bundles")
    _provider_args(pe)
    pe.add_argument("--n", type=int, default=50)
    pe.add_argument("--seed", type=int, default=1000)
    pe.add_argument("--name", default=None, help="run name (docs/runs/<name>.json/.md)")
    pe.add_argument("--out-dir", default=os.path.join("docs", "runs"))
    pe.add_argument("--no-baseline", action="store_true")
    pe.add_argument("--no-agent", action="store_true")
    pe.add_argument("--time-limit", type=float, default=None, help="stop starting new bundles after this many seconds")

    pg = sub.add_parser("generate", help="write synthetic bundles with ground truth")
    pg.add_argument("out_dir")
    pg.add_argument("--n", type=int, default=12)
    pg.add_argument("--seed", type=int, default=0)

    args = ap.parse_args(argv)
    if args.cmd == "investigate":
        bundle = load_bundle(args.bundle_dir)
        result = Orchestrator(_make(args), max_steps=args.max_steps).run(bundle)
        text = report.to_json(result) if args.format == "json" else report.to_markdown(result)
        if args.out:
            with open(args.out, "w", encoding="utf-8") as fh:
                fh.write(text)
        else:
            print(text)
        return 0
    if args.cmd == "eval":
        provider = _make(args)
        name = args.name or f"{args.provider}_{(provider.model or '').replace(':', '-')}_n{args.n}_s{args.seed}"
        res = evaluate(provider, args.n, args.seed, run_agent=not args.no_agent, run_base=not args.no_baseline,
                       max_steps=args.max_steps, time_limit_s=args.time_limit, log=lambda m: print(m, file=sys.stderr))
        argv_used = argv if argv is not None else sys.argv[1:]
        meta = {"command": "python -m logsleuth " + " ".join(shlex.quote(a) for a in argv_used), "provider": provider.name,
                "model": provider.model, "seed": args.seed, "requested": args.n, "max_steps": args.max_steps}
        j, m = write_run(res, name, args.out_dir, meta)
        print(open(m, encoding="utf-8").read())
        print(f"wrote {j} and {m}", file=sys.stderr)
        return 0
    if args.cmd == "generate":
        for p in generate_suite(args.out_dir, args.n, args.seed):
            print(p)
        return 0
    return 2
