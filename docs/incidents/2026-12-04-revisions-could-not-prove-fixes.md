# 2026-12-04: revisions could not prove a fix, and some edits wrote marker lines into code

**Impact:** 3 of 5 agent runs on prior-auth-service between 15:17 and 16:05 UTC ended in `needs_human` instead of
a pull request or a revision. No bad code was merged: every failure was caught by the repository's checks or by
fail-to-pass, before anything was pushed. Detected by reviewing run summaries during the daily backlog pass.
Severity: degraded (work delayed, nothing wrong shipped).

## Timeline (UTC)

| Time | Event |
|---|---|
| 15:17 | `/agent revise` on PR #12 (move a test into the existing file, delete the one the PR added). The run's first edit was correct and passed all checks, then fail-to-pass reported `not-reproduced`; two repairs later it handed back (15:21). |
| 15:22 | Cause found from the run's step table: on a revision, the "original code" was the PR branch, which already contains the fix. |
| 15:29 | Fix deployed (`1de11a0`): revisions compare against the PR's merge base, and may delete test files the PR itself added. Revise re-run: done, 0 repairs (15:32). |
| 15:46 | Issue #5 run hands back: `SyntaxError` at a line `=======` in `api.py`. Cause: the model ended a block with a second `=======` before `>>>>>>> REPLACE`, and the parser kept it as replacement text. |
| 15:53 | Fix deployed (`41d1be9`). Re-run hands back (15:57): repair attempts return "no edit blocks", because the fallback model drops the file path in repairs. |
| 16:03 | Fix deployed (`9546786`). Re-run: PR #13 with 1 repair (16:05). Every later run that day ended in a PR or a revision. |

## Root causes

1. **Wrong baseline for revisions.** Fail-to-pass restored the source files from `HEAD`. For a new change that is
   the code before the fix; for a revision it is the PR branch, so the new test passed "before" and the agent
   concluded it did not reproduce the bug. Every bug-fix revision would have failed this way. The unit tests only
   covered new changes.
2. **No way to delete a file.** The edit format could create and modify files but not remove one, and the policy
   blocked deleting any test file, including one the same PR had added.
3. **The parser trusted the block structure.** A marker line repeated at the edge of a section was treated as code.
4. **Path-less blocks were dropped silently.** Correct by design (never guess a file), but the common case, one file
   in play, could be resolved safely by finding the one shown file that contains the SEARCH text.

## What went well

- The guardrails held: every broken attempt was stopped by checks or fail-to-pass, and nothing incorrect was pushed.
- The run summary's step table (added the same morning, with the final diff) made each cause visible in minutes.
- The deploy pipeline shipped three fixes in an hour, each behind CI, a smoke test and automatic rollback.

## Actions

| Action | Status |
|---|---|
| Revisions use the PR's merge base for fail-to-pass; whole-PR files count as the change | done, test `test_revision_moves_the_test_and_still_proves_the_fix` |
| `DELETE path` edits; a revision may delete test files the PR added, never pre-existing ones | done, tests in `test_units.py` |
| Marker lines trimmed from section edges; any left inside a replacement rejected with a message to the model | done |
| Path-less blocks go to the one shown file containing their SEARCH text | done |
| The run log records the start of a reply that had no usable blocks | done |
| Re-run the benchmark on the fixed version | done: 16/18 on `9b5a05718054` (F04 now passes; B02 missed, see the README) |
