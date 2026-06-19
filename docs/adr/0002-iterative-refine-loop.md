# 2. Iterative refine-and-judge loop, not best-of-identical-runs

Date: 2026-06-19

## Status

Accepted (supersedes the loop shape implied during the initial grilling)

## Context

The loop was first scoped as "generate one program, run it N times, judge the best
**run**." That only produces signal when the program is non-deterministic (network
variance), and in practice the three runs were near-identical successes — the judge was
reduced to tie-breaking on latency. It did not match the intent: a Karpathy-style
autoresearch loop that *discovers a better program*.

## Decision

Make each round produce a **new, improved candidate program**:

- **Round 1** generates an initial candidate from the rubric.
- **Each later round** refines the best candidate so far, feeding the model that
  candidate's code, its execution result, and the judge's critique.
- Every candidate is **run once** and **judged 0–10 against a fixed rubric**
  (correctness, robustness, output quality, clarity) with a written critique.
- The winner is the **highest-scoring candidate**, tie-broken by latency.

The rubric is shared by the refiner and the judge so "make it better" and "is it
better?" use the same definition.

## Consequences

- **+** Matches the autoresearch intent: the loop demonstrably improves the program
  across rounds, and the trajectory table shows the score climbing.
- **+** The judge does real work (scoring + critique), and the critique is the feedback
  signal that drives the next refinement.
- **−** More model calls per run (generate + judge each round, plus refine), so higher
  cost/latency than the single-program approach.
- **−** Non-determinism moves into the *model* (each refine differs), so runs aren't
  reproducible round-to-round — expected for a research loop.

## Notes

The glossary in `CONTEXT.md` was updated accordingly: the unit is now a **candidate**
per **round**, judged against a **rubric**; "trial" (a repeated run of one fixed
program) is no longer the model.
