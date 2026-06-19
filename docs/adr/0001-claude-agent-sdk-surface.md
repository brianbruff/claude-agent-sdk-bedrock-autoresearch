# 1. Build on the Claude Agent SDK (text-only), not the Messages API

Date: 2026-06-19

## Status

Accepted

## Context

The sample needs to:

1. Have Claude **generate Python source as text** (code generation, *not* a tool call), and
2. Run a **deterministic, harness-owned loop**: execute the generated program N times,
   then have a judge pick the best run.

Both pull naturally toward the **Anthropic Messages API** (`AnthropicBedrock`), where the
caller owns the control flow and the model only returns text. The Claude **Agent SDK**
(`claude-agent-sdk`) is the opposite shape: an autonomous runtime whose defining feature is
letting the *model* drive with tools (Bash, Write, Edit) and choose its own trajectory.

The requester explicitly asked for the **Claude Agent SDK** by name.

## Decision

Build on `claude-agent-sdk`, routed through AWS Bedrock, but run every call **text-only**:

- `allowed_tools=[]`, `permission_mode="dontAsk"` — with no tools available the agent emits
  text and cannot execute anything. (We deliberately do *not* set `max_turns=1`: the runtime
  counts the single response as a turn and raises "Reached maximum number of turns" instead of
  returning the text — `allowed_tools=[]` is the actual text-only lever.)
- The SDK is used for two steps: **generating** the solution program and **judging** the trials.
- The **harness** (plain `subprocess`) owns trial execution and the loop; the Judge is a second
  text-only `query()` returning a structured `{winner, reason}`.

## Consequences

- **+** Stays on the requested SDK and demonstrates real Bedrock routing (`CLAUDE_CODE_USE_BEDROCK`,
  `AWS_PROFILE`, inference-profile model id).
- **+** Keeps "code generation, not a tool" literally true — the agent never runs the code.
- **−** We suppress the Agent SDK's defining capability (autonomous tool use), so here it acts as a
  constrained text generator. A reader expecting an agent that *does things* should know this is
  deliberate.
- **−** If the loop later needs tighter control (token usage, streaming, structured outputs), moving
  to `AnthropicBedrock` (Messages API) is a rewrite, not a tweak.

## Alternatives considered

- **Anthropic Messages API (`AnthropicBedrock`)** — a cleaner fit for the control flow, but not the
  surface that was requested. Reconsider if the autonomous-agent aspect is never needed.
