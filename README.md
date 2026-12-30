# Loops

Loops contains two Python projects that build together from this checkout.

| Project | Purpose |
| --- | --- |
| [Eppect](eppect/) | A typed effect runtime with a Rust interpreter, generator composition, structured concurrency, and resource scopes. |
| [Vega-punk](vega-punk/) | A local coding agent with terminal and web frontends and a Python API built on Eppect. |

## Run Vega-punk

Install Python 3.14, [uv](https://docs.astral.sh/uv/), and a Rust toolchain with
a C linker. Launch the terminal frontend from the repository root.

```sh
uv run --locked --package vega-punk vega-punk tui
```

The Ratatui frontend runs in the same process as the Python agent. Press
**Ctrl+K** to search actions. See the
[Vega-punk guide](vega-punk/README.md#terminal-frontend) for shortcuts and session
persistence.

On macOS and Linux, the CLI starts with Bash as its only agent tool.
Run `uv run --locked --package vega-punk vega-punk config` to
[choose tools in your browser](vega-punk/README.md#configure-tools).
Press **Alt+L** to connect OpenAI, GitHub Copilot or Google Gemini in the terminal. Press **Alt+M** to [choose a provider, model and reasoning effort](vega-punk/README.md#choose-a-model).

For the web frontend, also install `just`, Node.js 24, and pnpm 11, then run the
following commands from the repository root.

```sh
just install-desktop
just serve
```

Open the printed loopback URL, enter the access token and select **Choose model**. Use `--root` to select a workspace. See the
[Vega-punk guide](vega-punk/README.md) for live models and tool permissions.

`just install-desktop` also installs the `vega-punk` CLI with `uv tool`. For
the CLI alone, use `just install-cli`. To install the desktop, iPhone, and
Forerunner 955 apps together, see [`just install-all`](vega-punk/docs/companion-setup.md#install-all-three-apps).

For Python-only use, skip the web build and run `uv sync --locked --package eppect`
or `uv sync --locked --package vega-punk`. Both packages resolve from this
workspace. The CLI is `vega-punk` and the Python import is `vega_punk`.

## Design

- [Glossary](eppect/GLOSSARY.md)
- [Eppect ADRs](eppect/docs/adr/)
- [Vega-punk ADRs](vega-punk/docs/adr/)

This checkout contains source, package and build files, and documentation.
