# Security and Deployment Notes

## Read-only guarantees

- The reader only opens `/proc/<pid>/mem` with `O_RDONLY`.
- It never uses `process_vm_writev`, `/proc/<pid>/mem` write mode, ptrace writes, or game Lua functions for reading.
- Optional RCON is used only for explicitly listed low-frequency read-only statistics and for user-authorized write operations (research queue/rules), which are login-protected.

## Network exposure

- Default reader binds `127.0.0.1`.
- Use the allow-list proxy for browser traffic.
- Do **not** expose reader, proxy, or viewer directly to the public internet.
- Use LAN, VPN, firewall rules, or an authenticated reverse proxy.
- If the web UI is exposed to a LAN, set a strong `FACTORIO_VIEWER_PASSWORD` and change the default password immediately.

## Secrets

- No real credentials, group IDs, tokens, IP addresses, or personal server paths are stored in this repository.
- Set RCON and viewer passwords via environment variables or a local `.env` that is not committed.
- The repository `.gitignore` excludes local data directories and `.env`.

## File permissions

- `FACTORIO_VIEWER_ROOT` contains history/cache/configuration data and should be writable only by the viewer account.
- `recipes.json`/legacy snapshots may contain world-specific data; treat them as private files.

## Operational safety

- Test on a spare Factorio instance first.
- Keep backups before replacing production files.
- Do not leave multiple collectors writing the same state files.
- Review generated data files before sharing logs or snapshots.

## Legal

Only inspect servers and processes you own or have explicit permission to inspect. Memory inspection may violate competitive multiplayer rules or terms of service; the project provides no warranty.
