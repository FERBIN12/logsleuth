# Eval run: ollama_qwen2.5-3b_n20_seed1000

- command: `python -m logsleuth eval --provider ollama --model qwen2.5:3b --n 20 --seed 1000 --time-limit 2100 --name ollama_qwen2.5-3b_n20_seed1000`
- timestamp (UTC): 2026-12-01T06:55:31Z
- provider: ollama, model: qwen2.5:3b, seed: 1000, bundles: 20
- wall time: 748.4 s, python 3.12.3

| system | top-1 acc | fault-type acc | citation precision | consequence confusion | latency mean (s) | LLM calls / bundle | tokens / bundle |
|---|---|---|---|---|---|---|---|
| LogSleuth agent (tools + verifier) | 0.4 | 0.45 | 0.667 | 0.05 | 22.806 | 9.45 | 12093.5 |
| same claims, verifier off (ablation) | 0.25 | 0.65 | - | 0.1 | - | - | - |
| single-prompt baseline (whole bundle, no tools, no verifier) | 0.15 | 0.4 | 0.138 | 0.05 | 14.609 | 1.1 | 10002.0 |

Agent robustness counters: retries=0, JSON repairs=12, provider failures=3, claims demoted to consequence=6, claims dropped=22.

top-1 acc = top claim has the right fault type AND cites a ground-truth root line. Citation precision = citations that pass the verifier / all citations made. Consequence confusion = top claim cites a line that ground truth marks as a consequence.
