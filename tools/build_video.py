"""Compose the LogSleuth demo: problem card + architecture card + captioned live recording + results card + closing card.
Usage: build_video.py VIDEODIR  (needs raw.webm + captions.json from record_demo.py). 1440x900, captions burned in, silent audio."""
import json, os, subprocess, sys
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

d = Path(sys.argv[1]); W, H, VH = 1440, 900, 810
F = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"; FB = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FM = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"
BG, INK, ACC, OK, BAD, MUT, BOX = (15, 20, 25), (221, 229, 238), (79, 179, 255), (63, 191, 127), (239, 95, 95), (138, 153, 168), (28, 37, 47)
f = lambda path, s: ImageFont.truetype(path, s)


def card(name, title, lines, size=31):
    im = Image.new("RGB", (W, H), BG); g = ImageDraw.Draw(im)
    g.rectangle((0, 0, W, 12), fill=ACC)
    g.text((100, 80), title, font=f(FB, 54), fill=ACC); y = 185
    for ln in lines:
        if not ln: y += 20; continue
        font, col = f(F, size), INK
        if ln[0] == "*": font, ln = f(FB, size), ln[1:]
        elif ln[0] == "!": font, col, ln = f(FB, size), BAD, ln[1:]
        elif ln[0] == "+": font, col, ln = f(FB, size), OK, ln[1:]
        elif ln[0] == "#": font, ln = f(FM, size - 6), ln[1:]
        elif ln[0] == "~": font, col, ln = f(F, size - 6), MUT, ln[1:]
        cur = ""
        for w in ln.split(" "):
            if cur and g.textlength(cur + " " + w, font=font) > W - 200:
                g.text((100, y), cur, font=font, fill=col); y += int(size * 1.45); cur = w
            else:
                cur = (cur + " " + w) if cur else w
        g.text((100, y), cur, font=font, fill=col); y += int(size * 1.6)
    im.save(d / f"{name}.png")


def arch():
    im = Image.new("RGB", (W, H), BG); g = ImageDraw.Draw(im)
    g.rectangle((0, 0, W, 12), fill=ACC); g.text((100, 60), "Architecture", font=f(FB, 54), fill=ACC)
    def box(x, y, w, h, t, sub, col=ACC):
        g.rounded_rectangle((x, y, x + w, y + h), 14, fill=BOX, outline=col, width=3)
        g.text((x + 18, y + 14), t, font=f(FB, 26), fill=INK)
        for i, s in enumerate(sub): g.text((x + 18, y + 54 + i * 30), s, font=f(F, 20), fill=MUT)
    def arrow(x1, y1, x2, y2):
        g.line((x1, y1, x2, y2), fill=INK, width=3)
        import math; a = math.atan2(y2 - y1, x2 - x1)
        g.polygon([(x2, y2), (x2 - 16 * math.cos(a - .4), y2 - 16 * math.sin(a - .4)), (x2 - 16 * math.cos(a + .4), y2 - 16 * math.sin(a + .4))], fill=INK)
    box(60, 170, 300, 150, "Log bundle", ["syslog, ros.log, app.log,", "metrics: mixed formats"])
    box(430, 170, 300, 150, "ingest.py", ["every line -> Event", "id = file:lineno"])
    box(800, 170, 300, 150, "Recon tools", ["components,", "first_fault (first ERROR)"])
    box(1130, 380, 260, 240, "tools.py", ["search(regex)", "timeline, context", "metric_series", "order(a, b)", "JSON-schema args"])
    box(800, 380, 290, 150, "Planner agent", ["LLM, 1 tool call/step,", "step + time budget"], OK)
    box(430, 380, 310, 150, "Hypothesizer agent", ["claims with cited", "line ids + quotes"], OK)
    box(60, 380, 310, 200, "Verifier (plain code)", ["line exists?", "quote matches line?", "evidence BEFORE first", "fault? else CONSEQUENCE"], BAD)
    box(60, 650, 640, 130, "Report", ["ranked root cause, evidence timeline,", "demoted + dropped claims with reasons, full trace"])
    box(760, 650, 630, 130, "Providers (injectable)", ["Ollama, any OpenAI-compatible (BYOK), rules-only", "retry + backoff, JSON repair + re-ask, usage counted"])
    arrow(360, 245, 430, 245); arrow(730, 245, 800, 245); arrow(950, 320, 950, 380); arrow(1090, 455, 1130, 455)
    arrow(800, 455, 740, 455); arrow(430, 455, 370, 455); arrow(215, 580, 215, 650)
    g.text((100, 820), "Same Python package runs as a CLI and in the browser (Pyodide). Standard library only.", font=f(F, 24), fill=MUT)
    im.save(d / "c_arch.png")


card("c0", "LogSleuth", [
    "*A robot stops in the field. You get a pile of logs.",
    "syslog, ROS 2 log, app log, metrics. Hundreds of lines, mixed formats.",
    "",
    "!The first ERROR is rarely the cause.",
    "!A scary warning that shows up AFTER the fault is a consequence.",
    "Ask an LLM \"what went wrong?\" and it often blames the loudest line,",
    "or cites a line number that does not exist.",
    "",
    "*LogSleuth: agents gather evidence with tools; plain code decides",
    "*which claims the evidence supports. No citation, no claim.",
], size=31)
arch()
card("c1", "Measured results (docs/runs)", [
    "~20 seeded synthetic bundles, 12 fault types, qwen2.5:3b on a laptop (Ollama, temperature 0)",
    "",
    "#System                                top-1   type acc   citation precision",
    "#LogSleuth agent (tools + verifier)    0.40    0.45       0.667",
    "#Same claims, verifier off             0.25    0.65       -",
    "#Single prompt, whole bundle           0.15    0.40       0.138",
    "",
    "top-1 = right fault type AND cites a ground-truth root line.",
    "The agent beats the single prompt 0.40 vs 0.15; citation precision 0.667 vs 0.138.",
    "~Rules-only provider: 1.0 on 50 bundles, but its rules were written for this generator:",
    "~an upper bound, not a claim about real logs.",
    "!Limit: the Verifier does not yet check that a line fits the claimed fault type.",
    "~29 unit tests pass. Bundles are synthetic; real incident logs are messier.",
], size=27)
card("c2", "Try it", [
    "*Live:  ferbin12.github.io/logsleuth",
    "*Code:  github.com/FERBIN12/logsleuth   (MIT license)",
    "",
    "Python standard library, Pyodide (MPL-2.0) in the browser, Ollama + Qwen2.5 for the local LLM runs.",
    "CLI: python -m logsleuth investigate | eval | generate",
    "",
    "*Built with Claude Code (AI coding agent) running as Ferbin's hackathon agent:",
    "Ferbin set the goal and the ground rules; Claude Code picked the idea, wrote the code,",
    "and checked every number by running it.",
    "",
    "~Captions only, no voice. Zyrelyx Global AI Hackathon, Dec 2026.",
], size=29)


def ts(s): return f"{int(s // 3600)}:{int(s % 3600 // 60):02d}:{s % 60:05.2f}"


caps = json.load(open(d / "captions.json"))
ass = ["[Script Info]", f"PlayResX: {W}", f"PlayResY: {H}", "WrapStyle: 0", "", "[V4+ Styles]",
       "Format: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, BackColour, Bold, Alignment, MarginL, MarginR, MarginV, BorderStyle, Outline, Shadow",
       "Style: C,DejaVu Sans,25,&H00FFFFFF,&H00000000,&H00000000,0,2,30,30,12,1,0,0", "", "[Events]",
       "Format: Layer, Start, End, Style, Text"]
ass += [f"Dialogue: 0,{ts(a)},{ts(b)},C,{t.replace(chr(10), ' ')}" for a, b, t in caps]
(d / "caps.ass").write_text("\n".join(ass) + "\n")
run = lambda *a: subprocess.run([os.path.expanduser("~/bin/heavy"), "ffmpeg", "-v", "error", "-y", *a], check=True)
enc = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "30", "-crf", "20"]
for c, sec in (("c0", 11), ("c_arch", 14), ("c1", 16), ("c2", 9)):
    run("-loop", "1", "-t", str(sec), "-i", str(d / f"{c}.png"), "-vf", "fade=in:0:12", *enc, str(d / f"{c}.mp4"))
run("-i", str(d / "raw.webm"), "-vf", f"scale={W}:{VH},pad={W}:{H}:0:0:color=0x0f1419,ass={d / 'caps.ass'}", *enc, str(d / "live.mp4"))
(d / "list.txt").write_text("".join(f"file '{n}.mp4'\n" for n in ("c0", "c_arch", "live", "c1", "c2")))
run("-f", "concat", "-safe", "0", "-i", str(d / "list.txt"), "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
    "-shortest", *enc, "-c:a", "aac", "-movflags", "+faststart", str(d / "logsleuth_demo.mp4"))
print("ok", d / "logsleuth_demo.mp4")
