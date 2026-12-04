# Changelog

## 0.1.0

**PostMono is a package of its own.** The planner core that lived in the PostHog monorepo under
`tools/postmono/` is now this repository, with its history. A repo installs it from a pinned commit
and runs the `postmono` command (or `python -m postmono`) instead of `tools/postmono/run.py`. The
command line, the policy, evidence, facts and plan formats and the exit codes are the same as in
that last monorepo version. It still needs Python 3.13 or newer and has no dependencies.
