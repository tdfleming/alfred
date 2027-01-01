---
name: review-coding-job
description: Review what a coding agent did in a finished coding job. Use when asked to review, check or sum up a job by agy or claude.
---

1. Find the job. Without a name or ID, take the most recent finished one. If it is still running, say so and stop.
2. Read its output: what was asked, what the agent says it did, and any errors.
3. Check what really changed, using the job's project folder and read-only commands: `git status`, `git diff --stat`, then `git diff` for the files that matter. What the agent says is a claim, not proof.
4. Compare the two. Look for changes nobody asked for, missing parts, removed or weakened tests, secrets, and leftover debugging.
5. See whether tests were run and passed. Say "not run" if there is no sign of it.

Then report:

- One sentence: is it ready, nearly ready, or not?
- What changed, in plain words, with file names.
- Problems, the most serious first, with the file and line.
- What was tested, and what was not.

Don't change, commit or undo anything. Offer to send the agent back with the problems.
