# Architecture

## Components

```text
Factorio headless process
        |
        | /proc/<pid>/mem (read-only)
        v
factorio_reader_proto.py  (HTTP, default 34300/34310)
        |
        | allow-listed HTTP GET
        v
factorio_reader_proxy.py  (HTTP, default 34301/34311)
        |
        | HTTP GET
        v
factorio_viewer_mod.py    (HTTP, default 8095)
        |
        +--> /api/live      map entities, terrain, ores, cliffs, players
        +--> /api/detail    stats, research, machines, theory, power, environment
        +--> /api/belts     on-demand visible belt contents
        +--> /api/history   pre-cutover + live samples
        +--> static pages   map.html, stats.html, research.html
```

## Reader

- Opens `/proc/<pid>/mem` `O_RDONLY`; never writes game memory.
- Detects the Factorio process by binary suffix and `--port`.
- Uses PIE base + symbol/vtable offsets for the supported build.
- Builds an entity index from Surface chunk rows and entity linked lists.
- Caches players, force, entity index and terrain results; heavy scans are serialized and read maps in 64 MiB chunks.
- Exposes JSON endpoints; no authentication because it is intended to bind loopback/LAN behind the proxy.

## Read-only proxy

The proxy allow-lists reader endpoints for public browser use. It blocks unknown paths/methods and is the recommended endpoint for the viewer's `FACTORIO_READER_BASE`.

## Viewer

The viewer is a standard-library `ThreadingHTTPServer` with:

- Map page: live canvas map, entity/terrain/ore/cliff layers, player tracking, lazy belt contents.
- Detail/stat pages: `/api/detail` merges memory data, low-frequency RCON results, live theory calculation, and legacy fallback metadata.
- Signature cache: prototype bounding boxes are cached in `prototype_bbox.json`; direction-sensitive entities use `entity_direction_cache.json`.
- Background threads:
  - history sampler: every 120 s;
  - RCON snapshot sampler: every 120 s;
  - watcher/alerts: every 120 s;
  - research command processor: every 15 s.

## Data provenance

- **Reader (memory)** is authoritative for dynamic game state.
- **RCON** is optional and low-frequency for fields not yet decoded from memory.
- **Legacy JSON snapshots** are fallback/metadata only; the public repository does not include game-world snapshots.
- **Watcher** consumes the viewer-shaped live payload; notification sinks are optional and configurable.

## Failure behavior

- Reader is read-only; if it loses the process it re-discovers it.
- RCON failure leaves fallback values intact and does not stop the viewer.
- Optional legacy files missing only downgrade metadata-driven panels; core live endpoints still work.
- Memory scan failures are bounded; whole-region reads are avoided.

## Concurrency

- Reader uses a re-entrant heavy lock for index/player/force scans and 3-second index debounce.
- Viewer caches terrain, power, stock, ores, theory and masses of live payload data; the HTTP server is threaded.
- The map uses client-side canvas caching and explicitly invalidates the offscreen canvas cache on live updates.
