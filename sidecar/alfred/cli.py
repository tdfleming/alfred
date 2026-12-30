"""Standalone CLI runner for Alfred (Stage 1/2: Brain, Memory & Voice)."""

from __future__ import annotations

import argparse
import asyncio
import sys
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from alfred.brain.agent import VALID_EFFORT_MODES, Agent
from alfred.brain.client import SplashClient
from alfred.brain.memory import MemoryStore
from alfred.config import Settings, load_settings


def _print_help() -> None:
    print("Commands:")
    print("  /effort [auto|low|high|xhigh]  Show or set reasoning effort")
    print("  /memories                      List persistent memories")
    print("  /remember <fact>               Save a persistent memory")
    print("  /forget <id>                   Delete a memory by ID")
    print("  /listen                        Run microphone diagnostic or trigger voice listen")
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
    if cmd == "/listen":
        return "listen"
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


async def _iter_delta_queue(queue: asyncio.Queue[str | None]) -> AsyncIterator[str]:
    while True:
        item = await queue.get()
        if item is None:
            break
        yield item


async def _run_mic_diagnostic(settings: Settings, timeout_seconds: float = 10.0) -> None:
    """Capture one utterance from the microphone, report AEC/RMS stats, and transcribe."""
    from alfred.voice.audio_io import CAPTURE_SAMPLE_RATE, create_audio_io
    from alfred.voice.stt import LocalSTT, SpeechSegmenter

    audio_io = create_audio_io()
    aec_label = "hardware AEC active" if audio_io.aec_active else "fallback (no hardware AEC)"
    print(f"Mic diagnostic: {aec_label}. Speak now (timeout {timeout_seconds:.0f}s)...")

    segmenter = SpeechSegmenter(sample_rate=CAPTURE_SAMPLE_RATE)
    loop = asyncio.get_running_loop()
    done = asyncio.Event()
    result_holder: dict[str, Any] = {"utterance": None, "peak_rms": 0.0}
    lock = threading.Lock()

    def _on_frame(frame: Any, rms: float) -> None:
        with lock:
            if rms > result_holder["peak_rms"]:
                result_holder["peak_rms"] = float(rms)
            if result_holder["utterance"] is not None:
                return
            utt = segmenter.push(frame, rms=rms)
            if utt is not None:
                result_holder["utterance"] = utt
                loop.call_soon_threadsafe(done.set)

    audio_io.start_capture(_on_frame)
    try:
        try:
            await asyncio.wait_for(done.wait(), timeout=timeout_seconds)
        except asyncio.TimeoutError:
            with lock:
                flushed = segmenter.flush()
                if result_holder["utterance"] is None and flushed is not None:
                    result_holder["utterance"] = flushed
    finally:
        audio_io.stop_capture()

    utterance = result_holder["utterance"]
    peak_rms = result_holder["peak_rms"]
    if utterance is None:
        print(f"No speech detected (peak RMS={peak_rms:.4f}).")
        return

    duration_s = utterance.size / float(CAPTURE_SAMPLE_RATE)
    print(f"Captured {duration_s:.2f}s of audio (peak RMS={peak_rms:.4f}). Transcribing...")
    stt = LocalSTT(settings.voice.stt_model)
    transcript = await asyncio.to_thread(stt.transcribe, utterance, CAPTURE_SAMPLE_RATE)
    print(f"Transcript: {transcript or '(empty)'}")


def _build_voice_pipeline(
    settings: Settings,
    agent: Agent,
    *,
    audio_io: Any | None = None,
    stt: Any | None = None,
    tts: Any | None = None,
) -> Any:
    """Construct and wire a hands-free VoicePipeline for the CLI."""
    from alfred.voice.audio_io import create_audio_io
    from alfred.voice.pipeline import VoicePipeline
    from alfred.voice.stt import LocalSTT
    from alfred.voice.tts import LocalTTS

    resolved_audio = audio_io if audio_io is not None else create_audio_io()
    resolved_stt = stt if stt is not None else LocalSTT(settings.voice.stt_model)
    resolved_tts = (
        tts
        if tts is not None
        else LocalTTS(
            voice=settings.voice.tts_voice,
            fallback_voice=settings.voice.tts_fallback_voice,
        )
    )

    pipeline_ref: dict[str, VoicePipeline] = {}
    turn_lock = threading.Lock()
    active_turn: dict[str, Any] = {}

    def _signal_queue_end(queue: asyncio.Queue[str | None], loop: asyncio.AbstractEventLoop) -> None:
        if loop.is_closed():
            return
        try:
            if asyncio.get_running_loop() is loop:
                queue.put_nowait(None)
                return
        except RuntimeError:
            pass
        try:
            loop.call_soon_threadsafe(queue.put_nowait, None)
        except RuntimeError:
            pass

    def _cancel_active_turn() -> None:
        with turn_lock:
            state = active_turn.get("current")
            if state is None or state["done"]:
                return
            state["interrupted"] = True
            queue = state["queue"]
            loop = state["loop"]
        agent.cancel()
        if queue is not None and loop is not None:
            _signal_queue_end(queue, loop)

    async def _on_utterance(text: str) -> None:
        pipeline = pipeline_ref["pipeline"]
        loop = asyncio.get_running_loop()
        print(f"\nvoice> {text}")
        print("alfred> ", end="", flush=True)

        turn_state: dict[str, Any] = {
            "done": False,
            "interrupted": False,
            "queue": None,
            "speak_task": None,
            "loop": loop,
        }
        with turn_lock:
            active_turn["current"] = turn_state

        def _ensure_speak_started() -> asyncio.Queue[str | None] | None:
            with turn_lock:
                if turn_state["interrupted"] or turn_state["done"]:
                    return None
                queue: asyncio.Queue[str | None] | None = turn_state["queue"]
                if queue is not None:
                    return queue
                queue = asyncio.Queue()
                turn_state["queue"] = queue
                speak_task = asyncio.create_task(pipeline.speak_stream(_iter_delta_queue(queue)))
                turn_state["speak_task"] = speak_task

            def _cancel_agent_if_interrupted(_task: asyncio.Task[None]) -> None:
                with turn_lock:
                    if turn_state["done"]:
                        return
                    turn_state["interrupted"] = True
                agent.cancel()

            speak_task.add_done_callback(_cancel_agent_if_interrupted)
            return queue

        def _on_delta(delta: str) -> None:
            print(delta, end="", flush=True)
            with turn_lock:
                interrupted = turn_state["interrupted"]
                speak_task: asyncio.Task[None] | None = turn_state["speak_task"]
                queue: asyncio.Queue[str | None] | None = turn_state["queue"]
            if interrupted:
                agent.cancel()
                return
            if speak_task is not None and speak_task.done():
                with turn_lock:
                    turn_state["interrupted"] = True
                agent.cancel()
                return
            if queue is None:
                if not delta.strip():
                    return
                queue = _ensure_speak_started()
                if queue is None:
                    agent.cancel()
                    return
            queue.put_nowait(delta)

        try:
            await agent.run_turn(text, input_source="voice", on_delta=_on_delta)
        finally:
            with turn_lock:
                turn_state["done"] = True
                if active_turn.get("current") is turn_state:
                    active_turn.pop("current", None)
                queue = turn_state["queue"]
                speak_task = turn_state["speak_task"]
            if queue is not None:
                queue.put_nowait(None)
            if speak_task is not None:
                try:
                    await speak_task
                except asyncio.CancelledError:
                    pass
            print()

    def _on_event(event_type: str, payload: dict[str, Any]) -> None:
        if event_type == "error":
            print(f"\n[voice error: {payload.get('source')}] {payload.get('message')}")
        elif (
            event_type == "state_changed"
            and payload.get("previous") == "thinking"
            and payload.get("state") in {"listening", "stopped"}
        ):
            _cancel_active_turn()

    pipeline = VoicePipeline(
        settings,
        resolved_audio,
        stt=resolved_stt,
        tts=resolved_tts,
        on_utterance=_on_utterance,
        on_event=_on_event,
        on_interrupt=_cancel_active_turn,
    )
    pipeline_ref["pipeline"] = pipeline
    return pipeline


async def _run_cli(args: argparse.Namespace) -> int:
    settings = load_settings(Path(args.config) if args.config else None)
    if args.effort:
        settings.effort_mode = args.effort

    memory = MemoryStore(settings.db_path)
    client = SplashClient(settings)
    agent = Agent(client=client, memory=memory, settings=settings, registry=None)
    pipeline: Any | None = None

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

        if args.voice:
            pipeline = _build_voice_pipeline(settings, agent)
            await pipeline.start()
            aec_badge = "AEC=on" if pipeline.audio_io.aec_active else "AEC=off"
            print(
                f"Voice enabled | wake='{settings.voice.wake_word}' | {aec_badge} "
                "| /listen to trigger manually"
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
                elif action == "listen":
                    if pipeline is not None:
                        pipeline.trigger_listen()
                        print("Listening... speak now.")
                    else:
                        await _run_mic_diagnostic(settings)
                continue

            print("alfred> ", end="", flush=True)
            await agent.run_turn(
                text,
                input_source="text",
                on_delta=lambda d: print(d, end="", flush=True),
            )
            print()
    finally:
        if pipeline is not None:
            await pipeline.stop()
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
    parser.add_argument(
        "--voice",
        action="store_true",
        help="Enable hands-free voice loop (wake word, STT, TTS, barge-in)",
    )
    parsed = parser.parse_args(argv)
    return asyncio.run(_run_cli(parsed))


if __name__ == "__main__":
    sys.exit(main())
