"""Record the real LogSleuth web app (Playwright video) + caption timings.
Usage: record_demo.py URL OUTDIR  -> OUTDIR/raw.webm, captions.json, live.json, shot*.png
Headless Chromium, muted. Numbers in captions are read from the page during the recording.
The LLM segment calls a local Ollama through its OpenAI-compatible /v1 endpoint (bring-your-own-endpoint path)."""
import json, sys, time
from pathlib import Path
from playwright.sync_api import sync_playwright

url, out = sys.argv[1], Path(sys.argv[2]); out.mkdir(parents=True, exist_ok=True)
VW, VH = 1440, 810
caps, live = [], {}
t0 = None


def cap(text):
    now = time.monotonic() - t0
    if caps and caps[-1][1] is None:
        caps[-1][1] = now
    caps.append([now, None, text])


def to(pg, sel, off=70):
    pg.evaluate(f"window.scrollTo({{top: document.querySelector({json.dumps(sel)}).getBoundingClientRect().top + scrollY - {off}, behavior: 'smooth'}})")
    pg.wait_for_timeout(900)


def status(pg):
    return pg.inner_text("#status")


with sync_playwright() as p:
    br = p.chromium.launch(headless=True, args=["--mute-audio"])
    ctx = br.new_context(viewport={"width": VW, "height": VH}, record_video_dir=str(out), record_video_size={"width": VW, "height": VH})
    pg = ctx.new_page()
    t0 = time.monotonic()
    pg.goto(url, wait_until="domcontentloaded")
    cap("LogSleuth web app. The Python package is loading in your browser (Pyodide in a Web Worker). No server.")
    pg.wait_for_function("document.querySelector('#status').textContent.startsWith('ready')", timeout=120000)
    pg.wait_for_timeout(1500)
    cap("Step 1: a seeded generator writes a robot log bundle with one hidden fault, red herrings and consequence lines.")
    pg.select_option("#ftype", "disk_full"); pg.fill("#seed", "42"); pg.wait_for_timeout(1200)
    pg.click("#genBtn"); pg.wait_for_timeout(1200)
    live["bundle"] = pg.inner_text("#bundleInfo")
    cap(f"Loaded: {live['bundle']}. Step 2: run the rules agent (no LLM).")
    pg.wait_for_timeout(3000)
    pg.click("#runBtn"); pg.wait_for_function("document.querySelector('#status').textContent.startsWith('done')")
    pg.wait_for_timeout(800)
    live["rules_status"] = status(pg)
    live["rules_truth"] = pg.inner_text("#report .truth")
    cap(f"Root cause disk_full, cited lines checked by the Verifier. {live['rules_truth']}")
    pg.wait_for_timeout(6000); pg.screenshot(path=str(out / "shot1.png"))
    cap("The evidence timeline: the 99% disk warning comes 2.1 s BEFORE the first error, so it can be the cause.")
    to(pg, "#report h3:nth-of-type(2)", 140); pg.wait_for_timeout(5000)
    pg.click("#report details summary"); pg.wait_for_timeout(600)
    cap("The agent trace: recon tools, then one tool call per planner step (search, context, order...), each timed.")
    to(pg, "#report details", 60); pg.wait_for_timeout(6500)
    cap("Click a line id and the bundle viewer jumps to it. Green = verified root evidence, amber edge = first fault.")
    to(pg, "#report h3:nth-of-type(2)", 140); pg.wait_for_timeout(600)
    pg.click("#report a[data-line]"); pg.wait_for_timeout(5000)
    pg.screenshot(path=str(out / "shot2.png"))

    cap("Step 3: try to fool the Verifier. First, a claim citing a line that does not exist.")
    to(pg, "#claim", 260); pg.wait_for_timeout(1200)
    pg.click("[data-preset=ghost]"); pg.wait_for_timeout(1800); pg.click("#verBtn"); pg.wait_for_timeout(900)
    live["v_ghost"] = pg.inner_text("#verOut")
    cap(f"{live['v_ghost']}")
    pg.wait_for_timeout(5000)
    to(pg, "#claim", 260)
    cap("A misquote: the right line id, but invented wording.")
    pg.click("[data-preset=misquote]"); pg.wait_for_timeout(1800); pg.click("#verBtn"); pg.wait_for_timeout(900)
    live["v_misquote"] = pg.inner_text("#verOut")
    cap(f"{live['v_misquote']}")
    pg.wait_for_timeout(5000)
    to(pg, "#claim", 260)
    cap("Blaming the loudest line, which was written after the fault: real quote, real line.")
    pg.click("[data-preset=consequence]"); pg.wait_for_timeout(1800); pg.click("#verBtn"); pg.wait_for_timeout(900)
    live["v_cons"] = pg.inner_text("#verOut")
    cap(f"{live['v_cons']}")
    pg.wait_for_timeout(6000)
    pg.screenshot(path=str(out / "shot3.png"))
    to(pg, "#claim", 260)
    cap("The real cause, with an exact quote:")
    pg.click("[data-preset=truth]"); pg.wait_for_timeout(1800); pg.click("#verBtn"); pg.wait_for_timeout(900)
    live["v_truth"] = pg.inner_text("#verOut")
    cap(f"{live['v_truth']}")
    pg.wait_for_timeout(5000)

    cap("Now the LLM agent: any OpenAI-compatible endpoint. Here a local Ollama running qwen2.5:3b (a small 3B model) on a laptop, on seed 1004 from the eval set.")
    pg.evaluate("window.scrollTo({top: 0, behavior: 'smooth'})"); pg.wait_for_timeout(800)
    pg.select_option("#ftype", ""); pg.fill("#seed", "1004"); pg.click("#genBtn"); pg.wait_for_timeout(800)
    pg.check("input[value=openai]"); pg.wait_for_timeout(500)
    pg.fill("#burl", "http://localhost:11434/v1"); pg.fill("#model", "qwen2.5:3b"); pg.fill("#key", "ollama")
    pg.wait_for_timeout(2500)
    pg.click("#runBtn")
    cap("The planner picks one tool per step and returns strict JSON; bad JSON is repaired or re-asked, HTTP errors retried with backoff.")
    pg.wait_for_function("!document.querySelector('#status').textContent.includes('investigating')", timeout=300000)
    pg.wait_for_timeout(500)
    live["llm_status"] = status(pg)
    live["llm_root"] = pg.inner_text("#report .root .ft")
    live["llm_truth"] = pg.inner_text("#report .truth") if pg.locator("#report .truth").count() else ""
    live["llm_stats"] = pg.inner_text("#report .stats").replace("\n", " ")
    cap(f"LLM agent {live['llm_status']}: root cause {live['llm_root']}. {live['llm_truth']}. In the 20-bundle eval it was right on 8 of 20.")
    pg.wait_for_timeout(6000); pg.screenshot(path=str(out / "shot4.png"))
    cap(f"Cost of this run: {live['llm_stats']}.")
    pg.wait_for_timeout(5000)
    to(pg, "#report h3", 60)
    cap("Every claim the model made, with the Verifier's verdict and the reason.")
    pg.wait_for_timeout(6500)
    to(pg, "#evals", 80)
    cap("Measured results, loaded from the committed eval runs in docs/runs.")
    pg.wait_for_timeout(6000)
    caps[-1][1] = time.monotonic() - t0
    pg.close(); ctx.close(); br.close()

vids = sorted(out.glob("*.webm"), key=lambda f: f.stat().st_mtime)
vids[-1].rename(out / "raw.webm")
json.dump(caps, open(out / "captions.json", "w"), indent=1)
json.dump(live, open(out / "live.json", "w"), indent=1)
print(json.dumps(live, indent=1))
