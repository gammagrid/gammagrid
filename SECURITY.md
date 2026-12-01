# Security Policy

## Reporting a vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Email **[hello@gammagrid.io](mailto:hello@gammagrid.io)** with a description
of the issue and steps to reproduce it. We'll acknowledge receipt and follow
up as soon as we can.

## Scope

GammaGrid is a self-hosted dashboard intended to run on `localhost` (the
default `docker-compose.yml` publishes the port on `127.0.0.1` only, not the
local network). It has no authentication layer, stores no credentials, and
its only outbound calls are to Yahoo Finance (via `yfinance`), Cboe (the public
directory of symbols with listed options, downloaded weekly to fill the
Add-ticker search box — it sends nothing about you or your watchlist), and, in
the UI, an embedded TradingView chart widget. The optional MCP server
(`python -m app.mcp`, see `docs/mcp.md`) adds no outbound call: it talks over
stdin/stdout to the assistant that starts it and reads the database as
`gammagrid_reader`, a role with `SELECT` only. Relevant reports include anything
that would let a snapshot's data, the database, or the host running the
container be compromised — not "the app has no login screen," which is a
known, intentional property of a single-user local tool.

## Published image

`ghcr.io/gammagrid/gammagrid` is built by the public workflow in
`.github/workflows/image.yml`, from the release tag, after the same checks as
every pull request. Nothing is added to it by hand. If you would rather not
trust it, `docker compose up --build` builds the same thing from the source
you can read.

## Supported versions

Pre-1.0, only the latest released version is supported. There is no formal
LTS branch at this stage.
