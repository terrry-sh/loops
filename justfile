set positional-arguments

setup:
    uv sync --locked --package vega-punk

web-setup:
    pnpm --dir vega-punk/web install --frozen-lockfile

web-build:
    pnpm --dir vega-punk/web build

serve *args:
    uv run --locked --package vega-punk vega-punk serve --web-dist vega-punk/web/dist "$@"
