# PostMono

PostMono works out what a change to a monorepo affects: which tests to run (`pick`), which merge-queue lanes it claims (`lanes`), and whether the hand-written path filters in CI still match the code (`gates`).
Each fact should be held once: read from the code where the code has it, stated in the policy where it is a decision.
[README.md](README.md) explains it and holds the rules for a change here; [REFERENCE.md](REFERENCE.md) holds every format and rule in detail.
This file only says where to read, where a change belongs and which rules bind it.

## Where to read

- Why a change ran or skipped tests: the README's [Your tests ran differently than you expected](README.md#your-tests-ran-differently-than-you-expected) and [A worked example](README.md#a-worked-example), then the reference's [How a plan is made](REFERENCE.md#how-a-plan-is-made).
- A `postmono gates` finding or the `[gates]` table: the reference's [Path gates](REFERENCE.md#path-gates).
- Whether a PostMono upgrade moves a repo's plans: the reference's [Comparing engines](REFERENCE.md#comparing-engines).
- A term: the reference's [Glossary](REFERENCE.md#glossary).
- A policy, evidence, facts or plan format: the reference section of that name.
- A change to PostMono itself: [Changing PostMono](README.md#changing-postmono).
- Which module or test file holds what, how a case is written, and how to run the model monorepo by hand: [Where things live](README.md#where-things-live) and the sections after it.
- A release: [Releasing](README.md#releasing).

## Where a change belongs

PostMono is generic, and a repo that uses it keeps its own parts in its own tree. Decide in this order:

1. The code already states the fact: read it. Do not add a policy key that repeats it.
2. Many repos share the format, such as workflow triggers, paths-filter steps or `Cargo.toml`: the reader goes here. What differs between repos becomes a key in `postmono.toml`.
3. Only one repo has the source: the reader goes in that repo's adapter. See [Writing an adapter](REFERENCE.md#writing-an-adapter).
4. It needs application code parsed, such as an import graph: neither. A tool the repo runs writes it as [evidence](REFERENCE.md#evidence).
5. No file states it: it is a decision, and goes in the repo's `postmono.toml`.

An adapter that copies something PostMono does is a sign that the code belongs here.

## Rules for a change here

Every rule in [Changing PostMono](README.md#changing-postmono) holds. Tests check these:

- PostMono names no repo, CI system or stage: `tests/test_pick.py::test_core_names_no_repo_and_no_stage`.
- The safety rule, that missing evidence runs more: `tests/test_properties.py`.
- The reviewed plans: `tests/test_pick.py::test_case_matches_reviewed_plan`. After `POSTMONO_UPDATE_EXPECTED=1`, read the diff of `tests/expected.json` before you commit it.

The rest are for review. Two that are easy to miss:

- Code that decides is a functional core and I/O stays in a thin shell, applied pragmatically: the README rule says where it applies and where it does not.
- A new policy key, command or helper names the caller that acts on its answer.

**Proposed, until the maintainers accept them.** The code already follows them. Do not widen them:

- `postmono/pathgates/` may name the CI system whose files it reads, and still names no repo.
- PyYAML is the one dependency, as the optional `gates` extra, loaded only when `postmono gates` runs. Everything else uses the standard library only.
- The planner does not import `postmono/pathgates/`. `tests/test_pick.py::test_planner_never_imports_the_path_gates` checks it, and exempts only `cli.py`, which runs the command.

## Checks

The same commands as under [Changing PostMono](README.md#changing-postmono):

```sh
uv run --group test pytest
uv run ruff check .
uv run ruff format --check .
```
