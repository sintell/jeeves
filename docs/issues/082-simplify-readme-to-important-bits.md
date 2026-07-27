# Issue 82: Simplify README to important bits

- **Type**: Documentation
- **Status**: Done
- **Priority**: Medium
- **Related issues**: Mirrors GitHub issue https://github.com/sintell/jeeves/issues/1.
- **Screenshot**: ![Running program screenshot](https://github.com/user-attachments/assets/212e755f-6098-44eb-a8ff-548e6f6fafa5)
- **Running task example**: ![Running task example](https://github.com/user-attachments/assets/0cf9f7fb-1eed-401c-bdae-4495e47ef0b4)
- **Problem**: The README is long and mixes quick-start material with detailed runtime behavior, locking, resume, artifacts, budgeting, and TUI internals. This makes it harder for new readers to quickly understand what Jeeves is, what they need installed, and how to run the common workflow.
- **What to build**: Rewrite the README into a concise beginner-friendly overview that keeps only the important bits for normal usage. Keep advanced behavior out of the main flow, either by omitting it or linking to separate documentation when the detail is still useful.
- **Action plan**: Rewrite `README.md` into short getting-started guide with project summary, intended workflow, requirements, minimal setup, common run commands, essential issue format, and contributor quality-gate commands; replace deep option/runtime/lock/resume/artifact/TUI detail with brief pointers to `./jeeves.py --help` and `docs/issues/`, then verify with `poetry run python jeeves.py --help`.
- **Results**: Rewrote `README.md` from long runtime reference into concise getting-started guide covering project purpose, intended workflow, requirements, setup, common run commands, minimal issue format, instruction-file role, and contributor quality gates. Removed exhaustive option lists and deep lock/resume/artifact/TUI internals from main flow, replacing them with short pointers to `./jeeves.py --help` and `docs/issues/`. Passed `poetry run pytest`, `poetry run ruff check .`, `poetry run mypy`, and `poetry run python jeeves.py --help`.
- **Acceptance criteria**:
  - [x] README has a short project description and clear statement of the intended workflow.
  - [x] README keeps requirements, minimal setup, and common usage examples accurate.
  - [x] README explains only the essential issue format needed to start using Jeeves.
  - [x] README keeps development and quality-gate commands that contributors need.
  - [x] Exhaustive CLI option descriptions, runtime internals, lock/resume implementation details, artifact schema details, and long TUI examples are removed from the main README or moved behind links.
  - [x] README is substantially shorter and prioritizes the common path over implementation details.
- **Non-goals**: Do not change Jeeves runtime behavior, CLI flags, issue parsing, logging, locking, TUI behavior, or tests except where documentation references require updates.
