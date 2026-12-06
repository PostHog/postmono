# Changelog

## Unreleased

**Merge-queue lanes.** `postmono lanes` writes `lanes.json`, the merge-queue lanes a change claims, from a new
`[lanes]` table in the policy file and a set of lane fact files. Two changes may run in parallel only when their
lane sets do not overlap. A file no rule claims, and unknown evidence, claim every lane. The lanes read the
graph from the same format 2 `watched` answer that `pick` reads. `postmono check` now reads `[lanes]` too, and
`lanes` and `check` take `--model`. A policy without a `[lanes]` table is unaffected. See
[Lanes](REFERENCE.md#lanes).

**Bad or unstamped lane evidence widens.** A `lane_map` with an empty lane set, a lane outside the partition, or an
owned file without its owner lane reads as unknown, so every partition file claims every partition lane.
`postmono lanes --require-stamps` reads a fact without a head stamp, or a `reached` or `crates_affected` fact
without a base stamp, as unknown, as `pick --require-stamps` does. It needs `--head` and `--base`, resolves both,
and exits 2 when `--root` has not checked out `--head`.

**A lane the universe leaves out is refused.** `postmono check` and `postmono lanes` refuse a `backend_lane` or
`frontend_lane` that is not a family prefix over the units followed by `{unit}`, a `[lanes.partition]` lane that
is no target, an owner lane outside the partition lanes, a `[lanes.crates] family` that is no family over the
crate inventory, and an `only_inert` that is no target. A change that claims every lane would not overlap
such a lane, so the two could merge together untested.

**`lanes --files` reads paths as written.** A path is no longer trimmed, git's quoting is decoded, and a path
that is no relative repo path (`./a`, `web/../ci/x`, `/a`) or holds a control character exits 2, as a `pick`
diff file does.

## 0.1.0

**PostMono is a package of its own.** The planner core that lived in the PostHog monorepo under
`tools/postmono/` is now this repository, with its history. A repo installs it from a pinned commit
and runs the `postmono` command (or `python -m postmono`) instead of `tools/postmono/run.py`. The
command line, the policy, evidence, facts and plan formats and the exit codes are the same as in
that last monorepo version. It still needs Python 3.13 or newer and has no dependencies.
