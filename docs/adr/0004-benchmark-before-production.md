# ADR 4: changes to the agent are judged on a benchmark with hidden tests

**Context.** Prompt and pipeline changes that look like improvements on one example often make other cases worse,
and production pull requests are too few and too varied to tell.

**Decision.** `bench/tasks.yaml`: realistic issues on a pinned copy of the target service, scored by hidden tests the
agent never sees (bugs: planted with the visible test that would reveal them removed; features: a reference
implementation validates the hidden tests). Two tasks test that the right answer is to refuse. CI checks that every
task is valid; the nightly benchmark scores the current version of the agent, and a result is tied to a hash of the
agent's source, so a change invalidates old scores.

**Consequences.** Benchmark results are only as good as the tasks; 18 tasks on one small codebase say little about
large codebases, and the README says so.
