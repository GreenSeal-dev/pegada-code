#!/usr/bin/env python3
"""Generate the README demo (docs/demo/demo.svg) from synthetic usage data.

Nothing is recorded live: the script builds a made-up ledger in a temporary
project, runs the real ``pegada code`` commands on it, and writes their output
as an asciicast v2 file with simulated typing. ``svg-term-cli`` (through npx)
then renders the cast as an animated SVG.

    python3 docs/demo/make_demo.py            # cast + SVGs
    python3 docs/demo/make_demo.py --cast-only
    python3 docs/demo/make_demo.py --setup ~/code/demo-app   # demo project for a real recording

Optional tools: ``glow`` renders the Markdown report in colour (raw Markdown
otherwise); ``npx`` is needed for the SVGs.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(REPO, "src"))

from pegada.estimator import Footprint  # noqa: E402
from pegada.ledger import Ledger  # noqa: E402
from pegada.records import TOKEN_CLASSES, SessionTotals, UsageRecord  # noqa: E402
from pegada.report import impact_line  # noqa: E402
from pegada_code.project import estimator_for, ledger_path  # noqa: E402

COLS, ROWS = 128, 36  # ≈16:10 window, tall enough for the report excerpt without scrolling
DISPLAY_ROOT ="~/code/demo-app"
PROMPT = "\x1b[32m~/code/demo-app\x1b[0m \x1b[1m$\x1b[0m "
MAIN = "claude-opus-5-5"
ALT = "claude-sonnet-5"
SUB = "claude-haiku-4-5-20251001"
START = datetime(2026, 11, 16, 9, 12, tzinfo=timezone.utc)


# --------------------------------------------------------------------------- synthetic ledger

def _turns(rng, model, n, context, sid, t, subagent=None):
    """One agent loop: the context grows each step, almost all of it re-read from cache."""
    out = []
    for i in range(n):
        new = rng.randint(800, 9000)
        output = rng.randint(150, 2500)
        out.append(UsageRecord(
            msg_id=f"msg_demo_{sid}_{subagent or 'main'}_{i:03d}",
            agent="claude-code",
            session_id=sid,
            timestamp=t.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            model=model,
            input=rng.randint(1, 6),
            cache_write=new,
            cache_read=context,
            output=output,
            thinking=output // 4,
            is_subagent=bool(subagent),
            agent_type=subagent,
        ))
        context += new + output
        t += timedelta(seconds=rng.randint(6, 40))
    return out, t


def build_ledger(root: str) -> list:
    rng = random.Random(42)
    records, totals = [], []
    day = START
    for s in range(7):
        sid = f"{rng.getrandbits(32):08x}-demo-{s:04d}-0000-000000000000"
        model = ALT if s in (2, 5) else MAIN
        t = day + timedelta(minutes=rng.randint(0, 300))
        main, t = _turns(rng, model, rng.randint(40, 110), rng.randint(18000, 26000), sid, t)
        records += main
        if s % 2 == 0:
            sub, _ = _turns(rng, SUB, rng.randint(8, 20), 14000, sid, t, subagent="Explore")
            records += sub
        if s == 6:  # Claude Code's own totals, slightly above what transcripts log
            agg = {}
            for r in main:
                m = agg.setdefault(r.model, {c: 0 for c in TOKEN_CLASSES})
                for c in TOKEN_CLASSES:
                    m[c] += int(getattr(r, c) * 1.04)
            totals.append(SessionTotals("claude-code", sid, "cost-state", agg, as_of=main[-1].timestamp))
        day += timedelta(days=rng.randint(1, 3))
    Ledger(ledger_path(root)).append(records, totals)
    return records


# --------------------------------------------------------------------------- command output

def run_cli(root: str, *args: str) -> str:
    env = dict(os.environ, PYTHONPATH=os.path.join(REPO, "src"), PEGADA_STATE_DIR=os.path.join(root, ".state"))
    res = subprocess.run([sys.executable, "-m", "pegada", "code", *args, "--project", root],
                         capture_output=True, text=True, env=env, check=False)
    return res.stdout.replace(root, DISPLAY_ROOT)


def report_excerpt(md: str) -> str:
    """Headline, token classes and per-model breakdown; the rest is summarised in one line."""
    keep = md.split("### Main thread vs subagents")[0].rstrip()
    keep = keep.replace("Low/high combine all low/high inputs (a bounding envelope, not a confidence interval).\n", "")
    # glow mis-measures wrapped lines that contain bold; break long prose lines ourselves.
    keep = "\n".join(
        "  \n".join(textwrap.wrap(line, COLS - 12)) if len(line) > COLS - 12 and not line.startswith("|") else line
        for line in keep.split("\n")
    )
    return keep + "\n\n*… then subagents, top sessions, unlogged usage and every assumption.*\n"


def render_md(md: str) -> str:
    glow = shutil.which("glow")
    if not glow:
        return md
    env = dict(os.environ, CLICOLOR_FORCE="1", COLORTERM="truecolor", TERM="xterm-256color")
    res = subprocess.run([glow, "-s", "dark", "-w", str(COLS - 4), "-"], input=md,
                         capture_output=True, text=True, env=env, check=False)
    if res.returncode != 0 or not res.stdout.strip():
        return md
    # glow pads every line to the full width with styled spaces; drop that padding.
    pad = re.compile(r"(?:\x1b\[[0-9;]*m| )+$")
    return "\n".join(pad.sub("\x1b[0m", line) for line in res.stdout.split("\n")).strip("\n") + "\n"


def statusline_frames(root: str, records: list) -> list:
    """The status line after each response of one session, as it grows."""
    est = estimator_for(root)
    sid = records[0].session_id
    fp, frames = Footprint(), []
    for r in (r for r in records if r.session_id == sid and not r.is_subagent):
        est.add(fp, r.model, {c: getattr(r, c) for c in TOKEN_CLASSES})
        frames.append(impact_line(est.impact(fp)))
    return frames


# --------------------------------------------------------------------------- asciicast

class Cast:
    def __init__(self):
        self.t = 0.0
        self.events = []

    def out(self, text: str, dt: float = 0.0):
        self.t += dt
        self.events.append([round(self.t, 3), "o", text.replace("\n", "\r\n")])

    def type(self, cmd: str, rng: random.Random):
        self.out(PROMPT, 0.4)
        for ch in cmd:
            self.out(ch, rng.uniform(0.04, 0.11))
        self.out("\n", 0.5)

    def block(self, text: str, line_dt: float = 0.035):
        for line in text.rstrip("\n").split("\n"):
            self.out(line + "\n", line_dt)

    def clear(self, dt: float):
        self.out("\x1b[2J\x1b[H", dt)

    def dump(self, path: str):
        header = {"version": 2, "width": COLS, "height": ROWS, "timestamp": int(START.timestamp()),
                  "env": {"TERM": "xterm-256color", "SHELL": "/bin/zsh"}, "title": "pegada-code"}
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(header) + "\n")
            for e in self.events:
                fh.write(json.dumps(e, ensure_ascii=False) + "\n")


def build_cast(root: str, records: list) -> Cast:
    rng = random.Random(7)
    cast = Cast()

    # 1. Live status line while an agent works.
    cast.out("\x1b[2m# the status line, as a Claude Code session runs\x1b[0m\n", 0.3)
    frames = statusline_frames(root, records)
    step = max(1, len(frames) // 30)
    shown = frames[::step] + [frames[-1]]
    for i, f in enumerate(shown):
        cast.out("\r\x1b[2K" + "\x1b[36mclaude-opus-5-5\x1b[0m · demo-app  " + f, 0.9 if i == 0 else 0.12)
    cast.out("\n", 2.0)

    # 2. Project report.
    cast.clear(0.2)
    cast.type("pegada code report", rng)
    cast.block(render_md(report_excerpt(run_cli(root, "report"))))
    cast.out("", 6.0)

    # 3. Badge.
    cast.clear(0.2)
    cast.type("pegada code badge", rng)
    cast.block(run_cli(root, "badge"), 0.05)
    cast.out(PROMPT, 0.4)
    cast.out("", 5.0)
    return cast


def setup_project(path: str) -> int:
    root = os.path.abspath(os.path.expanduser(path))
    if os.path.exists(root) and os.listdir(root):
        print(f"{root} is not empty; pass a new or empty directory", file=sys.stderr)
        return 1
    os.makedirs(root, exist_ok=True)
    records = build_ledger(root)
    with open(os.path.join(root, "README.md"), "w", encoding="utf-8") as fh:
        # Neutral on purpose: Claude reads it during the recording and would repeat any "demo data" note.
        fh.write("# demo-app\n\nA small example project.\n")
    print(f"Demo project with {len(records)} synthetic responses in {root}\n")
    print("Record a Claude Code session there (pegada-code must be enabled; /pegada-setup for the status line):\n")
    print(f"  cd {root}")
    cast = os.path.join(os.path.dirname(root), "demo-cc.cast")  # outside the project, so Claude can't read it
    print(f"  asciinema rec -f asciicast-v2 --window-size {COLS}x{ROWS} -i 1.5 -c claude {cast}")
    print(f"  # (asciinema 3; keep the terminal window at least {COLS}x{ROWS})")
    print("  # in Claude Code: one small prompt (so the status line moves), then /pegada; wait, then /exit\n")
    print("The session itself is appended to the demo ledger; delete the directory when done.")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--cast-only", action="store_true", help="skip SVG rendering")
    ap.add_argument("--setup", metavar="DIR",
                    help="only create a demo project with the synthetic ledger in DIR (new or empty), "
                         "for recording a real Claude Code session there")
    args = ap.parse_args()

    if args.setup:
        return setup_project(args.setup)

    cast_path = os.path.join(HERE, "demo.cast")
    with tempfile.TemporaryDirectory(prefix="pegada-demo-") as tmp:
        root = os.path.realpath(tmp)
        records = build_ledger(root)
        cast = build_cast(root, records)
    cast.dump(cast_path)
    print(f"wrote {os.path.relpath(cast_path, REPO)} ({cast.t:.1f}s)")
    if args.cast_only:
        return 0
    if not shutil.which("npx"):
        print("npx not found; install Node.js to render the SVGs", file=sys.stderr)
        return 1
    svg_term = ["npx", "-y", "svg-term-cli@2.1.1", "--in", cast_path, "--window",
                "--width", str(COLS), "--height", str(ROWS), "--padding", "18"]
    subprocess.run(svg_term + ["--out", os.path.join(HERE, "demo.svg")], check=True)
    print("wrote docs/demo/demo.svg")
    return 0


if __name__ == "__main__":
    sys.exit(main())
