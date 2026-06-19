# Context: Claude Agent SDK Bedrock Autoresearch Sample

A sample application demonstrating the Claude Agent SDK against AWS Bedrock, with a
Karpathy-style **iterative refinement** loop: generate → run → improve → judge,
converging on the best program.

## Glossary

### Claude Agent SDK
The `claude-agent-sdk` Python package (the Claude Code runtime exposed as a library),
**not** the Anthropic Messages SDK (`anthropic` / `AnthropicBedrock`). Routed through
AWS Bedrock. This is the surface this sample is built on.

### Candidate
One version of the Python program produced in a round. It is generated/refined as
**text** by the Agent SDK (code generation, not a tool) and performs an HTTP request.
Each round produces a new candidate; candidates differ from round to round.

### Round
One iteration of the loop. Round 1 generates the initial candidate. Each later round
**refines the best candidate so far** into a new candidate, using that candidate's run
result and the judge's critique.

### Run
One execution of a candidate by the harness (subprocess, with a timeout). Produces
stdout / stderr / exit code / latency. The judge uses the run to ground "correctness".

### Rubric
The fixed description of the goal and the scoring criteria (correctness, robustness,
output quality, clarity). Both the refiner (to know what "better" means) and the judge
(to score) work from the same rubric.

### Judge
A separate Agent SDK call that scores a candidate 0–10 per rubric criterion, gives an
overall score, and writes a critique naming the single most valuable next improvement.
The critique feeds the next round's refinement.

### Autoresearch loop
The overall pattern: generate an initial candidate, then repeatedly run → judge →
refine for N rounds, and finally select the highest-scoring candidate. N is 3 for this
sample. The point is to *discover* the best program, not to pick the best of identical
runs.
