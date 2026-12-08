set positional-arguments

setup:
    uv sync --locked --package vega-punk --extra web

web-setup:
    pnpm --dir vega-punk/web install --frozen-lockfile

web-build:
    pnpm --dir vega-punk/web build

serve *args:
    uv run --locked --package vega-punk --extra web vega-punk serve --web-dist vega-punk/web/dist "$@"
