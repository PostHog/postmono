# PostMono

PostMono is a generic test planner for monorepos.
[README.md](README.md) explains it and holds the rules for a change here; [REFERENCE.md](REFERENCE.md) holds every format and rule in detail.
This file only says where to read and which rules bind a change here.

## Where to read

- Why a change ran or skipped tests: the README's [Your tests ran differently than you expected](README.md#your-tests-ran-differently-than-you-expected) and [A worked example](README.md#a-worked-example), then the reference's [How a plan is made](REFERENCE.md#how-a-plan-is-made).
- A term: the reference's [Glossary](REFERENCE.md#glossary).
- A policy, evidence, facts or plan format: the reference section of that name.
- Whether something belongs in the core or in the repo that uses it: [Writing an adapter](REFERENCE.md#writing-an-adapter).
- A change to the planner itself: [Changing PostMono](README.md#changing-postmono).
- A release: [Releasing](README.md#releasing).

## Rules for a change here

- Every rule in [Changing PostMono](README.md#changing-postmono) holds. The first one is `[lint: tests/test_pick.py::test_core_names_no_repo_and_no_stage]`; the others are `[review]`.
- After `POSTMONO_UPDATE_EXPECTED=1`, read the diff of `tests/expected.json` before you commit it.

## Checks

The commands under [Changing PostMono](README.md#changing-postmono): pytest, `ruff check` and `ruff format --check`.
