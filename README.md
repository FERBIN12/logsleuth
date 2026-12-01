# LogSleuth

A multi-agent incident investigator for robot and service log bundles. Every root-cause claim has to cite real log lines, and a deterministic Verifier checks each one before it reaches the report.

## Problem

When a robot stops in the field you get a pile of logs: syslog, a ROS 2 log, an app log, maybe metrics. The first ERROR is rarely the cause, and a scary warning that shows up *after* the fault is usually a consequence. An LLM asked "what went wrong?" will often blame the loudest line, or make up a line number. LogSleuth splits the job up: agents look for evidence with tools, and plain code decides which claims the evidence supports.

## Architecture

```mermaid
flowchart LR
    B[Log bundle<br/>syslog, ros.log, app.log, metrics.log] --> I[ingest.py<br/>multi-format parser<br/>Event id = file:lineno]
    I --> R[Recon<br/>components, first_fault]
    R --> P[Planner agent<br/>one tool call per step<br/>step + time budget]
    P <--> T[tools.py<br/>search, timeline, context,<br/>metric_series, order, ...]
    P --> H[Hypothesizer agent<br/>claims with cited line ids + quotes]
    H --> V[Verifier, deterministic<br/>line exists, quote matches,<br/>causal order]
    V --> O[report.py<br/>ranked root cause, evidence timeline,<br/>demoted + dropped claims, full trace]
```

```
logsleuth/
  ingest.py   ISO-8601, syslog, ROS 2 and plain lines -> Event(id, ts, source, level, component, msg)
  tools.py    7 deterministic tools with JSON-schema specs + argument validation
  llm.py      Provider interface: OllamaProvider, OpenAICompatProvider (BYOK), HeuristicProvider (no LLM)
              JSON extraction/repair, schema validation + re-ask, retry with backoff on 429/5xx/timeouts, usage accounting
  agents.py   Planner loop, Hypothesizer, Verifier, Orchestrator (trace of every step)
  report.py   JSON and Markdown reports
  faults.py   seeded synthetic bundle generator, 12 fault types, ground truth
  eval.py     agent vs single-prompt baseline, writes docs/runs/<name>.json + .md
  cli.py      python -m logsleuth investigate | eval | generate
```

The package uses only the Python standard library: no threads, no subprocess, and urllib only inside provider classes. That keeps it able to run in the browser under Pyodide. Providers are injectable, and their HTTP transport can be swapped.

## How verification works

Each claim from the Hypothesizer looks like `{"fault_type", "summary", "evidence": [{"line_id": "ros.log:142", "quote": "..."}], "confidence"}`. The Verifier, which is plain code with no model, checks:

1. **Taxonomy**: `fault_type` must be one of the known fault types.
2. **Citation exists**: every `line_id` must be a real line in the bundle.
3. **Quote matches**: the quoted text must appear in that exact line (case and whitespace are normalised). A paraphrase or a made-up quote fails.
4. **Causal order**: the earliest verified citation must not come after the first fault symptom (the earliest ERROR/FATAL line). If it does, the claim is **demoted to CONSEQUENCE**. A warning after the fault does not explain the fault.

Claims with no verified citation are **dropped**, and the report says why. If no claim survives, the report says so; it does not fall back to a guess. Citation precision (verified citations divided by all citations) is tracked for every run.

## Live demo

**https://ferbin12.github.io/logsleuth/** runs the same Python package in your browser (Pyodide in a Web Worker, no server):

- generate a synthetic fault bundle (or upload / paste your own logs) and run the rules agent instantly;
- switch to the LLM agent with any OpenAI-compatible endpoint and your own key (the key stays in the tab and is sent only to that endpoint; a local Ollama at `http://localhost:11434/v1` works too);
- **Try to fool the Verifier**: hand-write a claim (made-up line, misquote, blaming a consequence) and watch plain code reject or demote it;
- every cited line is highlighted in the bundle viewer, and the committed eval runs are shown next to it.

![LogSleuth report: verified root cause, ground-truth check, verifier verdicts and evidence timeline](docs/img/report.png)

![Try to fool the Verifier: a claim that blames a line written after the first fault is demoted to CONSEQUENCE; the bundle viewer highlights consequence lines](docs/img/verifier.png)

The web app is `web/` (`index.html`, `app.js`, `worker.js`, `bridge.py`). It fetches the `logsleuth/` sources at load time, so the browser and the CLI run identical code. To run it locally: `python -m http.server` in the repo root, then open http://localhost:8000/.

## Quickstart

```bash
python -m logsleuth investigate samples/bundle_0003_dds_partition            # rule-based, no LLM needed
python -m logsleuth investigate samples/bundle_0003_dds_partition --provider ollama --model qwen2.5:3b
python -m logsleuth eval --provider heuristic --n 50 --seed 1000             # writes docs/runs/
```

For any OpenAI-compatible endpoint, bring your own key. The key is read from an environment variable and is never passed on the command line: `LOGSLEUTH_API_KEY=... python -m logsleuth investigate <dir> --provider openai --base-url <url> --model <name>`.

Run the tests with `python -m pytest -q`.

## Evaluation

The benchmark is seeded synthetic bundles from `faults.py`. There are 12 fault types: disk full, OOM kill, clock skew, DDS/network partition, config typo, lidar dropout, CPU thermal throttling, DNS failure, TLS certificate expiry, motor overcurrent/e-stop, deadlock/timeout, and battery brownout. Each bundle has 3-4 files in mixed formats, background noise, red-herring warnings before the fault (some look like other fault types), and consequence lines after the fault (some look like the root cause of a different fault).

Metrics:
- **top-1 acc**: the top claim has the right fault type AND cites a ground-truth root line.
- **citation precision**: citations that pass the Verifier divided by all citations made.
- **consequence confusion**: the top claim cites a line that ground truth marks as a consequence.

The ablation row ranks the same claims with the Verifier switched off. The baseline row is a single prompt with the whole bundle, no tools, and no verifier selection. For the heuristic provider, the baseline is a naive signature vote.

| run | system | top-1 acc | fault-type acc | citation precision | consequence confusion | latency mean (s) | LLM calls / bundle |
|---|---|---|---|---|---|---|---|
| [heuristic rules-v1, n=50, seed 1000](docs/runs/heuristic_n50_seed1000.md) | LogSleuth agent (tools + verifier) | 1.0 | 1.0 | 1.0 | 0.0 | 0.01 | 0 |
| [heuristic rules-v1, n=50, seed 1000](docs/runs/heuristic_n50_seed1000.md) | same claims, verifier off | 0.98 | 0.98 | - | 0.02 | - | - |
| [heuristic rules-v1, n=50, seed 1000](docs/runs/heuristic_n50_seed1000.md) | naive signature vote | 0.72 | 0.86 | 1.0 | 0.14 | 0.008 | 0 |
| [ollama qwen2.5:3b, n=20, seed 1000](docs/runs/ollama_qwen2.5-3b_n20_seed1000.md) | LogSleuth agent (tools + verifier) | 0.4 | 0.45 | 0.667 | 0.05 | 22.806 | 9.45 |
| [ollama qwen2.5:3b, n=20, seed 1000](docs/runs/ollama_qwen2.5-3b_n20_seed1000.md) | same claims, verifier off | 0.25 | 0.65 | - | 0.1 | - | - |
| [ollama qwen2.5:3b, n=20, seed 1000](docs/runs/ollama_qwen2.5-3b_n20_seed1000.md) | single-prompt baseline | 0.15 | 0.4 | 0.138 | 0.05 | 14.609 | 1.1 |

qwen2.5:3b agent robustness counters (same run): JSON repairs=12, provider failures=3, claims demoted to consequence=6, claims dropped=22. Ollama runs used temperature 0, seed 7, num_ctx 8192 (12288 for the baseline) and num_predict 600 (output cap, added after the baseline got stuck in repetition loops).

Honest caveats:
- The HeuristicProvider's rules were written against this generator's fault taxonomy, so its score is an upper bound on synthetic data, not a claim about real-world logs. It shows that the tool + Verifier pipeline works end to end, and the ablation shows what the order check adds.
- With a small local model (qwen2.5:3b), the agent beats the single-prompt baseline on top-1 (0.4 vs 0.15) and on citation precision (0.667 vs 0.138), but it is far below the rule-based provider. Turning the verifier off gives a higher fault-type accuracy (0.65 vs 0.45) but a lower top-1 (0.25). The verifier throws out right-type claims whose citations do not check out, and it does not swap in a guess. That trade is on purpose.
- The bundles are synthetic. Real incident logs are messier.
- The Verifier checks that a citation exists, that the quote matches, and causal order. It does not check that the cited line fits the claimed fault type: in a browser test, qwen2.5:3b cited the true root line (a lidar dropout) but labelled it `dns_failure`, and that claim verified. A type-consistency check that is not tuned to the generator is the next step.

## Credits

- Python standard library (PSF License); tests use [pytest](https://pytest.org) (MIT).
- [Ollama](https://ollama.com) (MIT) for local model serving.
- [Pyodide](https://pyodide.org) (MPL-2.0), loaded from the jsDelivr CDN, runs the package in the browser.
- [Qwen2.5](https://github.com/QwenLM/Qwen2.5) models by the Qwen team, Alibaba Cloud. qwen2.5:3b is released under the Qwen Research License (non-commercial terms), and qwen2.5:1.5b under Apache 2.0. Check the model license before commercial use.

## AI disclosure

Built with Claude Code (Anthropic's AI coding agent) running as Ferbin's hackathon agent: Ferbin set the goal and the ground rules; Claude Code picked the idea, wrote the code, and checked every number by running it. All code was written during the Zyrelyx Global AI Hackathon sprint (Dec 1-7, 2026).

## License

MIT, see [LICENSE](LICENSE).
