# Claude Agent SDK + Bedrock — Autoresearch Loop

A small, self-contained sample that runs the **[Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview)**
(`claude-agent-sdk`) against **AWS Bedrock** inside a Karpathy-style **autoresearch
loop**: the agent writes a program, the harness runs it, an LLM judge scores it against a
rubric, and the next round *refines the best candidate so far*. After N rounds the
highest-scoring program wins.

It's a worked example of three ideas at once:

- driving the Claude Agent SDK through **Bedrock** (profile + region + inference-profile model id),
- using the SDK purely as a **code generator** (text out, no tool execution), and
- wrapping it in a **generate → run → judge → refine** loop you control.

## How it works

Each round:

1. **Generate / refine** — the Agent SDK emits a Python program (code as *text*, not via a
   tool) that does an HTTP `GET https://httpbin.org/get` using only the standard library.
   Round 1 generates from scratch; later rounds improve the best candidate so far, fed its
   own run output and the judge's critique.
2. **Run** — the harness executes the candidate once via `subprocess` (captures stdout,
   stderr, exit code, latency). The code is compile-checked first, with a repair loop.
3. **Judge** — a second Agent SDK call scores the candidate 0–10 against a fixed
   **rubric** (correctness, robustness, output quality, clarity) and writes a one-line
   critique naming the most valuable next improvement.

```mermaid
flowchart LR
    G[Round 1<br/>generate candidate] --> R1[run] --> J1[judge vs rubric]
    J1 -->|critique| F2[Round 2<br/>refine best] --> R2[run] --> J2[judge]
    J2 -->|critique| F3[Round 3<br/>refine best] --> R3[run] --> J3[judge]
    J3 --> B[pick highest-scoring candidate]
```

Glossary: [`CONTEXT.md`](./CONTEXT.md). Design decisions: [`docs/adr/`](./docs/adr/) —
notably [ADR&nbsp;0001](./docs/adr/0001-claude-agent-sdk-surface.md) (why the Agent SDK,
run text-only) and [ADR&nbsp;0002](./docs/adr/0002-iterative-refine-loop.md) (why iterative
refinement instead of best-of-identical-runs).

## Results we found

A representative 3-round run on `https://httpbin.org/get` with `claude-opus-4-8`:

| round | overall | correct | robust | output | clarity | run | ms |
|------:|--------:|--------:|-------:|-------:|--------:|-----|---:|
| 1 | 9.4 | 10 | 9 | 10 | 9 | exit 0 | 509 |
| **2 ← best** | **9.5** | 10 | 9 | 10 | 9 | exit 0 | 466 |
| 3 | 9.5 | 10 | 9 | 10 | 9 | exit 0 | 632 |

**What changed between iterations** — the loop made one real improvement, then polished:

- **Round 1 → 2 (substantive).** Round 1 already retried *network* errors but returned
  immediately on an `HTTPError`. The judge flagged that, and round 2 added
  `RETRYABLE_STATUS = {429, 500, 502, 503, 504}` and now retries transient server errors
  with backoff. Genuine robustness fix, driven directly by the critique.
- **Round 2 → 3 (cosmetic / documentation).** The judge asked it to *decide and document*
  whether 4xx/5xx counts as a result or an error. Round 3 added a docstring stating that
  decision, unified the `elapsed_ms` calculation, added a `User-Agent`, and centralized
  output via a helper. Behaviour unchanged.

**The honest takeaways:**

1. **The loop works** — critique → targeted refinement is visible in the round 1 → 2 step.
2. **Scores saturated immediately.** Every sub-score was identical across all three rounds
   (`10/9/10/9`); `httpbin.org/get` is easy enough that round 1 nearly maxes the rubric,
   leaving little to climb. The "winner" was decided by the **latency tie-break**, not by a
   higher score.
3. **To see a real climb,** give the loop room to fail: harden the `RUBRIC` (e.g. require
   honoring `Retry-After`, a total wall-clock cap, and emitting `error` for non-2xx), or
   point `HTTP_URL` at something that exercises robustness (e.g.
   `https://httpbin.org/status/503` or `https://httpbin.org/delay/2`).

Each round's program is saved to `generated/round_N.py` so you can diff them yourself.

## Prerequisites

- **Python 3.10+** and [`uv`](https://docs.astral.sh/uv/).
- **Node.js + the Claude Code CLI** — the Agent SDK drives the Claude Code runtime:
  `npm install -g @anthropic-ai/claude-code`.
- An **AWS profile** with **Bedrock model access** for Claude Opus 4.8 (default region
  `us-east-1`).

Verify Bedrock access:

```bash
AWS_PROFILE=<your-profile> aws bedrock list-inference-profiles --region us-east-1 \
  | grep -i claude-opus-4-8
```

## Setup

```bash
uv sync
cp .env.example .env     # then edit AWS_PROFILE / AWS_REGION
```

`.env` is gitignored. It holds only your AWS **profile name** and region — real
credentials stay in `~/.aws/`.

## Run

```bash
uv run autoresearch.py
```

Output is rendered with [`rich`](https://github.com/Textualize/rich): each round's
candidate is shown with syntax highlighting, its run is color-coded (green `exit 0`,
yellow non-zero, red `TIMEOUT`), and the end shows a trajectory table plus the winning
candidate's pretty-printed JSON.

## Configuration

| Setting | Default | Where |
|---|---|---|
| AWS profile | (from `.env`) | `AWS_PROFILE` in `.env` |
| AWS region | `us-east-1` | `AWS_REGION` in `.env` |
| Model | `us.anthropic.claude-opus-4-8` | `BEDROCK_MODEL` in `.env`, else `MODEL` constant |
| Bedrock routing | `CLAUDE_CODE_USE_BEDROCK=1` | set in `autoresearch.py` |
| Target URL | `https://httpbin.org/get` | `HTTP_URL` constant |
| Rounds | `3` | `N_ROUNDS` constant |
| Rubric | correctness / robustness / output_quality / clarity | `RUBRIC` constant |

## Gotchas

- **Inference-profile id, not bare model id.** Bedrock needs the cross-region form
  `us.anthropic.claude-opus-4-8` (note the `us.` prefix), not `claude-opus-4-8`.
- **Pin a recent SDK.** Older `claude-agent-sdk` releases can hang right after init on
  Bedrock. If `uv run` stalls after the first message:
  `uv lock --upgrade-package claude-agent-sdk`.
- **Don't set `max_turns=1`.** The runtime counts the single response as a turn and raises
  "Reached maximum number of turns (1)". `allowed_tools=[]` is what makes generation
  text-only.
- **Model must be enabled.** `ResourceNotFoundException` / 403 usually means the model
  isn't enabled in that account/region — enable it in the Bedrock console.
- **Cost.** Each round makes a generate/refine call *and* a judge call, so a 3-round run is
  ~6 model calls. Lower `N_ROUNDS` or switch `MODEL` to Sonnet/Haiku for a cheaper demo.
- **Security.** This executes model-generated Python on your machine. The prompts constrain
  it to a stdlib HTTP GET, but inspect `generated/round_*.py` (or sandbox it) before
  trusting it.

## License

MIT — see [`LICENSE`](./LICENSE).
