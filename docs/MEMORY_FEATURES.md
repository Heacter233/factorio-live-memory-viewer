# Memory Features and Relocation Guide

This document records every memory layout assumption used by the reader for the supported Factorio build and explains how to relocate it after a game update.

The reader is a **read-only** `/proc/<pid>/mem` scanner. It never calls game functions. Offsets are valid only for:

```text
Factorio 2.1.25 (build 88022, linux64 headless)
x86-64 ELF PIE
SHA-256: 63787c3e163c6cb78ba3886c2ed27c4605a357a02d18822c547110e16eff2544
```

Always verify the hash first:

```bash
sha256sum /path/to/factorio
/path/to/factorio --version
```

If either differs, do not assume any offset below is valid.

---

## 1. Binary and symbol anchors

The headless binary contains a symbol table. Generate a text symbol map:

```bash
nm -C /path/to/factorio > /tmp/fnm.txt
```

The reader uses this file to discover `vtable for ...` symbols and subtype names (for example `AssemblingMachine`, `ContainerEntity`, `AmmoTurret`). Set `FNM_PATH` to the file.

### PIE base

The reader finds the first executable mapping whose path ends in:

```text
/bin/x64/factorio
```

and uses the lowest address of that mapping as the PIE base. ELF virtual addresses from `nm` are added to this base.

### Key vtable symbols

| Symbol | File address (2.1.25/88022) | Reader constant |
|---|---:|---|
| `vtable for LuaSurface` | `0x3ff8b28` | located by name in `vt` |
| `vtable for LuaForce` | `0x3ff62c8` | `LUA_FORCE_VTOFF = 0x3ff62c8 + 16` |
| `vtable for LuaPlayer` | `0x3ff78d0` | `LUA_PLAYER_VTOFF = 0x3ff78d0 + 16` |

C++ object `vptr` points to **vtable + 0x10** (two function-pointer slots after the RTTI/offset fields). That is why the reader adds 16 when scanning for object instances.

Useful reference symbols when relocating fields:

```text
LuaEntity::luaReadDirection                                0x30191e0
LuaEntity::luaReadAmount                                   0x3019cf0
LuaEntity::luaReadElectricNetwork                          0x302dd60
LuaSurface::luaReadGlobalElectricNetworkStatistics         0x2afaf00
LuaElectricNetwork::luaReadFlowLastTick                    0x3056480
LuaTechnology::luaReadResearched                           0x2accd70
LuaForce::luaGetItemProductionStatistics                   0x2f72640
LuaForce::luaGetFluidProductionStatistics                  0x2f727a0
LuaForce::luaGetKillCountStatistics                        0x2f72900
LuaSurface::luaReadPollutionStatistics                     0x2afade0
```

These addresses are **not used directly** by the reader; they are anchors for a reverse engineer using `objdump -d` to recover changed struct offsets after an update.

---

## 2. Static global lists and constants

These are byte offsets from the PIE base of the main executable. They are the most build-sensitive values.

| Constant in `factorio_reader_proto.py` | Offset | Meaning |
|---|---:|---|
| `ITEM_LIST_OFF` | `0x42b0250` | Pointer to item prototype pointer array |
| `TILE_LIST_OFF` | `0x42b04f0` | Pointer to tile prototype pointer array |
| `RECIPE_LIST_OFF` | `0x42b0950` | Pointer to recipe prototype pointer array |
| `FLUID_LIST_OFF` | `0x42b0a30` | Pointer to fluid prototype pointer array |
| `TECH_LIST_OFF` | `0x42b0db0` | Pointer to technology prototype pointer array |
| `GLOBAL_PTR_OFF` | `0x42a76c0` | Global runtime pointer used to reach some shared state |
| `SPEED_CONST_OFF` | `0x1011958` | Speed conversion double for machine status |

### Relocating them

1. Use `nm -C` / Ghidra / IDA on the new binary to find references to prototype arrays or the functions that index them.
2. Validate a candidate pointer by reading it and checking that the first entries are plausible prototype pointers whose name fields decode to expected names (`iron-plate`, `transport-belt`, `wood`, etc.).
3. For `SPEED_CONST_OFF`, find the floating-point constant used by the crafting-speed formula; the reader uses it as `speed = (crafting_speed_raw / speed_const + 1) * base_speed * quality_multiplier`.
4. Put the new offsets in `factorio_reader_proto.py` and rerun a small endpoint check (`/index`, `/ores`, `/research`).

---

## 3. Surface / Map / Chunk / Entity index

The reader builds the entity list without Lua by walking surface chunk storage.

### Anchors

```text
LuaSurface object + 0x18            -> Map pointer
Map + 0x2a0                          -> Surface* vector begin
Map + 0x2a8                          -> Surface* vector end
Surface + 0x18                       -> chunk row table pointer
Surface + 0x20                       -> min chunk X (signed int32)
Surface + 0x24                       -> max chunk X (signed int32)
Map + 0x8c                           -> current entity count (used for index refresh debounce)
```

The reader finds LuaSurface instances by scanning writable memory for `base + (LuaSurface vtable address)`, then validating `LuaSurface+0x18 -> Map`, `Map+0x2a0/+0x2a8`, and `Surface+0x18`.

### Chunk rows

```text
row table record (16 bytes):
  +0x00  uint64  pointer to chunk-pointer array
  +0x08  int32   min chunk Y
  +0x0c  int32   max chunk Y

chunk pointer array:
  uint64 chunk pointers for Y = minY .. maxY
```

Each valid `Chunk*` contains:

```text
Chunk + 0x20  .. + 0xc20   32 x 32 x 3 bytes tile data
Chunk + 0xc20 .. + 0x1420  32 entity-list heads (8 bytes each)
```

For each entity-list head, the reader walks `node`:

```text
node + 0x08   next node pointer
node + 0x20   Entity* pointer
```

Safety guards in code:

- `send - svec` must be 1..0x100 pointers.
- `maxY - minY` ≤ 4096 chunks.
- Entity list scan has a visited set per node chain.
- Index refresh is debounced for 3 seconds and checks `Map+0x8c`.

### Relocation checklist

- Validate `Surface+0x18` row table by comparing visible chunk coordinates with an RCON `game.surfaces[i].get_chunk_table()` or known map bounds.
- Validate tile decode by comparing `/tile` with a known tile coordinate / landfill.
- Validate entity index by comparing `/entities?class=AssemblingMachine` count against RCON `find_entities_filtered`.

---

## 4. Entity fields

All offsets below are relative to the `Entity*` returned from the chunk list.

| Offset | Type | Meaning | Used for |
|---:|---|---|---|
| `+0x48` | `uint64` | EntityPrototype* | prototype name | 
| `+0x50` | `int32 x2` | Map position × 256 | x/y |
| `+0x6e` | `uint16` | entity flags | base status (e.g. disabled/deconstruction bits) |
| `+0x80` | `int32` | ResourceEntity amount | ore amount |
| `+0xa0` | `uint64` | unit number | entity identity |
| `+0x128` | `uint8` | direction byte | **only** TransportBelt / UndergroundBelt / Splitter / Loader |
| `+0x130` | `uint64` | ElectricSubNetwork* (for ElectricPole) | power networks |
| `+0x2a8` | `uint64` | turret ammo inventory pointer | AmmoTurret / Turret |
| `+0xe8` | `uint64` | ContainerEntity / LogisticContainer inventory pointer | container inventory |
| `+0x148` | inventory | AssemblingMachine/Furnace input inventory | machine input |
| `+0x170` | inventory | AssemblingMachine/Furnace output inventory | machine output |
| `+0x198` | inventory | AssemblingMachine/Furnace modules inventory | inventory summary |
| `+0x1c8` | inventory | AssemblingMachine/Furnace trash inventory | inventory summary |
| `+0x120` | inventory | Lab input inventory | inventory summary |
| `+0x148` | inventory | Lab modules inventory | inventory summary |
| `+0x178` | inventory | Lab trash inventory | inventory summary |
| `+0x278` | inventory | MiningDrill modules inventory | inventory summary |

### EntityPrototype / name

Entity prototype pointer is `Entity+0x48`. Names are read via prototype `+8` (pointer) and `+0x10` (length); length must be 1..127. Recipe prototype names use the same layout; technology names use a similar layout and were validated with `LuaTechnology`.

### Direction

For belt-family entities the direction byte was validated against the old export for:

```text
TransportBelt, UndergroundBelt, Splitter, Loader
```

For `Pipe` / `PipeToGround`, `+0x128` was **not** valid (it produced values such as 16, 32, 80, 112). The direction is therefore queried through the optional RCON fallback/cache, or can be relocated separately if you reverse the pipe subclass layout. The game's actual accessor is `LuaEntity::luaReadDirection`; inspect it to find the correct field for a new build/class.

### Resource amount

`ResourceEntity+0x80` is `int32` amount. This was validated by comparing ore totals with the legacy export.

### Inventory layout

Inventory object:

```text
+0x08  uint64  pointer to slot array
+0x16  uint16  slot count (effective/used slot count in observed warehouses)
```

Each slot is **24 bytes**:

```text
+0x00  uint32  count
+0x04  uint16  item prototype id
+0x06  uint8   quality
+0x07  uint8   stack limit (observed 200 for copper plate/wood/etc.)
+0x08  ... arbitrary/guard data
```

The reader caps slot count at 4096. Do not lower this back to 200: Krastorio-style warehouses have 500 slots and previously appeared empty.

Slot data is read for `inv_items` (aggregated counts) and `inv_slots` (map grid layout).

---

## 5. Force / research / technology

Force pointers are found by scanning for `LuaForce` vtable instances and then reading `LuaForce + 0x28` as `ForceData*`.

```text
ForceData + 0x20          ForceID (byte, source of force selection)
ForceData + 0x88          technology manager pointer
ForceData + 0x98          research manager pointer
ForceData + 0x780         per-surface FlowStatistics array/context
```

### Technology list

```text
ForceData+0x88 -> manager
manager+0x08    -> start of 32-byte state entries
manager+0x10    -> end of state entries
state entry     = 32 bytes; index 1..N (entry 0 unused)
  +0x00  Technology prototype pointer
  +0x1c  int32 current research level
```

A technology is counted as researched when its level > 0. The total count is derived from `(end - start) / 32 - 1` and was validated against `game.forces.player.technologies`:
- Factorio 2.1.25 build 88022: 2127 technologies.
- No direct Lua call is made by the reader for this list.

### Research manager

```text
manager+0x20  start of queue ID array
manager+0x40  end of queue ID array
queue entries are uint16 technology ids
manager+0x90  current research wrapper pointer (prototype pointer at +0)
manager+0x70  progress raw (double)
manager+0x98  research units (int64)
progress_fraction = raw / units
```

Relocation: locate `LuaTechnology::luaReadResearched` (0x2accd70 in this build) and `LuaForce::luaGetItemProductionStatistics` for adjacent ForceData layout.

---

## 6. Machine status / recipe / inventory

Relevant offsets inside AssemblingMachine/Furnace/Lab/MiningDrill entities (see `machine_status`, `lab_status`, `drill_status`):

```text
+0x28c   uint16 recipe id
+0x248   double progress
+0x21c   int32 crafting speed bonus/bits
+0x91    uint8 quality index
+0x1f0   energy source pointer (AssemblingMachine)
+0x1a0   energy source pointer (Lab)
+0x2e0   energy source pointer (MiningDrill)
+0x6e    uint16 entity flags (+0x4000 disabled bit)
+0xd0    byte flags (various status bits)
```

Recipe prototype layout:

```text
recipe prototype:
  +0x218/+0x220  item product pointer array begin/end
    item product +0x28  item ID (uint16)
    item product +0x38  amount_min (uint16)
    item product +0x3a  amount_max (uint16)
  +0x248/+0x250  fluid product array begin/end
  +0x1d0/+0x1d8  item ingredient pointer array begin/end
    ingredient +0x08 item ID (uint16)
    ingredient +0x18 amount (uint32)
  +0x38c         fluid ingredient count
  +0x200         fluid ingredient array base
  +0x278         recipe energy (double)
```

Recipe item product amount requires reading **both** `amount_min` and `amount_max`; e.g. Krastorio's `kr-greenhouse` produces wood ×50, while `kr-crusher` produces `kr-sand` 7–8. Reading only probability or only the min field produces wrong `full_output` status.

### Machine status output handling

Output-full detection is based on free capacity of the **output inventory**:
- For each output product, read free room (empty and matching slots, with prototype stack size at ItemPrototype `+0x404`);
- `full_output` when free room < max product amount.
- Do not use `have >= ecx * amount`; that produced false positives on greenhouse/crusher.

Status enum numeric mapping is in the reader handler; update it if Factorio adds new `defines.entity_status` values. The main map uses English status names; `factorio_watch` rules may map them.

### Inventory / energy

- Energy source detection reads source classes from vtables (`ElectricEnergySource`, `Burner`, etc.).
- `ElectricEnergySource+0x20`/`+0x28` are current/max energy fields used by low-power status.
- Burner remaining energy is at `+0x18`.

---

## 7. Electric network and power statistics

How the reader reaches a live electric network:

```text
ElectricPole + 0x130  -> ElectricSubNetwork*
ElectricSubNetwork + 0x38 -> ElectricNetwork*
```

Network fields used by `/power` (all doubles, verified against Lua `flow_last_tick`):

```text
+0x38  accumulator_energy
+0x40  accumulator_capacity
+0x48  primary_output
+0x50  secondary_output
+0x58  tertiary_output
+0x60  solar_output
+0x68  primary_demand
+0x70  secondary_demand
+0x78  tertiary_demand
+0x80  total_transfer
+0x88  maximum_production
+0x90  production_satisfaction
+0x98  maximum_consumption
+0xa0  consumption_satisfaction
```

These values are **energy per tick** in the engine. Multiply by 60 to obtain watts for the web UI. The reader sums over distinct networks found via ElectricPole entities and reports:

```text
actual.produced/consumed = sum(total_transfer) * 60
demand                     = sum(secondary_demand) * 60
maximum_production         = sum(maximum_production) * 60
maximum_consumption        = sum(maximum_consumption) * 60
```

The global `Surface+0x30b0` electric network pointer was null on the tested save; do not rely on it. Per-prototype power flow is currently sampled via the optional RCON `flow.statistics` path because FlowStatistics internal containers (`RunningCountsType`) are not decoded in this release.

### Relocation

Use `LuaElectricNetwork::luaReadFlowLastTick` (0x3056480) and `LuaElectricNetwork::luaReadStatistics` (0x3056420) to map field offsets. Cross-check `sum(maximum_production)*60` against the old/RCON capacity.

---

## 8. RCON-only experimental features

These are intentionally separated from memory scanning and run at low frequency:

- `get_item_production_statistics()` / `get_fluid_production_statistics()` cumulative counts and deltas.
- `surface.pollution_statistics.get_input_count/output_count`.
- `force.get_evolution_factor(surface)`.
- RCON fallback directions for `Pipe`, `Rail`, `TrainStop`, `Pump`, trains, and signals.
- Optional research queue commands / auto-next.

If these APIs change in a Factorio update, the positions are Lua API–based and do not affect the memory reader offsets. Update the Lua snippets in `viewer/factorio_viewer_mod.py` and `viewer/factorio_watch.py`.

---

## 9. Relocation Procedure for a New Factorio Build

1. **Record the build**:
   ```bash
   sha256sum factorio
   factorio --version
   ```
2. **Regenerate symbols**:
   ```bash
   nm -C factorio > fnm.txt
   ```
3. **Update vtable constants**:
   - Find `vtable for LuaSurface`, `vtable for LuaForce`, `vtable for LuaPlayer`.
   - Update `LUA_FORCE_VTOFF` and `LUA_PLAYER_VTOFF` (vtable address + 0x10).
4. **Update static globals**:
   - Relocate prototype arrays and the speed constant; verify by reading names.
5. **Verify map/chunk traversal**:
   - Check `/index` count and chunk rows; compare with RCON entity counts.
6. **Verify entity fields**:
   - Check position/unit/prototype; then inventory, resource amount, direction, turret ammo, electric pole links.
7. **Verify research and machine status**:
   - Compare `/research` names/researched count and `/status` results with Lua.
8. **Update status enum map** if `defines.entity_status` changed.
9. **Run `tests/reader_regression.py` on the test instance**, then `tests/main_test.py` using the read-only proxy.
10. **Only then** move the new offsets into production.

### Useful probe strategy

- Use `/proc/<pid>/maps` for PIE base and readable/writable ranges.
- Prefer scans in bounded chunks; never read multi-GB maps into a single Python object.
- Serialize expensive scans with a re-entrant lock; debounce index rebuilds.
- Validate every candidate offset against at least two independent sources (RCON Lua + old export, or two different entity classes).

---

## 10. Version History of Layout

| Game version | Build | Binary SHA-256 | Notes |
|---|---:|---|---|
| 2.1.25 | 88022 | `63787c3e...eff2544` | Initial supported build for this repository |

If you add support for another build, add a row and a separate constants profile rather than mixing offsets.