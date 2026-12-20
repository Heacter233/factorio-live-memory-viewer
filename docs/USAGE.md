# Usage Guide

## Requirements

- Linux with `/proc` and `ptrace_scope` allowing read access to the Factorio process.
- Python 3.10+ (tested on Python 3.12).
- Factorio **2.1.25 build 88022 linux64 headless** for the bundled offsets.
- `nm`/`objdump` (binutils) for generating the symbol table and relocating offsets.
- Root or a user that can read `/proc/<pid>/mem`. On many systems reader should run as the same user as Factorio or as root.
- Optional: local RCON credentials for low-frequency read-only statistics and the web write paths.

The project uses only the Python standard library. The templates are static HTML/JS.

## 1. Identify the Exact Factorio Binary

```bash
sha256sum /path/to/factorio
/path/to/factorio --version
nm -C /path/to/factorio > /tmp/fnm.txt
```

For the supported build:

```text
Version: 2.1.25 (build 88022, linux64, headless)
SHA-256: 63787c3e163c6cb78ba3886c2ed27c4605a357a02d18822c547110e16eff2544
```

If the SHA-256 differs, the hard-coded offsets in `factorio_reader_proto.py` must be relocated. See [MEMORY_FEATURES.md](MEMORY_FEATURES.md).

## 2. Reader

### Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `FACTORIO_PORT` | `34199` | Factorio `--port`; used to select the process |
| `FACTORIO_INSTANCE` | `test` | Label in `/health` |
| `LISTEN_HOST` | `127.0.0.1` | Reader bind address |
| `LISTEN_PORT` | `34300` | Reader HTTP port |
| `FNM_PATH` | `/tmp/fnm.txt` | Output of `nm -C factorio` |

Run:

```bash
export FACTORIO_PORT=34197
export FACTORIO_INSTANCE=main
export LISTEN_HOST=127.0.0.1
export LISTEN_PORT=34310
export FNM_PATH=/tmp/fnm.txt
python3 reader/factorio_reader_proto.py
```

The reader selects the Factorio process by checking its command line for the exact binary suffix `/bin/x64/factorio` and the matching `--port`.

### Health check

```bash
curl http://127.0.0.1:34310/health
```

Expected shape:

```json
{"ok": true, "pid": 12345, "port": "34197", "instance": "main", "mode": "read-only"}
```

The first `/players` or `/research` scan may take several seconds on a large process. Subsequent calls use caches.

## 3. Read-Only Proxy

The proxy exposes only an allow-list of reader endpoints. It rejects anything not explicitly allowed.

`factorio_reader_proxy.py` environment:

| Variable | Default | Meaning |
|---|---|---|
| `READER_HOST` | `127.0.0.1` | Upstream reader host |
| `READER_PORT` | `34300` | Upstream reader port |
| `PROXY_LISTEN_HOST` | `127.0.0.1` | Proxy bind address |
| `PROXY_LISTEN_PORT` | `34301` | Proxy port |

Run:

```bash
export READER_HOST=127.0.0.1
export READER_PORT=34310
export PROXY_LISTEN_HOST=127.0.0.1
export PROXY_LISTEN_PORT=34311
python3 reader/factorio_reader_proxy.py
```

For browser use, point the viewer at the proxy:

```bash
export FACTORIO_READER_BASE=http://127.0.0.1:34311
```

## 4. Viewer

### Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `FACTORIO_VIEWER_PORT` | `8095` | HTTP port |
| `FACTORIO_READER_BASE` | `http://127.0.0.1:34310` | Reader or proxy base URL |
| `FACTORIO_VIEWER_ROOT` | `viewer/data` | Writable data/config directory |
| `FACTORIO_TEMPLATES_DIR` | `viewer/templates` | Directory containing `map.html`, `stats.html`, `research.html` |
| `FACTORIO_VIEWER_PASSWORD` | empty | Default viewer password; set a strong value |
| `FACTORIO_RCON_PORT` | `34198` | Factorio RCON port |
| `FACTORIO_RCON_PASSWORD` | empty | RCON password |
| `FACTORIO_RECIPES_FILE` | `<ROOT>/recipes.json` | Recipe metadata for live theory |
| `FACTORIO_TECHS_FILE` | `<ROOT>/techs.json` | Optional tech metadata |
| `FACTORIO_NOTIFY_PUSH_URL` | local qqbot endpoint | Optional notification sink |
| `FACTORIO_NOTIFY_GROUP` | empty | Optional notification group |
| `FACTORIO_LLM_URL` | local LLM endpoint | Optional alert summarization endpoint |

Start the viewer:

```bash
export FACTORIO_VIEWER_PORT=8095
export FACTORIO_READER_BASE=http://127.0.0.1:34311
export FACTORIO_VIEWER_ROOT=/var/lib/factorio-viewer
export FACTORIO_TEMPLATES_DIR="$PWD/viewer/templates"
export FACTORIO_RCON_PORT=34198
export FACTORIO_RCON_PASSWORD='change-me'
export FACTORIO_VIEWER_PASSWORD='change-me'
python3 viewer/factorio_viewer_mod.py
```

Open:

```text
http://<host>:8095/
```

### Data directory contents

The viewer can use optional legacy metadata from a previous MOD export. These files contain world-specific data and are intentionally **not** committed to this repository:

```text
<ROOT>/current.json              legacy top-level snapshot
<ROOT>/surfaces/1.json           legacy entity/terrain/stat fallback metadata
<ROOT>/recipes.json              recipe name -> {e, p, i} metadata (theory)
<ROOT>/techs.json                optional technology metadata
<ROOT>/crops/                    optional icon assets if referenced by templates
```

Core live map, entity, terrain, ore, player, research, machine, inventory, power and flow APIs do not require the legacy snapshot. Missing fields simply fall back to defaults until metadata is supplied.

### Viewer background jobs

The viewer starts daemon threads for:

- Live history sampler (every 120 s).
- Optional watcher (every 120 s) for alerts and research auto-next.
- Research queue command processing (every 15 s).
- Low-frequency RCON snapshot sampler (every 120 s).

All jobs use only the Python standard library. If the optional RCON password is empty, RCON-dependent parts fail gracefully and leave legacy fallback values in place.

## 5. Effects of RCON

The following features use low-frequency read-only RCON commands when enabled:

- Item/fluid flow rates and cumulative producer/consumer counts.
- Per-prototype power input/output.
- Pollution sources/sinks.
- Evolution factor.
- Direction fallback for legacy entities in classes where the memory direction field is not trusted.
- Optional research queue writes and auto-next (actually write operations; require login/consent).

They are intentionally not part of the hard dependency of the memory reader. If RCON is unavailable, the map and memory-based statistics continue to work.

## 6. Regression Tests

Both scripts use HTTP and RCON; set environment variables before running.

Test-instance regression:

```bash
export FACTORIO_READER_BASE=http://127.0.0.1:34301
export FACTORIO_RCON_PORT=34200
export FACTORIO_RCON_PASSWORD='change-me'
python3 tests/reader_regression.py
```

Main-instance regression:

```bash
export FACTORIO_READER_BASE=http://127.0.0.1:34311
export FACTORIO_RCON_PORT=34198
export FACTORIO_RCON_PASSWORD='change-me'
python3 tests/main_test.py
```

The tests compare memory-read values with RCON Lua results. On a busy server a producing machine can cross an inventory/output boundary between the two reads; treat a single boundary mismatch as timing noise, not automatically as an offset failure.

## 7. Troubleshooting

### `test factorio process not found`

- Check that the Factorio command line has `--port <FACTORIO_PORT>`.
- Check that the executable path ends in `/bin/x64/factorio`.
- Run `ps -o pid,args -C factorio`.

### `LuaSurface vtable not found`

- `FNM_PATH` points to a symbol table for a different binary.
- The binary hash/version does not match the offsets. Relocate offsets.

### Permission denied reading `/proc/<pid>/mem`

- Run as root, or use a user that owns the Factorio process and is allowed by the kernel/ptrace policy.
- The reader opens `/proc/<pid>/mem` with `O_RDONLY`; it never opens with write flags.

### First request is slow

The reader performs one-time process scanning for `LuaPlayer`/`LuaForce` and builds the entity index lazily. Warm calls are much faster. The exact first-call time depends on the Factorio heap size.

### Viewer shows old values

- Check `/api/live` manually.
- Confirm the browser can reach the viewer and the viewer can reach the reader/proxy.
- The map page redraws on live updates; helper local data such as `recipes.json` and `techs.json` may be stale by nature.

### RCON-related fields disappear/stale

- Confirm `FACTORIO_RCON_PASSWORD` and `FACTORIO_RCON_PORT`.
- RCON is optional; these fields fall back to legacy values if RCON has never succeeded.

## 8. Stopping and Rollback

No systemd unit files are included because deployment paths/users differ. Recommended setup:

- Run reader and viewer under dedicated service accounts.
- Keep reader bound to loopback or a restricted LAN interface.
- Keep the read-only proxy in front of browser traffic.
- Back up existing web/reader files before replacing them.
- Do not disable your existing collection services until the new stack has been verified on a test instance.

## 9. Legal / Operational

Use on servers you own or are explicitly authorized to inspect. A memory reader can reveal information that is not intended for all clients and may violate competitive rules. The authors provide no warranty; see [LICENSE](../LICENSE).