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
- Which module or test file holds what, how a case is written, and how to run the model monorepo by hand: [Where things live](README.md#where-things-live) and the sections after it.
- A release: [Releasing](README.md#releasing).

## Rules for a change here

- Every rule in [Changing PostMono](README.md#changing-postmono) holds. Tests check three of them: the core names no repo (`tests/test_pick.py::test_core_names_no_repo_and_no_stage`), the safety rule (`tests/test_properties.py`) and the reviewed plans (`tests/test_pick.py::test_case_matches_reviewed_plan`). The rest are for review.
- Code that decides is a functional core and I/O stays in a thin shell, applied pragmatically: the README rule says where it applies and where it does not.
- After `POSTMONO_UPDATE_EXPECTED=1`, read the diff of `tests/expected.json` before you commit it.

## Checks

The same commands as under [Changing PostMono](README.md#changing-postmono):

```sh
uv run --group test pytest
uv run ruff check .
uv run ruff format --check .
```
