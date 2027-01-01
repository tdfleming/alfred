# Is Alfred Dependent on Splash?

**Date:** 2026-12-31

**Answer:** No. Alfred works with any OpenAI-compatible server that supports streaming
chat completions and tool calling. Splash with `Qwen4-35B-A3B` is only the default.

Alfred always used standard endpoints (`/v1/chat/completions` and `/v1/models`), but several
assumptions could break other servers. They were fixed in 0.9.0, and the Splash naming was removed
in 0.9.1.

## What was wrong, and what Alfred does now

| Before | Now |
|---|---|
| `reasoning_effort` was sent with every request, so a strict server could refuse every chat. | The nearest level the server lists is used. If it lists none, Alfred tries the setting, then does without if the server refuses it. |
| Any API error was reported as "verify Splash is running". | Refused requests, rejected keys, missing models and server faults are each explained. |
| The API key was fixed, and health checks sent none. | An optional key is used for every request and never returned by the settings API. |
| If the configured model was missing, the first listed model was shown as online. | The HUD says "Model not found". |
| A server that didn't mention vision was shown as text-only. | It is shown as unknown, and can be set in Settings. Images are refused only if the model is known not to read them. |
| Settings refused servers that weren't on this Mac, though the config file and environment allowed them. | Any address works everywhere (0.9.2). The saved API key is cleared when the server changes, and the Privacy screen says where chats go. |
| `splash.profiles` existed, but nothing could select a profile. | Removed. |

## Names

| Old | New |
|---|---|
| `splash:` in `settings.yaml`, `splash.*` in `settings.json` | `llm:`, `llm.*` |
| `ALFRED_SPLASH_URL` | `ALFRED_LLM_URL` |
| `splash` in `/api/status`, `splash_status` event | `llm`, `llm_status` |
| `SplashClient`, `SplashStatus` | `LLMClient`, `LLMStatus` |

The old configuration names still work. If both are present, the new one is used. `settings.json` is
rewritten with the new names the next time a setting is saved.

## Not yet tested

The automated tests use a small stand-in server that requires a key, refuses `reasoning_effort` and
reports nothing about its model. Alfred has not been tried with Ollama, LM Studio, llama.cpp, vLLM or
MLX themselves. That is part of Phase E in the [project plan](project-plan.md).
