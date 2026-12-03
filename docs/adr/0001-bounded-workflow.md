# ADR 1: a bounded workflow, not an open-ended agent loop

**Context.** The common design for coding agents is a loop: the model picks a tool, sees the result, repeats until it
says it is done. The free-tier models this runs on allow about 8K tokens per request and per minute, and a long
conversation would hit both limits within a few turns. More importantly, an open loop has unbounded cost and time,
and its failure modes (wandering, repeating, editing unrelated files) are hard to put guardrails around.

**Decision.** A fixed sequence of steps, each asking the model for one thing in one format: plan (JSON), edit
(SEARCH/REPLACE blocks), review (JSON). Code does everything else: chooses what context to show, applies edits
exactly, runs checks, decides whether to repair, enforces policy. At most N repairs; a token budget per run.

**Consequences.** Predictable cost (a typical run is 4 to 6 model calls) and time. Every step is a span with a clear
outcome. The agent cannot explore the repository freely, so a change that needs files the plan did not name may fail;
the repair step adds the files it touched, and anything beyond that is handed back to a human.
