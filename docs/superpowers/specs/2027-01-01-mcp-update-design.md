# Phase B, step 8: MCP Protocol Update

**Status:** built in 0.17.0.

## Goal

Alfred connects to MCP servers that speak only the new protocol, and keeps working with every server he works with today.

## Is it urgent?

No. Alfred uses the first version of the protocol, from 2024-11-05. On 2027-01-01, servers built with ten releases of the official Python and JavaScript packages, old and new, all still accepted it. This step prepares for servers that drop it, and fixes a fault found along the way.

## What changed in the protocol

[Version 2026-07-28](https://modelcontextprotocol.io/specification/2026-07-28/changelog) is the current one. For a client that only uses tools:

- **No opening handshake.** Each request states its version and what the client supports. `server/discover` asks a server what it speaks.
- **A server can't send the client requests.** If it needs more information, it returns an "input required" result, and the client sends the request again with the answer.
- Results say whether they are complete.

## How to tell old servers from new

The specification suggests asking every server the new question first, then falling back to the old handshake. Tested with real servers:

| Built with | Answer to the new question | Old handshake afterwards |
|---|---|---|
| Python 2.0, 2.4 and JavaScript 2.6 | Understood | Not needed |
| Python 1.9, 1.30 and JavaScript 1.0, 1.12, 1.32 | An error, at once | Works |
| **Python 1.2, 1.6** | **None after 20 seconds** | **Fails: the server has stopped working** |

So the suggested order would break some older servers, or need a long wait and a restart for each.

**Use the old handshake first instead.** All ten accept it straight away.

1. Send the old handshake, asking for its last version, 2025-11-25. Servers reply with the version they will use. Alfred doesn't reject an unexpected one, because it works today.
2. If the server answers with an error, send `server/discover`. If it speaks 2026-07-28, use the new protocol.
3. If the server stops instead of answering, start it once more and go straight to `server/discover`.
4. If that fails too, show the first error, as now.

The specification recommends the other order but doesn't require it. The cost is that servers speaking both are used the old way. Alfred loses nothing by that today, since he only lists and calls tools.

## Using the new protocol

- Every request carries the version, Alfred's name and version, and an empty list of extra abilities.
- **"Input required" results** become a clear message: the server needs something Alfred can't provide yet. The call is not repeated.
- A tool call is still **never sent twice**, including when the connection is lost.

## Fault to fix

**Alfred can lose a tool's result.** An old-style server may send Alfred a request of its own, such as a check that he is still there. If its number matches the one Alfred is waiting for, he takes it for the answer. In a test, a tool that had worked came back as `{"value": null}`, so Alfred could wrongly report a failure and try again.

Alfred will tell requests from answers, reply to "are you there?" checks, and politely refuse anything else. Today he ignores these, and a server may give up waiting.

## Safety

Nothing about approvals changes. Tool descriptions and hints from servers stay untrusted, and results are still marked as private or outside content.

## Not included

- **Servers reached over the web.** Alfred only runs servers on this Mac. The new protocol makes web servers simpler to support, so that could be a later step, with sign-in as the main work.
- Answering a server's questions, or letting it use the model
- Long-running tasks, prompts and resources

## Tests

Small stand-in servers, run as real processes, for each behaviour in the table, plus: new protocol only, no answer, stops at the handshake, asks for input, and sends requests with a matching number.

Before release, connect to the servers Alfred is set up with on this Mac, listing their tools without calling any.

## Done when

- Servers that speak only the old or only the new protocol both connect, and a tool works on each.
- An old server takes no longer to connect than it does now.
- The servers already in use still connect, with the same tools.
