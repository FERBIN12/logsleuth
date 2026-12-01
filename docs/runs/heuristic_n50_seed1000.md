# Eval run: heuristic_n50_seed1000

- command: `python -m logsleuth eval --provider heuristic --n 50 --seed 1000 --name heuristic_n50_seed1000`
- timestamp (UTC): 2026-12-01T06:13:24Z
- provider: heuristic, model: rules-v1, seed: 1000, bundles: 50
- wall time: 0.6 s, python 3.12.3

| system | top-1 acc | fault-type acc | citation precision | consequence confusion | latency mean (s) | LLM calls / bundle | tokens / bundle |
|---|---|---|---|---|---|---|---|
| LogSleuth agent (tools + verifier) | 1.0 | 1.0 | 1.0 | 0.0 | 0.005 | 0 | 0 |
| same claims, verifier off (ablation) | 0.98 | 0.98 | - | 0.02 | - | - | - |
| naive baseline: signature vote, no tools, no order | 0.72 | 0.86 | 1.0 | 0.14 | 0.004 | 0 | 0 |

Agent robustness counters: retries=0, JSON repairs=0, provider failures=0, claims demoted to consequence=16, claims dropped=0.

top-1 acc = top claim has the right fault type AND cites a ground-truth root line. Citation precision = citations that pass the verifier / all citations made. Consequence confusion = top claim cites a line that ground truth marks as a consequence.
