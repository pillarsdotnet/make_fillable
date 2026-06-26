# Project guidance for Claude Code

Follow the full contribution policy in [CONTRIBUTING.md](CONTRIBUTING.md). The
linting/type-checking rules below are mandatory and must be preserved across
sessions.

This repo lints with `ruff`, `mypy`, and `markdownlint` via pre-commit, with
Ruff set to `select = ["ALL"]`. When a finding appears:

- **Fix it whenever it is fixable** — add the annotation/docstring, replace the
  magic value with a named constant, rewrite the code, rename the variable, etc.
  Prefer a real fix over a suppression.
- **Only when a rule genuinely cannot or should not be satisfied**, suppress it
  with a **per-line** comment and explain why: `# noqa: <CODE>` for Ruff or
  `# type: ignore[<code>]` for mypy, plus a short note on why the rule does not
  apply there.
- **Never** add rules to Ruff's global `ignore` (except documented mutually
  incompatible rule conflicts — currently `D203` and `D213`) and **never** use
  `per-file-ignores` to hide a finding.
- Always cite the specific rule code; never use a bare `# noqa`. Remove
  suppressions once they are no longer needed.
- Run `pre-commit run --all-files` before committing; every hook must pass.
