# Local Astro controller

The first controller is an Astro web app hosted by Vega-punk on numeric loopback.
Astro builds static HTML/CSS/TypeScript; Python serves those assets, JSON-RPC, and
SSE from the same origin. Node is required to build the web app, not to run the
built app. There is no TUI, React runtime, separate JavaScript server, or database.

## Run

Install the [workspace prerequisites](../../README.md#run-vega-punk) and `just`, then run from the repository root.

```sh
just setup
just web-setup
just web-build
just serve
```

Open the printed `http://127.0.0.1:7440` URL and paste the printed access token.
Choose **New session** if the workspace has none; connecting never creates one
automatically.
Tokens are generated per server process, required for all protocol endpoints,
and kept in browser sessionStorage for refresh within that tab. They are never
put in URLs. State is process-local by default. Opt in to [durable sessions](session-persistence.md)
with `--state-file /path/to/vega-punk-sessions.json`; after restart, enter the new token
to reattach to the saved session. No task is automatically resubmitted.

`just serve --root /path/to/workspace --port 7441` changes the configured
workspace/port. Workspaces come from the host, not browser-supplied directories.
`--web-dist /path/to/web/dist` overrides the built asset location. The Python
wheel does not bundle the web build; deployment must supply that directory.

Use --allow-edits to enable edit_file/create_file for the configured workspace.
The default is read-only. The app displays the backend-owned execution policy and
readable diff receipts; see [workspace edit semantics](workspace-edits.md).
Use --allow-commands separately for [host command execution](commands.md);
the UI then displays host command access. Commands can mutate files regardless
of dedicated edit-tool registration.

The UI accepts a prompt and optional instructions, shows messages and expandable
tool results, lists sessions, and cancels an active run. Refresh reattaches to an
authoritative snapshot and then observes updates. Disconnecting an observer does
not cancel the backend-owned run.

The selected session has a **Delete session** toolbar action when the backend
advertises deletion support. It stays disabled while running/cancelling. The
confirmation names the session and focuses **Keep session** first. Confirming
removes its conversation/history and run/tool records; workspace files stay unchanged.
The client pauses its observer, sends the captured instance/sequence, and refreshes
the session list after any outcome. It never retries deletion automatically. If
reconciliation fails, task input stays disabled until reconnect. Deleting the
last session clears the transcript; choose New session explicitly to continue.

The **scripted demo model is not an LLM**. It reads the file selected under
Task context (README.md by default) and returns its contents. It does not interpret
arbitrary tasks. This makes the controller and tool path reproducible without API
credentials. For live tasks, use `just serve --provider anthropic --model YOUR_MODEL_ID`
with `ANTHROPIC_API_KEY`, or `just serve --provider copilot --model YOUR_MODEL_ID`
with `COPILOT_GITHUB_TOKEN`. See [model setup](../README.md#models-and-tools).
Live tasks send prompts, history, and tool results to the selected provider.

## Protocol implementation

The adapter exposes these text-only protocol endpoints:

- POST `/v1/rpc`: initialize, session/create, session/list, session/attach,
  session/delete, subscription/close, run/start, and run/cancel.
- GET `/v1/subscriptions/{id}/events`: authenticated fetch/SSE with bounded queues.
- GET `/v1/schema`: JSON Schema for the implemented notification and snapshot types.
- GET `/healthz`: readiness only.

Commands use string IDs, strict params, protocol version 1, and server-instance
IDs on mutations. Duplicate mutations return the original admission result;
changed params conflict. Busy and stale sessions reject new work. Reconnecting
takes a new snapshot plus tail; there is no Last-Event-ID replay. The browser
checks identities, sequence continuity, known states, and runtime data shapes.
It does not automatically retry uncertain mutations. Backend restart never
automatically resubmits a task.

The advertised `vega.session_delete` extension adds [idle-session deletion](session-lifecycle.md).

Explicit extensions are advertised: `vega.demo` carries the selected file and
legacy demo instructions (demo mode only); `vega.run` carries ordinary instructions;
`vega.snapshot_notifications` includes a full authoritative snapshot
with each event. The client replaces its projection from that snapshot. Individual
event data still carries run/message/tool updates. Complete text messages are
supported. Anthropic and GitHub Copilot advertise `text_deltas`.
Approvals are false. durable_sessions is true only with --state-file;
storage_status is memory, ready, or failed. A failed store makes /healthz return 503
and stops new work. Streamed messages retain partial text
on failure/cancellation; see [streaming semantics](streaming.md). Tool input stays
null until there is a validated input projection; arguments_json is an additional
escaped diagnostic field, not a promise of validated input. Run-local tool IDs are
namespaced by run in the GUI projection.

Session listing returns all retained sessions (at most 16); smaller pages/cursors
are rejected until pagination is implemented.

OpenRPC generation, generated client types, attachments, reasoning blocks,
approvals, and remote deployment remain follow-up work.

Successful run transcripts become the next run's model context. Failed/cancelled
runs remain visible, but their incomplete tool groups are omitted from future model
context. Context pruning and provider-specific continuation data are not yet present.

## Ownership, bounds, and access

One Eppect ManagedRuntime owns the agent roots and a scoped HTTP runner.
The session coordinator performs admission, deduplication, snapshot replacement,
and event sequencing on one asyncio-compatible loop. Persistent controllers serialize
RPC and event transactions, awaiting checkpoint writes in joined workers before
publishing updates or scheduling actions. In-memory controllers remain synchronous. It never waits
for a network observer. Cancellation acknowledgement is separate from terminal
state, which arrives after owned request/tool cleanup. A pending tool without a
result becomes unknown on cancellation; it is not automatically replayed.

Bounds are advertised at initialization: 16 sessions, 32 runs per session,
32 subscriptions, 64 KiB requests, 512 KiB snapshots, and 32 events / 4 MiB per
subscriber queue. Normal snapshot changes reserve terminal-state headroom.
Overflow closes only that subscription; reattach for fresh state. Unattached
subscriptions expire after 30 seconds. Normal mutation admission is capped at 512
retained keys; cancellation and session deletion share reserved cleanup capacity. A GUI read is capped at 16 KiB.
Restart to reset the process mutation budget. Session/run limits remain across durable
restarts. Delete an idle session to free its slot and all retained runs; archival
and context pruning are not implemented. Use another state file for a fresh store.

The listener binds 127.0.0.1, rejects other Host names and cross-origin requests,
and requires a bearer token for RPC, schema, and event streams. Text renders
through textContent, not HTML. Static assets have a restrictive CSP. The workspace
file tool still assumes trusted local files; root resolution is not an OS sandbox.
