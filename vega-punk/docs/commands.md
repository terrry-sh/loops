# Command execution

Vega-punk's terminal and web commands register only `bash` by default on POSIX.
Select `bash_job`, `monitor` and `run_command` individually in
[`vega-punk config`](../README.md#configure-tools). Start with a live model to run commands
from a task.

```sh
just serve --provider anthropic --model YOUR_MODEL_ID
```

Use `--no-commands` to disable the command tools, or `--allow-commands` to
permit the selected commands. Commands run with the host user's filesystem and
network permissions. Python callers enable the command tools
through `WorkspacePolicy(allow_commands=True)`. Both frontends display when
host command execution is enabled.

Use [permission rules](extensions.md#permissions-and-one-time-approvals) to
allow, deny or request approval for particular commands or working directories.
Use `--ask-each` for one-time approval of every tool call. Rules apply to the
submitted command and its working directory. A process can still access other
files with your account's permissions.

## Arguments and results

`bash` accepts a nonempty `command` string and runs it using non-interactive
Bash. Use it for pipelines, redirection, variables, and compound commands.

```json
{"command":"git status --short && python -m unittest","cwd":"."}
```

`run_command` accepts `argv`, with one through 128 strings and a nonempty
executable. It passes the argument vector directly to the process.

Both command tools accept the following optional fields.

- `cwd` is a workspace-relative working directory and defaults to `.`.
- `timeout_seconds` is a positive deadline within the server limit.

Unknown/duplicate fields, malformed Unicode, NULs, invalid paths, non-finite
numbers, and oversized arguments are rejected before process creation.
The JSON arguments are capped at 64 KiB, and arguments passed to the process
are capped at 8192 UTF-8 bytes including separators. The tools use closed stdin
and capture output for the tool result. Bash starts without loading profile or
rc files.

The default deadline is 60 seconds, configurable up to 3600 with
`--command-timeout`. Foreground commands share one process slot per workspace,
and waiting for that slot counts toward the deadline. A model can request a
smaller deadline, up to the configured maximum.

Foreground output capture is capped at 16 KiB by default. Overflow
terminates the process group and returns a failed tool observation with retained,
truncated output. Both pipes are consumed concurrently through a bounded asyncio
protocol; excess bytes are not buffered in a growing list. Invalid output UTF-8
is replaced for display. Headless callers may configure a positive output bound
up to 64 KiB.

Results are plain text containing the exit code/reason, stdout, and stderr.
Nonzero exit, timeout, output overflow, and expected startup failures are tool
errors, not model failures. The model can inspect a failed check and continue.
Nothing is automatically retried. The existing GUI tool cards display output
without HTML interpretation.

## Background Bash

Enable `bash_job` or `monitor` to add the background option. Use
`background: true` to start a job and get its ID immediately. The job has
its own execution slot and can keep running while the agent uses Bash in the
foreground. The default job deadline is one hour. Set `--background-timeout`
to a positive number of seconds up to 86400. A job can request a shorter
`timeout_seconds`.

```json
{"command":"npm run dev","cwd":".","background":true}
```

Pass the job ID to `bash_job` for `status`, `output`, `wait`, or `stop`.
`list` shows the current session's jobs. Use `notify` with a job ID to keep
working while the job runs. An already finished job returns its status
immediately. Otherwise, the backend delivers the exit status once at the
next model boundary after completion. If the model finishes its turn first,
the run waits without polling or spending model requests. Steering can wake
it early. The run request budget still applies. Watches end with the run.
The exit notification excludes stdout and stderr. Use `output` to read them. `wait` returns after at most 10 seconds
and includes recent output. `stop` waits for process cleanup. The backend
keeps the latest 8 KiB of each output stream and reports whether earlier output
was dropped. It allows up to four active jobs and retains up to 32 job records.

`monitor` watches an existing job for exit or for a literal substring on
stdout or stderr. It checks retained output and then watches new output for
the duration of the call. The result's `event` is `match`, `exit`, or `timeout`.
A timeout leaves the job running. Pass `wait_seconds` to set a deadline up to
10 seconds. It defaults to five seconds. Pass `null` to suspend until a
match or process exit, subject to the job's own deadline.

```json
{"job_id":"JOB_ID","contains":"Listening on","wait_seconds":10}
```

Jobs are available across turns and frontend reconnects to the same backend.
Cancelling an active run stops the jobs started in that run. Deleting a session
stops its jobs. Normal backend shutdown stops all jobs and joins cleanup. A new
backend starts with an empty job list. Saved transcripts keep job receipts and
any output the agent already retrieved.

## Lifetime and environment

A new POSIX process group owns the command and ordinary descendants. On timeout,
foreground output overflow, cancellation, or completion, cleanup sends SIGTERM to any remaining
group, allows a 200 ms grace period, then sends SIGKILL. It joins leader exit,
closes pipes, and waits for transport completion. This includes background
children left after the leader exits. Process creation and cleanup are shielded
and joined under repeated cancellation; no child is abandoned between OS creation
and receipt of the process handle.

Deadlines trigger termination; terminal acknowledgment also waits for startup
and cleanup. OS stalls can delay that acknowledgment. Processes that deliberately
leave the group (or become unsignalable) are outside this cleanup guarantee.
Public pipe-transport closure prevents an escaped descendant holding stdout from
hanging the adapter; it does not terminate that escaped process.

Stop does not undo command side effects. If interruption prevents delivery of the
tool result, its view becomes unknown after cleanup. Inspect workspace/process
state before asking for a retry. Runtime disposal also joins running commands.
The command tools use POSIX process groups in a shared asyncio runtime.

The inherited environment contains only PATH, HOME, TMPDIR, LANG, LC_ALL,
LC_CTYPE, and TZ when present, plus TERM=dumb. Provider keys and arbitrary host
variables are not forwarded. This reduces accidental inheritance, not host access:
a permitted command can still read files or explicitly start a shell.

## Fetching web pages

`webfetch` takes a `url` and returns text prefixed with the final URL. It
supports HTML, Markdown, plain text, JSON, and XML. HTML is converted to text.
The tool checks redirect destinations, connects to public addresses only, and
caps the returned text at 16 KiB. Use `--no-webfetch` to disable it for either
frontend. Python callers enable it with `WorkspacePolicy(allow_webfetch=True)`.
