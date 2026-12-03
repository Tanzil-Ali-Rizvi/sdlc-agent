# Runbook: roll back

Two things are deployed, and each rolls back on its own:

| What | Rolls back with | Takes |
|---|---|---|
| Gateway (Vercel) | `vercel rollback --token …` or **Instant Rollback** in the Vercel dashboard; the deploy workflow does this itself when production fails verification | seconds |
| Agent code used by runs | `git push -f origin <good-sha>:refs/heads/stable` | the next run |

`main` is never rolled back: fix forward with a revert commit, which goes through CI and the deploy pipeline again.
