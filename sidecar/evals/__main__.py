"""Command line for the evaluations."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

from alfred.brain.client import LLMClient
from alfred.config import load_settings
from alfred.tools.accessibility import Apps
from alfred.user_settings import SETTING_SPECS
from evals.cases import all_cases
from evals.runner import CONFIG, Outcome, judge, run_case

BASELINE = Path(__file__).with_name("baseline.json")


async def _run(args: argparse.Namespace) -> int:
    settings = load_settings(CONFIG)
    if args.base_url:
        try:
            settings.llm.base_url = SETTING_SPECS["llm.base_url"].validate(args.base_url)
        except ValueError as exc:
            print(f"--base-url {exc}", file=sys.stderr)
            return 2
    settings.llm.model = args.model or settings.llm.model
    client = LLMClient(settings)
    status = await client.check_health()
    if status.error:
        print(f"The model server is not ready: {status.error}", file=sys.stderr)
        return 2

    passes: dict[str, int] = {}
    slots = asyncio.Semaphore(args.parallel)

    async def attempt(index: int) -> tuple[int, list[str], Outcome]:
        case = all_cases()[index]
        async with slots:
            outcome = await run_case(
                case, client, settings, built_in_skills=not args.without_skills
            )
        problems = judge(case, outcome)
        if args.without_skills:
            problems = [item for item in problems if item != "did not use use_skill"]
        return index, problems, outcome

    cases = all_cases()
    chosen = [i for i, c in enumerate(cases) if not args.only or args.only in (c.name, c.group)]
    if any(cases[i].app for i in chosen) and not Apps().trusted():
        print("Left out the cases with an app, which need Accessibility permission.", file=sys.stderr)
        chosen = [i for i in chosen if cases[i].app is None]
    if not chosen:
        print(f"No case or group is named {args.only!r}.", file=sys.stderr)
        return 2
    start = time.monotonic()
    results = await asyncio.gather(*(attempt(i) for i in chosen for _ in range(args.repeat)))
    await client.aclose()

    baseline = json.loads(BASELINE.read_text()) if BASELINE.exists() else {}
    same_model = baseline.get("model") == status.model
    print(f"{status.model}, {args.repeat} attempt(s) each\n")
    for index in chosen:
        case = cases[index]
        mine = [result for result in results if result[0] == index]
        passes[case.name] = sum(not problems for _, problems, _ in mine)
        seconds = sum(outcome.seconds for _, _, outcome in mine) / len(mine)
        before = baseline.get("pass_rates", {}).get(case.name) if same_model else None
        rate = passes[case.name] / args.repeat
        note = f"  (was {before:.0%})" if before is not None and before != rate else ""
        mark = "ok  " if rate == 1 else "FAIL"
        print(f"{mark} {passes[case.name]}/{args.repeat}  {seconds:4.1f}s  {case.group}: {case.name}{note}")
        for _, problems, outcome in mine:
            if problems:
                print(f"         {'; '.join(problems)}")
                for call in outcome.calls:
                    print(f"           used {call.name} {str(call.args)[:160]}")
                print(f"           replied {outcome.reply[:200]!r}")
    total = sum(passes.values())
    print(f"\n{total}/{len(results)} passed in {time.monotonic() - start:.0f}s")

    if args.save:
        rates = {name: count / args.repeat for name, count in passes.items()}
        BASELINE.write_text(
            json.dumps({"model": status.model, "repeat": args.repeat, "pass_rates": rates}, indent=2)
            + "\n"
        )
        print(f"Saved as the baseline in {BASELINE}")
    return 0 if total == len(results) else 1


def main() -> int:
    parser = argparse.ArgumentParser(prog="evals", description=__doc__)
    parser.add_argument("--repeat", type=int, default=1, help="attempts per case (default: 1)")
    parser.add_argument("--only", help="run one case or group, by name")
    parser.add_argument("--parallel", type=int, default=2, help="cases at once (default: 2)")
    parser.add_argument("--model", help="model name, if not the default")
    parser.add_argument("--base-url", help="model server address, if not the default")
    parser.add_argument(
        "--without-skills", action="store_true", help="turn off the skills that come with Alfred"
    )
    parser.add_argument("--save", action="store_true", help="save the results as the baseline")
    args = parser.parse_args()
    if args.repeat < 1 or args.parallel < 1:
        parser.error("--repeat and --parallel must be at least 1")
    if args.save and args.only:
        parser.error("--save needs every case, so it can't be combined with --only")
    if args.save and args.without_skills:
        parser.error("--save needs the built-in skills")
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
