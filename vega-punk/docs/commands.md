# Command execution

Start the local server with explicit command authorization:

```sh
just serve --provider anthropic --model YOUR_MODEL_ID --allow-edits --allow-commands
```

--allow-commands registers run_command. It is independent of --allow-edits,
which controls registration of edit_file/create_file. Commands have the host
user's filesystem and network access and can change files even when dedicated
edit tools are disabled. This is not a sandbox or a command allowlist.

The default server registers neither commands nor edit tools. Task text and RPC
options cannot expand its policy. Initialization advertises host_commands when
command execution is enabled, file_edits separately, and command_timeout_seconds.
The app displays host command access explicitly rather than a read-only label.
There is no per-command approval flow in this slice.

## Arguments and results

run_command accepts:

- argv: one through 128 strings, with a nonempty executable and at most 8192
  total UTF-8 bytes including argument separators.
- cwd: optional workspace-relative working directory, default ".". It must resolve
  to a directory inside the configured workspace.
- timeout_seconds: optional positive deadline no greater than the server limit.

Unknown/duplicate fields, malformed Unicode, NULs, invalid paths, non-finite
numbers, and oversized arguments are rejected before process creation. There is
no env argument. JSON arguments are limited to 64 KiB.

The tool uses argv directly with no implicit shell. Shell syntax is literal
unless argv explicitly invokes a shell. stdin is closed via DEVNULL; there is
no interactive terminal, PTY, or live stdout protocol yet.

The default deadline is 60 seconds, configurable up to 3600 with
--command-timeout. Waiting for the shared process slot counts toward it. One
command executes at a time per registered workspace tool instance. A model can
request a smaller deadline, but cannot raise the configured limit.

Combined retained stdout/stderr is capped at 16 KiB by default. Overflow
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

## Lifetime and environment

A new POSIX process group owns the command and ordinary descendants. On timeout,
overflow, cancellation, or completion, cleanup sends SIGTERM to any remaining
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
This initial implementation requires POSIX process groups and a single asyncio
runtime for a shared RunCommand instance.

The inherited environment contains only PATH, HOME, TMPDIR, LANG, LC_ALL,
LC_CTYPE, and TZ when present, plus TERM=dumb. Provider keys and arbitrary host
variables are not forwarded. This reduces accidental inheritance, not host access:
a permitted command can still read files or explicitly start a shell.
