# Issue 112: Restructure jeeves_core into nested domain packages

- **Type**: Architecture
- **Status**: Open
- **Priority**: Next
- **Problem**: `jeeves_core/` is mostly flat, so unrelated modules sit together at one package level and the current structure hides domain boundaries. This makes the codebase harder to scan, encourages cross-domain imports, and leaves large modules without a clear place to split into.
- **What to build**: Introduce a nested package layout for `cli`, `execution`, `issues`, `providers`, `ui`, `persistence`, and `core`. Move files into their new domain folders as direct final destinations instead of adding compatibility shims.
- **Nuances**: Do not preserve old import paths. Keep `jeeves_core/__init__.py` minimal instead of using it as a broad re-export surface. Prefer moving existing files first with minimal behavior changes before doing deeper internal splits. Avoid creating generic dumping-ground modules.
- **Action plan**: Move flat `jeeves_core` modules into final `cli`, `execution`, `issues`, `providers`, `ui`, `persistence`, and `core` packages, including moving `agent` under `execution`; update entrypoints, tests, and docs to new imports without compatibility shims; keep behavior unchanged while filesystem layout moves; run `poetry run pytest`, `poetry run ruff check .`, and `poetry run mypy`.
- **Results**: Moved flat `jeeves_core` modules into nested `cli`, `execution`, `issues`, `providers`, `ui`, `persistence`, and `core` packages, including relocating `agent` under `execution`. Updated repository imports, entrypoints, and README references to final package paths with no compatibility shims, reduced `jeeves_core/__init__.py` to a minimal package marker, and added package `__init__.py` files for the new domains. Passed `poetry run pytest`, `poetry run ruff check .`, and `poetry run mypy`.
- **Acceptance criteria**:
  - [x] `jeeves_core/` uses nested domain packages instead of keeping most modules at one flat level.
  - [x] The package layout includes `cli`, `execution`, `issues`, `providers`, `ui`, `persistence`, and `core`.
  - [x] Old import-path compatibility layers are not added.
  - [x] `jeeves_core/__init__.py` is reduced to a minimal, deliberate surface.
  - [x] Imports are updated to the final package paths across the repository.
  - [x] `poetry run pytest` passes.
  - [x] `poetry run ruff check .` passes.
  - [x] `poetry run mypy` passes.
- **Non-goals**: Do not fully decompose the large modules in this issue. Do not change user-facing CLI behavior.
