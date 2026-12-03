# garmin-mcp

A self-hosted cache of your Garmin Connect data with a read-only [MCP](https://modelcontextprotocol.io) server in front of it, so an AI assistant such as Claude can answer questions about your sleep, heart rate, stress, HRV, training readiness and activities.

It has two parts:

- **`garmin-sync`** logs in to Garmin Connect with [python-garminconnect](https://github.com/cyberjunky/python-garminconnect) and copies your data into a local SQLite database. A systemd timer runs it every five minutes; unless the watch has synced since the last run or three hours have passed, it only checks the device sync time and exits.
- **`garmin-mcp`** serves that database over MCP (streamable HTTP, built on [FastMCP](https://gofastmcp.com)). Clients sign in through GitHub OAuth and only one GitHub account is accepted. It also exposes two small JSON endpoints for Grafana dashboards.

The MCP server never talks to Garmin and opens the database read-only, so nothing a client sends can change your data or reach your Garmin account.

## MCP tools

| Tool | What it returns |
|---|---|
| `sync_status` | When the watch last synced to Garmin Connect, when the cache last checked and fetched, the last sync error, and the range of dates stored |
| `daily_summary(start, end)` | One flat row per day: steps, distance, calories, intensity minutes, resting/min/max heart rate, stress, Body Battery, SpO2, respiration, sleep duration, stages and score, HRV, training readiness, VO2max |
| `intraday(metric, start, end, max_points)` | Within-day samples of `heart_rate`, `stress`, `body_battery`, `respiration` or `spo2`, averaged into at most `max_points` buckets |
| `activities(start, end)` | Recorded activities with type, duration, distance, heart rate, training effect and load |
| `activity_detail(activity_id)` | The full Garmin summary of one activity |
| `day_detail(day, kind)` | The raw Garmin payload of one kind (`stats`, `sleep`, `hrv`, `stress`, ...) for one day |
| `query(sql)` | Read-only SQL against the cache, at most 2000 rows |

Dates are local calendar dates (`YYYY-MM-DD`); intraday timestamps are UTC epoch milliseconds.

## Requirements

- A Linux host with systemd that is always on (a small VPS is enough: the sync is capped at 256 MB and the server at 384 MB).
- A public HTTPS hostname for the MCP server, for example through a reverse proxy or a Cloudflare Tunnel pointing at `127.0.0.1:8470`.
- A Garmin Connect account.
- A GitHub account to sign in with, and a GitHub OAuth app.
- Nix, or a recent Python 3 with `fastmcp` and `garminconnect` 0.3.19 if you run it without Nix.

## Configuration

### 1. Create a GitHub OAuth app

On GitHub, go to Settings, Developer settings, OAuth Apps, New OAuth App:

- **Homepage URL**: `https://garmin.example.com`
- **Authorization callback URL**: `https://garmin.example.com/auth/callback`

Copy the client ID and generate a client secret.

### 2. Write the secrets file

The server reads its secrets from `/etc/garmin/env` and refuses to start without it. Make it readable by root only (`chmod 600`):

```sh
GITHUB_CLIENT_ID=<OAuth app client ID>
GITHUB_CLIENT_SECRET=<OAuth app client secret>
GARMIN_JWT_KEY=<random string, e.g. from: openssl rand -base64 48>
GARMIN_API_TOKEN=<random string, e.g. from: openssl rand -hex 32>
```

`GARMIN_JWT_KEY` signs the tokens the server hands to MCP clients; changing it signs every client out. `GARMIN_API_TOKEN` is the bearer token for the Grafana endpoints.

### 3. Module arguments

`module.nix` is a function of `pkgs` and a settings set:

| Argument | Default | Meaning |
|---|---|---|
| `baseUrl` | required | The public URL of the server, e.g. `https://garmin.example.com` |
| `allowedLogin` | required | The only GitHub username allowed to sign in |
| `port` | `8470` | Local port the server listens on (always `127.0.0.1`) |
| `interval` | `"*:0/5"` | systemd `OnCalendar` expression for the sync timer |

## Installation

### With Nix

The module returns a list of derivations: the `garmin-sync` command and three systemd unit files under `etc/systemd/system/`. Add the repository as a non-flake input and join the list into the package set of your host:

```nix
inputs.garmin-mcp = {
  url = "github:bdim404/garmin-mcp";
  flake = false;
};
```

```nix
pkgs.buildEnv {
  name = "server";
  paths = import "${garmin-mcp}/module.nix" pkgs {
    baseUrl = "https://garmin.example.com";
    allowedLogin = "your-github-username";
  };
}
```

Install that environment as a profile, link the unit files from the profile's `etc/systemd/system/` into `/etc/systemd/system/`, then:

```sh
systemctl daemon-reload
systemctl enable --now garmin-sync.timer garmin-mcp.service
```

### Without Nix

```sh
pip install fastmcp garminconnect==0.3.19
```

Run the two scripts with the same environment the unit files set (see `module.nix`):

```sh
export GARMIN_DB=/var/lib/garmin/garmin.db
export GARMIN_TOKENS=/var/lib/garmin/garmin_tokens.json
python3 garmin-sync.py

export GARMIN_BASE_URL=https://garmin.example.com
export GARMIN_ALLOWED_LOGIN=your-github-username
export GARMIN_PORT=8470
export FASTMCP_HOME=/var/lib/garmin/fastmcp
set -a; . /etc/garmin/env; set +a
python3 garmin-mcp.py
```

## First run

Log in to Garmin once, interactively, on the host. Your password is used for this login only and is never stored; the session tokens go to `/var/lib/garmin/garmin_tokens.json` (mode 600) and refresh themselves from then on:

```sh
sudo garmin-sync login
```

The sync timer does nothing until that file exists. To load history, backfill a number of days (it waits two seconds between days to stay gentle on Garmin):

```sh
sudo garmin-sync backfill 90
```

Then start the timer and the server, and check `journalctl -u garmin-sync -u garmin-mcp`.

## Connecting a client

The MCP endpoint is `https://garmin.example.com/mcp`.

- **Claude (web, desktop, mobile)**: Settings, Connectors, Add custom connector, and paste the URL. Claude opens a GitHub sign-in the first time.
- **Claude Code**: `claude mcp add --transport http garmin https://garmin.example.com/mcp`, then run `/mcp` to sign in.
- Any other MCP client that supports streamable HTTP with OAuth. Redirects are allowed to `claude.ai`, `claude.com`, the Claude desktop app (`claude://claude.ai/...`) and `localhost`; add others to `allowed_client_redirect_uris` in `garmin-mcp.py` if your client needs them.

## Grafana

`GET /api/daily` and `GET /api/series` return JSON for the [Infinity data source](https://grafana.com/grafana/plugins/yesoreyeram-infinity-datasource/). Both need the header `Authorization: Bearer <GARMIN_API_TOKEN>` and take `from` and `to` in epoch milliseconds (use `${__from}` and `${__to}`):

- `/api/daily?from=...&to=...` returns the same rows as `daily_summary`, each with a `time` field.
- `/api/series?metric=heart_rate&from=...&to=...&interval=...` returns `{time, value}` points; `interval` is a bucket width in milliseconds (`${__interval_ms}`), and anything under a minute returns raw samples.

## Suggested use

- Ask for trends rather than single numbers: "How has my sleep score and HRV changed over the last four weeks?", "Compare my resting heart rate in the weeks before and after I started running." The assistant calls `daily_summary` for these and the answer stays small.
- Ask about a specific day or night: "Why was my Body Battery so low yesterday afternoon?" uses `intraday` for the curve and `activities` for what you did.
- Ask the assistant to call `sync_status` first if you just finished a workout; data appears a few minutes after the watch syncs to Garmin Connect.
- Use `query` for anything the other tools do not cover, such as weekly averages or activity counts by type. The table layout is in the tool's description.
- Prefer `daily_summary` and `intraday` over `day_detail` and `activity_detail`: the raw payloads are large and fill the assistant's context quickly.

## Privacy and security

- This is health data. Keep `allowedLogin` to your own account and keep the server behind HTTPS.
- The server listens on `127.0.0.1` only; expose it through a proxy or tunnel, never directly.
- `garmin_tokens.json` gives full access to your Garmin account. It stays on the host with mode 600; do not put it in version control or a secrets manager that syncs elsewhere.
- The state directory `/var/lib/garmin` is created with mode 700.

## Caveats

- Garmin has no public API for personal data. python-garminconnect uses the same endpoints as Garmin's own web app, and Garmin can change them at any time. If logins start failing, update `garminconnect` and run `garmin-sync login` again.
- The sync refetches UTC yesterday, today and tomorrow plus the last three days of activities. Older days are only refetched by `backfill`.

## License

[MIT](LICENSE)
