"""Record `ironwright demo` into media/demo.svg, the picture at the top of the README.

    python scripts/record_first_run.py

It runs the real command in an empty folder, notes when each line was printed, and draws the lines
at those times. Nothing is typed in, sped up or cut. Two things are changed: the name of the empty
folder reads as ".", and the command that was typed is added on top. The picture plays once and
stays on the last frame. Someone who asked for less motion sees the last frame right away.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "media" / "demo.svg"
COMMAND = "ironwright demo"
CHAR, LINE, PAD = 8.43, 20, 24  # px, for a 14px monospace font
# The words story.py starts a row with. Color marks a state and nothing else.
STATES = {"refused": "fail", "asked": "warn", "approved": "pass", "checked": "pass", "undone": "fail"}
STYLE = """
text{font:14px "Geist Mono",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;fill:#1C2127;white-space:pre}
.bg{fill:#FFFFFF;stroke:#DCE0E5}.label{fill:#5F6B7C}.cmd{fill:#2D72D2}
.pass{fill:#238551}.warn{fill:#C87619}.fail{fill:#CD4246}
@media (prefers-color-scheme:dark){text{fill:#F6F7F9}.bg{fill:#111418;stroke:#2F343C}.label{fill:#ABB3BF}
.cmd{fill:#4C90F0}.pass{fill:#32A467}.warn{fill:#EC9A3C}.fail{fill:#E76A6E}}
@media (prefers-reduced-motion:no-preference){g{animation:in .4s ease both}}
@keyframes in{from{opacity:0}}
"""


def record() -> list[tuple[float, str]]:
    """(seconds since the start, line) for one real run."""
    with tempfile.TemporaryDirectory() as empty:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("IRONWRIGHT_", "UV"))}
        env |= {"PYTHONUNBUFFERED": "1", "PYTHONPATH": str(ROOT)}
        start = time.monotonic()
        with subprocess.Popen([sys.executable, "-m", "ironwright.cli", "demo"], cwd=empty, env=env, text=True,
                              stdout=subprocess.PIPE) as run:
            assert run.stdout
            lines = [(time.monotonic() - start, line.rstrip("\n").replace(str(Path(empty).resolve()), "."))
                     for line in run.stdout]
        if run.returncode:
            sys.exit(f"{COMMAND} ended with {run.returncode}, so nothing was recorded")
    return lines


def _spans(line: str) -> str:
    label = line[2:11].strip()
    if line.startswith("  ") and label and line[2] != " " and line[11:12] == " " and " " not in label:
        kind = STATES.get(label, "label")
        return f'<tspan class="{kind}">{escape(line[:11])}</tspan>{escape(line[11:])}'
    return escape(line)


def draw(lines: list[tuple[float, str]]) -> str:
    rows = [(0.0, f'<tspan class="cmd">$ {COMMAND}</tspan>')] + [(t, _spans(line)) for t, line in lines]
    width = round(max(len(line) for _, line in lines) * CHAR + 2 * PAD)
    height = len(rows) * LINE + 2 * PAD - 6
    body = "\n".join(f'<g style="animation-delay:{t:.2f}s"><text x="{PAD}" y="{PAD + 10 + i * LINE}">{row}</text></g>'
                     for i, (t, row) in enumerate(rows) if row)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
            f'role="img" aria-label="A recorded run of {COMMAND}">\n<style>{STYLE}</style>\n'
            f'<rect class="bg" x=".5" y=".5" width="{width - 1}" height="{height - 1}" rx="6"/>\n{body}\n</svg>\n')


if __name__ == "__main__":
    recorded = record()
    OUT.write_text(draw(recorded))
    print(f"wrote {OUT.relative_to(ROOT)}: {len(recorded)} lines, {recorded[-1][0]:.1f} s")
