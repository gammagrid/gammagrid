# Ask Claude about your collection

GammaGrid includes an [MCP](https://modelcontextprotocol.io) server, so an AI
assistant such as Claude can answer questions about the option chains *you*
have collected:

> *Where are SPY's walls right now, and how have they moved this month?*
> *What changed in QQQ since yesterday?*
> *Which NVDA contracts traded unusually today, and where did open interest build?*
> *How big a move is priced into SPY this week?*

The assistant calls the server's tools, the server reads your GammaGrid
database, and the answer comes back with the time the figures were collected.
The numbers are the dashboard's own — the same functions compute both.

## What it does and does not do

- **It only reads.** It runs as a database role that has `SELECT` and nothing
  else, in a read-only session. It cannot add tickers, collect, change
  settings or delete anything — the database refuses it, whatever is asked.
- **It does not go online.** It talks to the assistant that started it over
  stdin/stdout and to your Postgres. No port is opened, no account or token
  exists, and nothing is sent to GammaGrid.
- **What you ask about leaves your machine through your assistant.** The
  figures a tool returns become part of your conversation with that assistant,
  and so go wherever the assistant sends your conversations (for Claude, to
  Anthropic). The server sends nothing anywhere itself, but if your collection
  is something you would not paste into a chat, do not connect it.
- **Your data provider's terms apply.** The answers contain data from your
  market-data provider; check its terms before giving that data to an
  assistant.
- **It sees your watchlist only.** A ticker that is not on the watchlist is
  not read, even if older data for it is still in the database.

## Before you start

GammaGrid has to be running (`docker compose up` in its folder) — the server
runs inside the app's container, where the database is already reachable.

The commands below use the container name **`gammagrid-app-1`**, which is what
Docker calls it when the folder is named `gammagrid`, as in the
[Quick start](../README.md#quick-start-five-minutes-no-coding). If your folder
has another name, find yours with:

```bash
docker compose ps --format '{{.Name}}'
```

and use the one ending in `-app-1`.

## Connect Claude Code

One command:

```bash
claude mcp add gammagrid -- docker exec -i gammagrid-app-1 python -m app.mcp
```

Then start `claude` and ask, for example, *"What's on my GammaGrid watchlist?"*
`claude mcp list` should show `gammagrid: … ✔ Connected`. The first word is
only a name: if you also use the hosted GammaGrid connector, call this one
something like `gammagrid-local` so the two are easy to tell apart.

## Connect Claude Desktop

Open **Settings → Developer → Edit Config** and add this to
`claude_desktop_config.json` (merge it into `mcpServers` if the file already
has servers):

```json
{
  "mcpServers": {
    "gammagrid": {
      "command": "docker",
      "args": ["exec", "-i", "gammagrid-app-1", "python", "-m", "app.mcp"]
    }
  }
}
```

Restart Claude Desktop. On macOS, if it says it cannot find `docker`, use the
full path instead: `"command": "/usr/local/bin/docker"` (run `which docker` in a
terminal to see where yours is).

## Other assistants

Any MCP client that can start a local (stdio) server works: the command is
`docker`, and the arguments are `exec -i gammagrid-app-1 python -m app.mcp`.

## The tools

| Tool | Answers |
|---|---|
| `watchlist` | Which tickers are collected, how fresh each is, how much history it has, whether scheduled collection is on |
| `gamma_levels` | The newest call wall, put wall, gamma flip, net GEX and the regime in words |
| `day_changes` | What changed between the two newest trading days — the **Changes** view |
| `gex_profile` | GEX strike by strike around the price, for the near term or one expiry |
| `max_pain` | Max pain of the upcoming expiries, with call and put open interest |
| `gamma_history` | Walls, flip, net GEX, regime and max pain day by day, up to 180 trading days |
| `oi_delta` | The contracts whose open interest changed most between the two newest trading days |
| `unusual_activity` | Contracts trading far above their own usual volume |
| `volatility` | At-the-money IV by expiry with the one-sigma expected move, recent average IV, realized volatility |

Every answer is a sentence plus a structured object, and says when the figures
were collected. GEX is approximate: which side of a trade the dealer is on is
a heuristic, as everywhere in GammaGrid.

## A fresh installation

Until something has been collected, the tools answer *"Collection has not run
yet"* rather than failing — click **Collect SPY now** in the dashboard and ask
again. `day_changes` and `oi_delta` compare two trading days, so they need
collections from two sessions.

## If it does not work

- **`container … is not running`** — GammaGrid is stopped: run
  `docker compose up` in its folder.
- **`No such container: gammagrid-app-1`** — GammaGrid has not been started
  since `docker compose down`, or your container has another name (see
  *Before you start*).
- **"Cannot reach the GammaGrid database"** — the app container is up but
  Postgres is not; `docker compose up` brings both.
- **"The GammaGrid database is not ready for the assistant yet"** — the
  database has not been upgraded to this version. Open the dashboard once
  (the app upgrades it on start) and ask again.
- **"The read-only database role this server runs as is missing"** — you run
  GammaGrid against a Postgres whose user may not create roles. See
  [UPGRADING.md](../UPGRADING.md#a-read-only-role-for-the-mcp-server).
