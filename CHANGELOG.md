# Changelog

## Unreleased

- A `[shared]` file in the diff no longer stops an `[admit] joins` file from being placed, so adding a shared file
  to a diff never takes away what a joining file asks for. `[admit] joins_with_shared` is gone: a policy that still
  sets it is refused as an unknown key, so remove it before the pin bump. `[admit] joins_always` now means the same as `joins` and is gone too: move its
  globs into `joins`.
- `tests/test_properties.py` checks the safety rule on every case: with an evidence file missing, or with one more
  changed file, each stage still runs what it ran, or defers it by a row to a stage that runs it.

**Facts are bound to the head.** Facts with a `head` other than `--head` write no plan, and with `--require-stamps` facts without a `head` write none either. `full_pass` still may describe earlier heads. The plan records the facts' `head` as `inputs.facts_head`. `--stage` and `--diff-file` runs are not affected.

**Stage rows can carry an `id`.** A `[[stages.defer]]` or `[[stages.after_full_pass]]` row with `id = "name"` is `<stage>.name` in the plan and in `--explain`. Rows without one keep `<stage>.defer[<n>]` and `<stage>.after_full_pass[<n>]`. An `id` must be lowercase letters, digits, `-` or `_`, starting with a letter, and unique in its stage.

**`check --root` warns about stale globs.** It lists each policy glob that matches no tracked file, such as a path a rename left behind, on standard error. It still exits 0.

## 0.1.0

**PostMono is a package of its own.** The planner core that lived in the PostHog monorepo under
`tools/postmono/` is now this repository, with its history. A repo installs it from a pinned commit
and runs the `postmono` command (or `python -m postmono`) instead of `tools/postmono/run.py`. The
command line, the policy, evidence, facts and plan formats and the exit codes are the same as in
that last monorepo version. It still needs Python 3.13 or newer and has no dependencies.
