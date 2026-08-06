# Issue 119: Finish readability pass and enforce module size targets

- **Type**: Refactor
- **Status**: Open
- **Blocked by**: Issue 115, Issue 116, Issue 117, Issue 118
- **Problem**: After the package moves and major splits, the codebase will still need a final readability pass to clean import direction, remove residual misplaced helpers, and bring remaining oversized files closer to the target module size.
- **What to build**: Perform a final structure cleanup so the new package layout reads cleanly, module responsibilities are obvious, and remaining files are near the 250-300 line target where that does not harm cohesion.
- **Nuances**: Treat line count as a heuristic, not a hard rule. Prefer a cohesive 350-line orchestrator over three artificial files. Focus on readability, import direction, and naming first; size is secondary to module clarity. Remove dead exports and stale re-export patterns left behind by the earlier moves.
- **Action plan**: Replace internal `jeeves_core.issues.tracker` and `jeeves_core.issues.markdown` shim imports with direct module imports, keep those compatibility modules explicit and minimal, extract shared iteration support helpers out of `jeeves_core.execution.iteration`, and run `poetry run pytest`, `poetry run ruff check .`, and `poetry run mypy`.
- **Results**: Repointed internal issue-domain imports at direct submodules instead of the legacy tracker/markdown shims, converted the compatibility shims to explicit named re-exports, extracted shared iteration helper logic into `jeeves_core.execution.iteration_support`, and verified the refactor with `poetry run pytest`, `poetry run ruff check .`, and `poetry run mypy`.
- **Acceptance criteria**:
  - [ ] Remaining oversized files are split further when clear cohesive boundaries exist.
  - [ ] Files that stay above the target size are limited to orchestrators or similarly justified modules.
  - [ ] Import direction is readable and avoids new cross-domain tangles.
  - [ ] `__init__.py` files are minimal and do not recreate a flat re-export surface.
  - [ ] The final package tree is nested and avoids dumping many unrelated files into one root module folder.
  - [ ] `poetry run pytest` passes.
  - [ ] `poetry run ruff check .` passes.
  - [ ] `poetry run mypy` passes.
- **Non-goals**: Do not add new features. Do not preserve historical module names just for continuity.
