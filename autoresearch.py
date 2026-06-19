"""
Karpathy-style autoresearch loop on the Claude Agent SDK + AWS Bedrock.

This is an *iterative refinement* loop, not a best-of-identical-runs loop:

  Round 1: GENERATE a candidate program  -> RUN it -> JUDGE it against a rubric
  Round n: REFINE the best candidate so far (using its run result + the judge's
           critique) into a new variation -> RUN -> JUDGE
  Finally: pick the highest-scoring candidate.

So each round produces a *different, hopefully better* program, and the loop
discovers the best way to achieve the goal. See CONTEXT.md for the glossary and
docs/adr/ for the design decisions.

SECURITY NOTE: this executes model-generated Python on your machine. The prompts
constrain it to a stdlib HTTP GET, but read generated/round_*.py before trusting
it. Run in a sandbox if unsure.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

# --- Load local config (.env) and route the Agent SDK through Bedrock --------
# Must run BEFORE importing the SDK: it launches the Claude Code runtime as a
# subprocess and reads these from the environment. Copy .env.example -> .env and
# set AWS_PROFILE there (the .env file is gitignored).
load_dotenv()
os.environ.setdefault("CLAUDE_CODE_USE_BEDROCK", "1")
os.environ.setdefault("AWS_REGION", "us-east-1")
# AWS_PROFILE is read from .env or your shell; if unset, the default AWS
# credential chain is used.

from claude_agent_sdk import (  # noqa: E402  (import intentionally after env setup)
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    TextBlock,
    query,
)
from rich.console import Console  # noqa: E402
from rich.panel import Panel  # noqa: E402
from rich.rule import Rule  # noqa: E402
from rich.syntax import Syntax  # noqa: E402
from rich.table import Table  # noqa: E402

console = Console()

# --- Configuration -----------------------------------------------------------
MODEL = os.environ.get("BEDROCK_MODEL", "us.anthropic.claude-opus-4-8")  # Bedrock inference-profile id
HTTP_URL = "https://httpbin.org/get"
N_ROUNDS = 3
RUN_TIMEOUT_S = 30
MAX_GEN_ATTEMPTS = 3  # generate -> compile-check -> repair, up to this many times per round
OUT_DIR = Path(__file__).parent / "generated"

CRITERIA = ["correctness", "robustness", "output_quality", "clarity"]
SHORT = {"correctness": "correct", "robustness": "robust", "output_quality": "output", "clarity": "clarity"}

# The "desire": what a good solution looks like. Shared by the refiner and judge.
RUBRIC = f"""\
Goal: a single-file, standard-library-only Python 3 program that performs an
HTTP GET to {HTTP_URL} and prints exactly ONE compact JSON line with keys
"status" (int HTTP status), "elapsed_ms" (number), and "body" (the parsed JSON
response, otherwise the raw text). On any failure it must print a compact JSON
object with an "error" key and exit with a non-zero status.

Score each candidate from 0 to 10 on:
- correctness: it actually ran (exit 0) and produced the required JSON shape.
- robustness: sane request timeout; handles HTTP and network errors and non-JSON
  bodies; ideally tolerates transient failures (e.g. a short retry/backoff)
  without crashing.
- output_quality: exact schema compliance, compact single-line JSON, accurate
  status and timing.
- clarity: readable, idiomatic, no dead code or needless complexity.
"""

# Text-only generation: pin the model, expose no tools, deny any tool request.
# With no tools available the agent simply answers and ends the turn, which is
# what makes the output pure text (the generated code).
#
# NOTE: do NOT add max_turns=1 here. The runtime counts the single response as a
# turn and then raises "Reached maximum number of turns (1)" instead of
# returning the text. allowed_tools=[] is the real lever for text-only output.
TEXT_ONLY = dict(
    model=MODEL,
    allowed_tools=[],
    permission_mode="dontAsk",
)

FENCE_INSTRUCTIONS = """\

Output the program as a SINGLE fenced code block and NOTHING else:
```python
<your code here>
```
No preamble, no explanation, no text outside the fence.
"""


@dataclass
class RunResult:
    returncode: int | None
    stdout: str
    stderr: str
    elapsed_ms: float
    timed_out: bool


@dataclass
class Candidate:
    round: int
    code: str
    run: RunResult
    overall: float
    scores: dict = field(default_factory=dict)
    critique: str = ""


# --- Agent SDK plumbing ------------------------------------------------------
async def _collect_text(prompt: str) -> str:
    """Run one text-only query() and return the concatenated assistant text."""
    options = ClaudeAgentOptions(
        system_prompt="You are a precise assistant. Follow the output format exactly.",
        **TEXT_ONLY,
    )
    chunks: list[str] = []
    async for msg in query(prompt=prompt, options=options):
        if isinstance(msg, AssistantMessage):
            for block in msg.content:
                if isinstance(block, TextBlock):
                    chunks.append(block.text)
        elif isinstance(msg, ResultMessage):
            cost = getattr(msg, "total_cost_usd", None)
            if cost is not None:
                console.print(f"   [dim](query cost: ${cost:.4f})[/]")
    return "".join(chunks).strip()


def _extract_code(text: str) -> str:
    """Pull runnable Python out of a model response.

    Prefers the contents of a fenced ```code``` block; otherwise slices from the
    first plausible code anchor so a prose preamble (e.g. "Here's the program:")
    glued onto line 1 can't break compilation.
    """
    blocks = re.findall(r"```[a-zA-Z0-9_]*\s*\n(.*?)```", text, re.DOTALL)
    if blocks:
        return max(blocks, key=len).strip()
    for pat in (r"#!/usr/bin/env", r"(?m)^\s*import\s", r"(?m)^\s*from\s"):
        anchor = re.search(pat, text)
        if anchor:
            return text[anchor.start():].strip()
    return text.strip()


def _syntax_error(code: str) -> str | None:
    """Return a one-line description if the code won't compile, else None."""
    try:
        compile(code, "<solution>", "exec")
        return None
    except SyntaxError as exc:
        return f"{type(exc).__name__}: {exc}"


async def _generate_program(task: str) -> str:
    """Generate code for `task`, with a compile-check-and-repair loop."""
    base = task + FENCE_INSTRUCTIONS
    prompt = base
    code = ""
    for attempt in range(1, MAX_GEN_ATTEMPTS + 1):
        code = _extract_code(await _collect_text(prompt))
        err = _syntax_error(code)
        if err is None:
            return code
        console.print(f"   [yellow]attempt {attempt}: syntax error, repairing...[/]")
        prompt = (
            base
            + f"\n\nYour previous attempt did NOT compile. Python reported:\n{err}\n"
            "Return a corrected program in a single fenced code block."
        )
    return code  # still broken; caller handles it


# --- 1. GENERATE / REFINE ----------------------------------------------------
async def generate_initial() -> str:
    task = f"""\
Write a Python 3 program that satisfies this rubric:

{RUBRIC}
Use ONLY the Python standard library (urllib.request) — no third-party packages."""
    return await _generate_program(task)


async def refine(best: Candidate) -> str:
    task = f"""\
You are improving a Python program through iterative refinement.

RUBRIC (the goal and how it is scored):
{RUBRIC}

CURRENT BEST PROGRAM (round {best.round}, overall score {best.overall:.1f}/10):
```python
{best.code}
```

ITS EXECUTION RESULT:
exit_code: {best.run.returncode}
timed_out: {best.run.timed_out}
wall_time_ms: {best.run.elapsed_ms:.1f}
stdout: {best.run.stdout[:1500] or '(empty)'}
stderr: {best.run.stderr[:800] or '(empty)'}

REVIEWER'S CRITIQUE:
{best.critique or '(none)'}

Produce an IMPROVED variation that scores higher on the rubric. Keep it a single
self-contained, standard-library-only Python 3 program. Make a real improvement,
not a cosmetic one."""
    return await _generate_program(task)


# --- 2. RUN ------------------------------------------------------------------
def run_candidate(code: str, round_no: int) -> RunResult:
    OUT_DIR.mkdir(exist_ok=True)
    path = OUT_DIR / f"round_{round_no}.py"
    path.write_text(code + "\n")
    start = time.monotonic()
    try:
        proc = subprocess.run(
            [sys.executable, str(path)],
            capture_output=True,
            text=True,
            timeout=RUN_TIMEOUT_S,
        )
        return RunResult(
            proc.returncode, proc.stdout.strip(), proc.stderr.strip(),
            (time.monotonic() - start) * 1000, False,
        )
    except subprocess.TimeoutExpired as e:
        return RunResult(
            None, (e.stdout or "").strip(), ((e.stderr or "") + "\n[timed out]").strip(),
            (time.monotonic() - start) * 1000, True,
        )


# --- 3. JUDGE ----------------------------------------------------------------
async def judge(code: str, run: RunResult) -> tuple[dict, float, str]:
    prompt = f"""\
Score one candidate program against the rubric below. Ground "correctness" in the
ACTUAL execution result, not just the code.

RUBRIC:
{RUBRIC}

CANDIDATE CODE:
```python
{code}
```

EXECUTION RESULT:
exit_code: {run.returncode}
timed_out: {run.timed_out}
wall_time_ms: {run.elapsed_ms:.1f}
stdout: {run.stdout[:1500] or '(empty)'}
stderr: {run.stderr[:800] or '(empty)'}

Respond with ONLY a JSON object, no other text:
{{"scores": {{"correctness": <0-10>, "robustness": <0-10>, "output_quality": <0-10>, "clarity": <0-10>}}, "overall": <0-10 number>, "critique": "<one or two sentences on the single most valuable improvement to make next>"}}
"""
    return _parse_score(await _collect_text(prompt))


def _parse_score(raw: str) -> tuple[dict, float, str]:
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if match:
        try:
            v = json.loads(match.group(0))
            raw_scores = v.get("scores", {})
            scores = {k: int(raw_scores[k]) for k in CRITERIA if k in raw_scores}
            overall = float(v.get("overall"))
            critique = str(v.get("critique", "")).strip()
            return scores, overall, critique
        except (ValueError, TypeError, KeyError):
            pass
    return {}, 0.0, f"(judge output unparseable) {raw[:160]!r}"


# --- Display helpers ---------------------------------------------------------
def _run_style(run: RunResult) -> tuple[str, str]:
    if run.timed_out:
        return "TIMEOUT", "bold red"
    if run.returncode == 0:
        return "exit 0", "bold green"
    return f"exit {run.returncode}", "bold yellow"


def _preview(run: RunResult) -> str:
    text = run.stdout or run.stderr
    return text.splitlines()[0][:90] if text else ""


def _show_candidate(c: Candidate) -> None:
    console.print(
        Syntax(c.code, "python", theme="ansi_dark", line_numbers=True, word_wrap=True)
    )
    status, style = _run_style(c.run)
    console.print(f"   run    [{style}]{status}[/]  [dim]{c.run.elapsed_ms:.0f} ms[/]  {_preview(c.run)}")
    crit = "  ".join(f"{SHORT[k]} {c.scores.get(k, '?')}" for k in CRITERIA)
    console.print(f"   score  [bold]{c.overall:.1f}/10[/]   [dim]{crit}[/]")
    console.print(f"   note   [dim]{c.critique}[/]\n")


def _trajectory_table(candidates: list[Candidate], winner: Candidate) -> Table:
    t = Table(title="Trajectory", title_style="bold", expand=False)
    t.add_column("round", justify="right")
    t.add_column("overall", justify="right")
    for k in CRITERIA:
        t.add_column(SHORT[k], justify="right")
    t.add_column("run")
    t.add_column("ms", justify="right")
    for c in candidates:
        status, style = _run_style(c.run)
        marker = " [green]← best[/]" if c is winner else ""
        t.add_row(
            f"{c.round}{marker}",
            f"[bold]{c.overall:.1f}[/]",
            *[str(c.scores.get(k, "-")) for k in CRITERIA],
            f"[{style}]{status}[/]",
            f"{c.run.elapsed_ms:.0f}",
        )
    return t


# --- Orchestration -----------------------------------------------------------
async def evaluate(code: str, round_no: int) -> Candidate:
    """Run a candidate and judge it (or short-circuit if it won't compile)."""
    err = _syntax_error(code)
    if err is not None:
        run = RunResult(None, "", err, 0.0, False)
        return Candidate(round_no, code, run, 0.0, {}, f"Code did not compile: {err}")
    run = run_candidate(code, round_no)
    with console.status(f"[cyan]Judging round {round_no} against the rubric..."):
        scores, overall, critique = await judge(code, run)
    return Candidate(round_no, code, run, overall, scores, critique)


async def main() -> None:
    console.print(Rule("[bold]Claude Agent SDK · Bedrock autoresearch[/]"))
    console.print(f"[bold]Model[/]   {MODEL}")
    console.print(f"[bold]Region[/]  {os.environ['AWS_REGION']}   "
                  f"[bold]Profile[/] {os.environ.get('AWS_PROFILE', '(default chain)')}")
    console.print(f"[bold]Target[/]  {HTTP_URL}   [bold]Rounds[/] {N_ROUNDS}\n")

    candidates: list[Candidate] = []
    for round_no in range(1, N_ROUNDS + 1):
        console.rule(f"[bold cyan]Round {round_no}[/]"
                     f"{'  (initial)' if round_no == 1 else '  (refine best so far)'}")
        if round_no == 1:
            with console.status("[cyan]Generating initial candidate..."):
                code = await generate_initial()
        else:
            best = max(candidates, key=lambda c: (c.overall, -c.run.elapsed_ms))
            with console.status(f"[cyan]Refining the best candidate (round {best.round})..."):
                code = await refine(best)

        candidate = await evaluate(code, round_no)
        candidates.append(candidate)
        _show_candidate(candidate)

    winner = max(candidates, key=lambda c: (c.overall, -c.run.elapsed_ms))

    console.rule("[bold]Result[/]")
    console.print(_trajectory_table(candidates, winner))
    console.print(Panel(
        f"[bold green]Round {winner.round}[/]  —  overall [bold]{winner.overall:.1f}/10[/]\n"
        f"saved to {OUT_DIR / f'round_{winner.round}.py'}",
        title="[bold]Best candidate[/]", border_style="green", expand=False,
    ))
    console.print("[bold]Best candidate output:[/]")
    try:
        console.print_json(winner.run.stdout)
    except (ValueError, TypeError):
        console.print(winner.run.stdout or "[dim](empty)[/]")


if __name__ == "__main__":
    asyncio.run(main())
