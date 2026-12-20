# Factorio Live Memory Viewer

A read-only, MOD-free Factorio memory reader plus a companion web dashboard.

This project reads `/proc/<pid>/mem` only. It never writes game memory and never calls Lua game functions from the reader. Optional RCON is used only for low-frequency, read-only data that is still experimental (flow statistics, pollution, evolution, and a few direction fallbacks).

> The bundled memory offsets target **Factorio 2.1.25 (build 88022, linux64 headless, `63787c3e163c6cb78ba3886c2ed27c4605a357a02d18822c547110e16eff2544`)**. Factorio builds are not binary-compatible: see [docs/MEMORY_FEATURES.md](docs/MEMORY_FEATURES.md) before upgrading.

## Features

- Live map: entities, terrain/water/landfill tiles, ore patches, cliffs, players, direction, and container/machine inventory.
- Map details: recipe, machine status, input/output inventory, storage tank fluids, belt contents.
- Production statistics: live flow rates, cumulative production/consumption, per-prototype power, total power/capacity, pollution, evolution factor, and theoretical capacity.
- Research: current research, queue, researched technologies and technology-tree flags.
- History sampler and optional local watcher: alerts, rules, research auto-next, and research queue writes through RCON.
- Read-only proxy and password-protected write operations for the web UI.
- Regression scripts for validating a new binary layout.

## Repository Layout

```text
reader/
  factorio_reader_proto.py     Main /proc/pid/mem reader HTTP service
  factorio_reader_proxy.py     Read-only allow-list proxy
viewer/
  factorio_viewer_mod.py       Companion web dashboard server
  factorio_watch.py            Optional local watcher / alert engine
  templates/
    map.html                   Main live map page
    stats.html                 Production/statistics page
    research.html              Research page
tests/
  reader_regression.py         Test-instance regression script
  main_test.py                 Main-instance regression script
docs/
  USAGE.md                     Installation and operating guide
  ARCHITECTURE.md              Data flow and components
  MEMORY_FEATURES.md           Memory offsets/features and relocation guide
  SECURITY.md                  Safety and deployment notes
  CHANGELOG.md                 Version history
```

## Safety

- Reader memory access is read-only (`/proc/<pid>/mem` opened `O_RDONLY`).
- Memory scanning is chunked; no whole-process memory snapshot.
- The optional proxy only forwards an allow-list of read-only paths.
- Web writes (research queue/rules) require login and are separate from the reader.
- Do not expose viewer or reader ports directly to the public internet; put them behind a LAN/VPN or authenticated reverse proxy.
- Use only on servers you own or are authorized to inspect. Respect the rules of any multiplayer server.

## Quick Start

See [docs/USAGE.md](docs/USAGE.md) for the complete setup. Minimal flow:

```bash
# 1. Generate symbol table for the exact Factorio binary
nm -C /path/to/factorio > /tmp/fnm.txt

# 2. Run the reader (Linux; as root or a user allowed to read /proc/<pid>/mem)
export FACTORIO_PORT=34197
export FACTORIO_INSTANCE=main
export LISTEN_HOST=127.0.0.1
export LISTEN_PORT=34310
export FNM_PATH=/tmp/fnm.txt
python3 reader/factorio_reader_proto.py

# 3. Optional read-only proxy
export READER_HOST=127.0.0.1
export READER_PORT=34310
export PROXY_LISTEN_HOST=127.0.0.1
export PROXY_LISTEN_PORT=34311
python3 reader/factorio_reader_proxy.py

# 4. Viewer
export FACTORIO_READER_BASE=http://127.0.0.1:34310
export FACTORIO_VIEWER_ROOT=/var/lib/factorio-viewer
export FACTORIO_TEMPLATES_DIR=/path/to/viewer/templates
export FACTORIO_RCON_PORT=34198
export FACTORIO_RCON_PASSWORD=change-me
export FACTORIO_VIEWER_PASSWORD=change-me
python3 viewer/factorio_viewer_mod.py
```

Use the proxy for public browser traffic (`FACTORIO_READER_BASE=http://127.0.0.1:34311`).

## API Overview

Reader and proxy:

```text
GET /health
GET /entity?unit=<n>
GET /status?unit=<n>
GET /inventory?unit=<n>
GET /fluid?unit=<n>
GET /belt?unit=<n>
GET /batch?what=status|entity|inventory|fluid|belt&units=1,2,3
GET /research
GET /players
GET /entities?class=<Class>&limit=<n>
GET /all_entities?surface=<n>
GET /terrain?surface=<n>&x1=&y1=&x2=&y2=&step=1
GET /tile?surface=<n>&x=&y=
GET /ores?surface=<n>[&totals=1]
GET /power
GET /totals?limit=<n>
GET /index
```

Viewer:

```text
GET  /api/live?surface=<n>
GET  /api/detail
GET  /api/belts?units=1,2,3
GET  /api/history?limit=<n>
GET  /api/research_state
GET  /api/techs
GET  /api/session
POST /api/login
POST /api/rules
POST /api/research
POST /api/research_config
```

## Compatibility Notes

The viewer expects optional legacy metadata files in `FACTORIO_VIEWER_ROOT` (for example `surfaces/1.json`, `current.json`, `recipes.json`, `techs.json`). They are **not** included in this repository because they contain game-world data. Core live map/reader functions work without them; recipe theory, translations, and a few legacy fallbacks improve when provided.

The dashboard includes an optional RCON sampler and optional watcher. They are for convenience only and can be disabled if you want a pure reader-only deployment.

## License

MIT — see [LICENSE](LICENSE).

## Disclaimer

This is an experimental reverse-engineering project. Always test on a spare instance, keep backups, and never run it against a server without permission.