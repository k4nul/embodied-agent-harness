# AGENTS.md

## Working agreement

- Inspect nearby code and tests before editing; preserve user changes.
- Prefer the smallest implementation that satisfies a verified requirement.
- Keep diffs surgical and match existing style.
- Use typed domain models, timezone-aware UTC datetimes, UUID identifiers, and explicit errors.
- Do not introduce generic shell/Python execution, `shell=True`, `os.system`, `eval`, or `exec`.
- Never put model/user-provided paths, environment variables, working directories, or command strings into subprocess configuration.
- Keep safety checks deterministic and local; LLM output is always untrusted input.
- Run focused tests first, then Ruff, strict mypy, and the complete test suite.
- Do not claim hardware, ROS 2, OpenAI, Docker, or firmware validation unless it actually ran.
- Use commit messages in `type(scope): subject` form and never rewrite published history without approval.
- Prefer `rtk` as the shell command wrapper; use `rtk proxy` when exact output is required.
