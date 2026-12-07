# Changelog

## Unreleased

**The plan says why it widened and what each changed file did.** Three keys are new, and plan format stays 1:
`admission.ignored` lists the changed files that play no part in the plan, `diagnostics` lists each place that added
`uncertain` or `selector_full` or converted a kind, with a fixed code, its source and the targets, and `files` says per
changed file how it got into the plan, every rule that matches it, and the targets it stands behind. A selector's entry
in the evidence summary has `present`, so a missing file no longer reads like a real `not_run`. `--explain` prints the
ignored files and one line per diagnostic. Readers must ignore keys they do not know within format 1; the reference now
says so.

**`reached` is empty when nothing started.** A link placed a changed path even when no file started the plan, so
`reached` could name units while every target was unaffected. A caller that scopes work by `reached` only reads it
for a target that runs, so no run changes.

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
