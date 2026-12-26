# NetWatch

Network monitoring and automation platform for multi-site, multi-vendor networks.

[![CI](https://github.com/ronnygorani/netwatch/actions/workflows/ci.yml/badge.svg)](https://github.com/ronnygorani/netwatch/actions/workflows/ci.yml)

NetWatch keeps a central inventory of network devices, polls them over SSH on a
schedule, and serves health data through a single versioned REST API with a live
dashboard on top. It ships with a reproducible three-switch Arista cEOS lab so the
whole platform can be run and demonstrated on one machine.

## Features

- Change management: propose a config change, review the diff the device itself
  computes, and require approval from a second person. Only that approved diff is
  ever pushed
- Self-reverting changes: every commit carries an undo timer on the device. If
  NetWatch cannot reconnect and confirm, the device restores itself, even when the
  change cut off management access. Rollouts stop at the first device with a problem
- Config templating with global/site/device variable inheritance, so a VLAN is
  declared once at the site level and every switch there inherits it
- Config drift detection correlated with the change workflow: every config change
  is recorded with a diff and marked authorized or unauthorized depending on
  whether an approved change explains it
- Append-only audit trail of changes, device edits, jobs, inventory syncs and logins
- Device inventory synced from Nautobot as the source of truth, with full CRUD
  over a versioned REST API (`/v1`)
- Scheduled SSH health polling (CPU, memory, uptime) with a bounded concurrent
  worker pool; one slow or dead device never stalls a cycle
- Scoped API key authentication for services (keys stored as SHA-256 hashes only)
- Collector heartbeat with staleness detection: a dead poller shows up red on the
  dashboard instead of leaving stale data that looks healthy
- Pagination, per-key rate limiting, and automatic metric retention
- Safe by default: refuses to run outside development with placeholder secrets,
  and slows password guessing without letting an outsider lock an account
- Honest status: "no drift" is only shown as good news when every device was
  actually checked, and a device that answers without readings is degraded, not up
- Database schema managed entirely by Alembic migrations
- Single-file dashboard with no build step
- One-command demo with simulated switches, run end to end in CI
- Lab topology defined as code with ContainerLab and Arista cEOS

## Architecture

Docker Compose runs the FastAPI control plane, a PostgreSQL database, the SSH
poller, a background worker for long-running jobs, Redis as the job broker, and
optionally Nautobot with its own database as the source of truth. Every component
communicates exclusively through the API; nothing else touches the application
database. Configuration enters only through environment variables, so the same
images run in development, CI, and production.

## Tech stack

Python 3.12, FastAPI, SQLAlchemy 2 + Alembic, PostgreSQL 16, Redis + RQ,
NAPALM and Netmiko, Nautobot, Jinja2, JWT + PBKDF2, Docker Compose,
ContainerLab with Arista cEOS, GitHub Actions.

## Try it in one command

Needs only Docker with the compose plugin. No switches, vendor images or
configuration:

```bash
git clone https://github.com/ronnygorani/netwatch.git
cd netwatch
docker compose -f demo/docker-compose.yml up --build -d
```

This starts NetWatch with four simulated Arista switches at two sites. They speak
the same management protocol as real ones, so NetWatch runs exactly as it would in
production. The demo already has a past: one approved change, one change waiting for
approval, and one edit somebody made by hand.

1. Open `dashboard/index.html` in a browser. The hand edit shows as unexplained drift.
2. Open <http://localhost:8000/docs>, click **Authorize**, and log in as `approver`
   with password `demo-approver`. The other logins are `viewer`, `operator` and
   `admin`, with passwords in the same style.
3. `GET /v1/drift/{event_id}/diff` with id 2 shows what was changed by hand.
4. `GET /v1/changes/2` shows the waiting change and each switch's own diff. Approve it,
   then log in as `operator` and execute it.

Try to break it. Log in as `operator` and propose a change that cuts a switch off:

```json
{"title": "Oops", "device_ids": [1], "config_snippet": "interface Management0\n   shutdown"}
```

Approve it as `approver` and execute it. The switch goes silent, gets no
confirmation, and undoes the change by itself about two minutes later.

To remove the demo: `docker compose -f demo/docker-compose.yml down`.

## Install

```bash
./setup.sh
```

This writes `.env` with random secrets, starts NetWatch, gives the poller its key and
asks you to create the first admin. On Windows, run it inside WSL. It is safe to run
again. It also offers to run Nautobot as the source of truth, which needs about 2 GB
more memory.

Without Nautobot, add devices through the API with a key of your own:

```bash
docker compose exec api python -m app.create_api_key my-laptop "devices:write jobs:run"

curl -X POST http://localhost:8000/v1/devices \
  -H "X-API-Key: <the key it printed>" -H "Content-Type: application/json" \
  -d '{"hostname": "sw1", "ip_address": "10.0.0.1", "site": "HQ", "device_type": "arista_eos"}'
```

The compose file is meant for a trusted network: it has no TLS, and the API reloads on
code changes. A three-switch Arista cEOS topology for ContainerLab is included under
`lab/` for development against real network operating systems.

## API overview

| Method | Endpoint                    | Description                    | Auth           |
|--------|-----------------------------|--------------------------------|----------------|
| GET    | `/health`                   | Service and database status    | none           |
| GET    | `/v1/devices`               | List devices (paginated)       | none           |
| POST   | `/v1/devices`               | Add a device                   | `devices:write`|
| PATCH  | `/v1/devices/{id}`          | Update a device                | `devices:write`|
| DELETE | `/v1/devices/{id}`          | Remove a device                | `devices:write`|
| GET    | `/v1/devices/{id}/metrics`  | Metric history (paginated)     | none           |
| POST   | `/v1/metrics`               | Ingest a metric                | `metrics:write`|
| GET    | `/v1/metrics/latest`        | Latest metric per device       | none           |
| POST   | `/v1/poller/heartbeat`      | Collector liveness report      | `metrics:write`|
| GET    | `/v1/poller/status`         | Collector status               | none           |
| POST   | `/v1/sot/sync`              | Sync inventory from Nautobot   | `sot:sync`     |
| POST   | `/v1/webhooks/nautobot`     | Source-of-truth change event   | HMAC signature |
| POST   | `/v1/jobs`                  | Queue a background job         | `jobs:run`     |
| GET    | `/v1/jobs/{id}`             | Job status and result          | viewer or `jobs:run` |
| GET    | `/v1/backups/{id}`          | Config backup content          | operator or `backups:read` |
| POST   | `/v1/auth/login`            | Obtain a JWT                   | none           |
| POST   | `/v1/changes`               | Propose a config change        | operator       |
| GET    | `/v1/changes/{id}`          | Change with its device diffs   | viewer         |
| POST   | `/v1/changes/{id}/preview`  | Retry a failed device preview  | operator       |
| POST   | `/v1/changes/{id}/approve`  | Approve (never your own)       | approver       |
| POST   | `/v1/changes/{id}/execute`  | Execute an approved change     | operator       |
| PUT    | `/v1/variables`             | Set variables for a scope      | operator       |
| GET    | `/v1/variables`             | Variables at every scope       | viewer         |
| POST   | `/v1/templates/{name}/render` | Preview rendered config      | viewer         |
| GET    | `/v1/drift`                 | Observed config changes        | none           |
| GET    | `/v1/drift/status`          | Whether every device is checked| none           |
| GET    | `/v1/drift/{id}/diff`       | Unified diff of a drift event  | viewer         |
| POST   | `/v1/drift/{id}/acknowledge`| Explain unauthorized drift     | operator       |
| GET    | `/v1/audit`                 | Audit trail                    | approver       |

Services authenticate with an `X-API-Key` header and scoped keys; people log in
for a JWT and carry a role (viewer, operator, approver, admin). Endpoints marked
`none` are what the dashboard reads, so keep the API on a trusted network. List endpoints
return `{items, total, limit, offset}` envelopes. Full request and response
schemas are in the interactive docs at `/docs`.

## Development

```bash
ruff check api/ poller/ demo/ && ruff format api/ poller/ demo/ --check   # lint
cd api && pytest tests/ -q                                    # API tests (SQLite)
cd poller && pytest tests/ -q                                 # parser and runner tests
```

Set `TEST_DATABASE_URL` to run the API tests against PostgreSQL; CI does this on
every push, along with an Alembic upgrade/downgrade/upgrade cycle and a Docker
image build.

## Roadmap

| Phase | Scope                                                              | Status      |
|-------|--------------------------------------------------------------------|-------------|
| 1     | API foundation, PostgreSQL, Docker, CI                             | Done        |
| 2     | Device inventory, SSH poller, dashboard                            | Done        |
| 3     | Auth, migrations, concurrency, versioning, rate limits, retention  | Done        |
| 4     | ContainerLab cEOS lab, multi-vendor polling via NAPALM             | Done        |
| 5     | Nautobot as the source of truth                                    | Done        |
| 6     | Change workflow with approvals, job queue, audit trail, templating | Done        |
| 7     | Config drift detection (done), streaming telemetry                 | In progress |
| 8     | Kubernetes, Terraform, AWS deployment                              | Planned     |
