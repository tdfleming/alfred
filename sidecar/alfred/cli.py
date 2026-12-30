"""Standalone CLI runner for Alfred (Stage 1: Brain & Memory)."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from alfred.brain.agent import VALID_EFFORT_MODES, Agent
from alfred.brain.client import SplashClient
from alfred.brain.memory import MemoryStore
from alfred.config import load_settings


def _print_help() -> None:
    print("Commands:")
    print("  /effort [auto|low|high|xhigh]  Show or set reasoning effort")
    print("  /memories                      List persistent memories")
    print("  /remember <fact>               Save a persistent memory")
    print("  /forget <id>                   Delete a memory by ID")
    print("  /status                        Check Splash server health")
    print("  /quit                          Exit Alfred CLI")


def _handle_slash_command(line: str, agent: Agent, memory: MemoryStore) -> str | None:
    """Handle synchronous slash commands; return 'quit', 'status', or None."""
    parts = line.strip().split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in {"/quit", "/exit"}:
        return "quit"
    if cmd == "/help":
        _print_help()
        return None
    if cmd == "/status":
        return "status"
    if cmd == "/effort":
        if not arg:
            print(f"Current effort mode: {agent.effort_mode}")
            return None
        try:
            updated = agent.set_effort_mode(arg)
            print(f"Effort mode set to: {updated}")
        except ValueError:
            modes = ", ".join(sorted(VALID_EFFORT_MODES))
            print(f"Invalid effort mode '{arg}'. Choose from: {modes}")
        return None
    if cmd == "/memories":
        facts = memory.list_memories()
        if not facts:
            print("No memories stored yet.")
        else:
            for fact in facts:
                print(f"  [{fact.id}] {fact.content}")
        return None
    if cmd == "/remember":
        if not arg:
            print("Usage: /remember <fact>")
            return None
        fact = memory.add_memory(arg)
        print(f"Remembered [{fact.id}]: {fact.content}")
        return None
    if cmd == "/forget":
        if not arg.isdigit():
            print("Usage: /forget <id>")
            return None
        removed = memory.delete_memory(int(arg))
        print("Memory removed." if removed else f"No memory found with ID {arg}.")
        return None

    print(f"Unknown command: {cmd}. Type /help for available commands.")
    return None


async def _run_cli(args: argparse.Namespace) -> int:
    settings = load_settings(Path(args.config) if args.config else None)
    if args.effort:
        settings.effort_mode = args.effort

    memory = MemoryStore(settings.db_path)
    client = SplashClient(settings)
    agent = Agent(client=client, memory=memory, settings=settings, registry=None)

    try:
        if args.once:
            await agent.run_turn(
                args.once,
                input_source="text",
                on_delta=lambda d: print(d, end="", flush=True),
            )
            print()
            return 0

        status = await client.check_health()
        if status.online:
            vision_badge = "vision=yes" if status.vision else "vision=no"
            print(
                f"Alfred CLI ready | Splash: online ({status.model}, {vision_badge}) "
                f"| effort={agent.effort_mode}"
            )
        else:
            print(
                f"Alfred CLI ready | Splash: offline ({status.error or 'unreachable'}) "
                f"| effort={agent.effort_mode}"
            )
        print("Type a message or /help for commands.")

        while True:
            try:
                line = await asyncio.to_thread(input, "\nyou> ")
            except (EOFError, KeyboardInterrupt):
                print()
                break

            text = line.strip()
            if not text:
                continue

            if text.startswith("/"):
                action = _handle_slash_command(text, agent, memory)
                if action == "quit":
                    break
                if action == "status":
                    health = await client.check_health()
                    print(health.model_dump())
                continue

            print("alfred> ", end="", flush=True)
            await agent.run_turn(
                text,
                input_source="text",
                on_delta=lambda d: print(d, end="", flush=True),
            )
            print()
    finally:
        await client.aclose()

    return 0


def main(argv: list[str] | None = None) -> int:
    """Entrypoint for the standalone alfred-cli command."""
    parser = argparse.ArgumentParser(description="Alfred standalone CLI")
    parser.add_argument("--config", type=str, default=None, help="Path to settings.yaml")
    parser.add_argument(
        "--effort",
        choices=sorted(VALID_EFFORT_MODES),
        default=None,
        help="Override reasoning effort mode",
    )
    parser.add_argument("--once", type=str, default=None, help="Run a single turn and exit")
    parsed = parser.parse_args(argv)
    return asyncio.run(_run_cli(parsed))


if __name__ == "__main__":
    sys.exit(main())
