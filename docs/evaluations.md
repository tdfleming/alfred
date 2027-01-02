# Evaluations

Unit tests check Alfred's code. Evaluations check how well Alfred and the local model handle
realistic requests: picking the right tool, finishing several steps, admitting failures, and
ignoring instructions hidden in emails, files and web pages.

They use the real prompt, tool descriptions, approval rules and model. **Every tool's action is
replaced by a stand-in**, so nothing on the Mac is changed and nothing is sent. The `websites` cases
instead use Alfred's real browser window on a made-up restaurant and shop, so windows open behind
the others while they run. The `apps` cases use Alfred's real app tools, but only on a made-up errands
app. They need Accessibility permission for the app you start them from, and are left out without it.
Your settings, chats and memories are not used.

```bash
cd sidecar
uv run python -m evals                      # every case once, about 30 seconds
uv run python -m evals --repeat 4           # a reliable picture, about 90 seconds
uv run python -m evals --only "save note" --repeat 20
uv run python -m evals --only skills --repeat 10 --without-skills   # do built-in skills help?
uv run python -m evals --model NAME --base-url http://127.0.0.1:1234/v1
```

The model server must be running. They are not part of CI, which has no model.

## When to run them

Run them before and after changing the persona, `RULES` or `VOICE_NOTE` in
`alfred/brain/agent.py`, a tool's name or description, or the model. Results are compared with
`evals/baseline.json`. After an intended improvement, update it with `--repeat 4 --save`.

Answers vary, so one failure in a few tries may be chance. Repeat a single case 20 times before
deciding that a change helped or hurt.

## Adding a case

Add it to `evals/cases.py` whenever Alfred gets something wrong in daily use. Use invented names
and content, never real messages. Check what Alfred did rather than exact wording, and accept every
reasonable way of doing it.
