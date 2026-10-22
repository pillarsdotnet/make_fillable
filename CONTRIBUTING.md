# Contributing

## Development environment

See the [Development](README.md#development) section of the README for how to
install the pre-commit hooks and run them. In short:

```bash
pip install pre-commit        # or: pipx install pre-commit
pre-commit install
pre-commit run --all-files
```

## Code style & linting policy

This project runs `ruff`, `mypy`, and `markdownlint` through pre-commit (see
`.pre-commit-config.yaml`). The configuration is intentionally strict, and the
policy below governs how findings are handled. **Preserve this policy in every
future change — including automated/AI-assisted ones.**

### Ruff: everything on, suppress nothing globally

Ruff is configured with `select = ["ALL"]` in `pyproject.toml`. The **only**
permitted entries in the global `ignore` list are Ruff rules that are _mutually
incompatible_ with another enabled rule — enabling both would make the lint
impossible to pass regardless of the code. Every such entry must carry a comment
naming the conflicting rule and the choice made.

Current conflict decisions:

- `D203` is ignored so `D211` applies (no blank line before a class `docstring`).
- `D213` is ignored so `D212` applies (multi-line summary on the first line).

Do **not** add any other rule to the global `ignore`, and do **not** use
`per-file-ignores`, just to make findings disappear.

### Handling a finding

First, **fix it if it is fixable** — prefer a real fix over a suppression: add a
missing type annotation or `docstring`, replace a magic value with a named
constant, rewrite the code (e.g. a comprehension for `PERF401`), rename a
variable, and so on.

Only if a rule **genuinely cannot or should not be satisfied**, suppress it with
a **per-line control comment**, and explain _why_ in a comment:

- Ruff: `# noqa: <CODE>` on the offending line.
- `mypy`: `# type: ignore[<code>]` on the offending line.
- Add a short comment (inline or just above) giving the reason the rule does not
  apply at that spot.

Suppression examples already in `src/make_fillable/core.py`:

- `S603` / `S607` — the `pdftoppm` call is a fixed, trusted command resolved via
  `PATH` for portability, not untrusted shell input.
- `T201` — the `print` calls are intentional command-line progress output.
- `B023` — the per-page closures are defined and used entirely within one loop
  iteration, so deferred binding of the loop variables cannot occur.
- `C901` / `PLR0912` / `PLR0915` — cohesive image-analysis / PDF routines that
  read better as a single unit than split solely to satisfy a complexity limit.

### Rules of thumb

- Never suppress a finding at file or project scope to silence a single line.
- Always cite the specific rule code in a suppression; never a bare `# noqa`.
- Remove suppressions that are no longer needed — unused `# noqa` (`RUF100`) and
  unused `# type: ignore` are themselves errors.
- Run `pre-commit run --all-files` and make sure every hook passes before
  committing.
