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

## 0.1.0

**PostMono is a package of its own.** The planner core that lived in the PostHog monorepo under
`tools/postmono/` is now this repository, with its history. A repo installs it from a pinned commit
and runs the `postmono` command (or `python -m postmono`) instead of `tools/postmono/run.py`. The
command line, the policy, evidence, facts and plan formats and the exit codes are the same as in
that last monorepo version. It still needs Python 3.13 or newer and has no dependencies.
