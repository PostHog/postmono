# PostMono

PostMono decides which test suites a change to a monorepo has to run.
Running every test on every change is slow, and picking tests by hand misses things.
PostMono reads the changed files, the repo's test policy and some facts about the code, such as which module imports which.
It writes a plan: what runs now, what waits for a later stage such as the merge queue, and why.

This repository is the generic core: it names no repo and no CI system.
A repo that uses PostMono keeps its policy file and its wiring, such as how CI runs PostMono and how to force a full run, in its own adapter and docs.

This file explains PostMono to a developer who meets it in CI, and holds the rules for changing it.
[REFERENCE.md](REFERENCE.md) is the full reference: the glossary, the policy, evidence, facts and plan formats, the lanes, the edge cases, and how to write an adapter.

## Install

PostMono needs Python 3.13 or newer and has no dependencies.
It is on PyPI as `postmono`, and a repo pins a released version, for example in a dependency group of its own:

```sh
uv add --group postmono 'postmono==<version>'
uv run --only-group postmono postmono check --root .
```

To try a change that is not released yet, pin its commit instead: `uv add --group postmono git+https://github.com/PostHog/postmono --rev <commit>`.

`python -m postmono` runs the same command line.
[Writing an adapter](REFERENCE.md#writing-an-adapter) says what a repo writes around it.

## The safety rule

When PostMono does not know, it runs more.

- Missing, broken or stale evidence makes the affected tests run in full.
- A policy, facts or diff that PostMono cannot read writes no plan at all (exit 2). The CI job that calls PostMono then runs everything.

So a bug in what feeds PostMono costs CI time and does not skip tests.

## Your tests ran differently than you expected

The plan gives every unit (a directory whose tests run as one job) and every suite (shared tests that belong to no unit) a verdict, with the reasons behind it.
The reasons are obligations, and the four you meet most are these:

- `changed`: your change touched a file of this unit.
- `dependent`: this unit imports the unit you changed.
- `unit_cascade`: you changed a unit that is not isolated, so other code may use any of its files and the change can reach any test. Every unit and suite gets this reason. A change to the public files of an isolated unit gives it to the suites.
- `uncertain`: PostMono cannot tell what your change reaches, for example because some evidence is missing or no rule covers a changed file. So the test runs.

A verdict is one of these:

- `run`: the test runs now.
- `deferred`: every reason for the test waits for a later stage. Deferred work still runs in that later stage, before the change merges. A suite can also run part of itself now, the tests a test selector picked, and defer the rest.
- `skipped`: an operator switched this unit off, with a reason the plan shows.
- `unaffected`: nothing in the change asks for it.

The plan's `--explain` output names the rule and the file behind each verdict; [A worked example](#a-worked-example) shows how to read it.
The full list of obligation kinds is in [the reference](REFERENCE.md#2-obligations).

To ask about one path instead of a whole plan, run `postmono explain <path>`.
It prints, as Markdown, which merge-queue lane rule decides the path, which policy rules match it, and what each stage does with a change to that path alone, by which row.
`--steps` also prints in full each lane rule that matched the path and passed it on.
For the model monorepo of [A worked example](#a-worked-example), `postmono explain --evidence-dir <dir> apps/gamma/internal.py`, with the example's evidence in `<dir>`, prints:

```markdown
### `apps/gamma/internal.py`

**Lanes**

- the policy has no `[lanes]` table

**Tests**

- admitted by `[admit] paths`; matches `unit:gamma`
- `changed`: `gamma`
- `local`: defer to `review` by `local.defer[1]`: `gamma`
- `review`: run: `gamma`
- `gate`: run: `gamma`
- `nightly`: run by `nightly.everything`: every target
- `nightly.everything`: the stage runs every unit and every variant
```

[Explaining a path](REFERENCE.md#explaining-a-path) in the reference has the full output and its JSON form.

The repo that uses PostMono says in its own docs where the plan of a CI run is, and how to force a full run.
In PostHog, the later stage is the merge queue, and [My PR ran unexpected tests](https://github.com/PostHog/posthog/blob/master/tools/postmono-posthog/README.md#my-pr-ran-unexpected-tests) in PostHog's adapter README says where the plan of your pull request is, how to force a full run, and who owns PostMono.

## How it works

```text
changed files ─┐
policy ────────┼─> obligations per unit and suite ─> stage rows remove what can wait ─> plan
evidence ──────┘
```

1. **Diff, policy and evidence.** The policy (`postmono.toml`) says which files count as code, what the units and suites are, which evidence to read, and what each stage may defer. Evidence is files that other tools write, such as the import graph or a test selector's answer.
2. **Obligations.** Each changed file that the policy counts as code gives units and suites reasons to run.
3. **Stage rows.** The caller says which stage the run is, such as a review or a merge queue. That stage's rows remove the reasons that can wait, and name the later stage that takes them.
4. **Plan.** A target with reasons left runs, a target whose reasons all moved is deferred, and a target with no reason is unaffected.

[How a plan is made](REFERENCE.md#how-a-plan-is-made) in the reference has every step in detail.

## A worked example

This example plans against the model monorepo: an invented repo in `tests/model_monorepo/` that the tests plan against, with names that differ from any real repo's.
It has four units, `alpha`, `beta`, `gamma` and `delta`, and one suite, `core`, with the variants `fast` and `slow`.
It has the stages `local`, `review`, `gate` and `nightly`. `gate` stands for a merge queue: it has no rows, so it defers nothing and runs everything a change needs.
Its test selector is called `chooser`, and it picks one test, `shared/test_core.py`, in the `fast` variant.
The import graph says `gamma` and `delta` are isolated: other code reaches them only through their public files, `apps/gamma/api.py` and `libs/delta/api.py`.
`beta` imports `alpha` and `gamma`, and `alpha` imports `delta`.

You change `apps/alpha/api.py` and plan for the `review` stage.
Below, `review.defer[3]` stands for the whole line `review.defer[3]: the gate runs every cascade before a change lands, so a review runs the chooser's subset`, which `--explain` prints under each target that the row deferred:

```text
stage review (full_pass=false)
alpha: run
    changed: apps/alpha/api.py
beta: run
    dependent: apps/alpha/api.py
    unit_cascade: apps/alpha/api.py
    review.defer[3]
delta: deferred to gate
    unit_cascade: apps/alpha/api.py
    review.defer[3]
gamma: deferred to gate
    unit_cascade: apps/alpha/api.py
    review.defer[3]
core: run (fast 1 files; slow deferred)
    selected: shared/test_core.py
    unit_cascade: apps/alpha/api.py
    review.defer[3]
```

Line by line:

- `alpha` owns the file, so it runs (`changed`).
- `beta` imports `alpha`, so it runs (`dependent`).
- `alpha` is not isolated, so the change could reach anything, and every target gets a `unit_cascade`.
- The fourth `defer` row of the `review` stage (`review.defer[3]`, counted from 0) sends `unit_cascade` to the `gate` stage. `delta` and `gamma` have no other obligation, so they wait for the gate.
- `core` runs the selector's subset now, one file in `fast`. `slow` has no selected test, so all of it waits for the gate.

At the `gate` stage the same change runs every unit, and `core` runs both variants in full.

Two more changes show what isolation saves:

- Change `apps/gamma/internal.py` instead. `gamma` is isolated and the file is not one of its public files, so only `gamma` runs.
- Change `apps/gamma/api.py`, a public file. That is a contract change: `beta` runs as a dependent, and `core` gets a `unit_cascade` that the review stage replaces with the subset.

The safety rule in action: plan the `apps/gamma/internal.py` change with no `--evidence-dir`.
Every target then carries `uncertain: ... links evidence is unknown: no --evidence-dir given`, and everything runs.

## Stages and deferral

A stage is a point in a change's life where tests run, such as a draft, a review or a merge queue.
The job that knows the stage writes it into `facts.json`, and PostMono never guesses it.
Stages have no order of their own: each deferral names the `later` stage that takes it.

- Each stage has `defer` rows, which always apply, and `after_full_pass` rows, which apply only once a full run passed for the change.
- A row removes some obligation kinds from the units or from one suite, and sends them to its `later` stage. Its `why` is the text that `--explain` prints.
- A row can carry conditions, such as "unless a shared file changed". It then applies only when they all hold.
- A stage with `everything = true` runs every unit and every variant.

`postmono check` refuses a policy in which a deferral does not land in a stage that runs it.
The row conditions, the verdict rules and the check are in [the reference](REFERENCE.md#4-stage).

## Merge-queue lanes

`postmono lanes` answers a second question for a merge queue that runs changes in parallel: which lanes a change claims.
Two changes run side by side only when their lane sets do not overlap.
The rules sit in the policy's `[lanes]` table, and the same safety rule holds: a file no rule claims, or evidence it cannot read, claims every lane.
[Lanes](REFERENCE.md#lanes) in the reference has the table, the lane facts and `lanes.json`.

## Changing PostMono

These rules hold for every change to the core:

- **The core names no repo, CI system, merge queue or stage.** `tests/test_pick.py::test_core_names_no_repo_and_no_stage` checks the Python sources. A repo specific belongs in the repo's `postmono.toml` or in a producer.
- **The core uses the standard library only.** A repo installs it next to its own pinned tools, so a dependency could clash with the repo's pins and would slow every CI job that installs PostMono.
- **Missing or bad evidence widens the plan, and a bad policy, facts or diff writes no plan.** The caller treats a missing plan as "run everything". `tests/test_properties.py` checks every case for this: with an evidence file missing, or with one more changed file, each stage still runs what it ran, or defers it to a stage that runs it.
- **A new behavior gets a case in `tests/cases.json` with a reviewed plan in `tests/expected.json`, both keyed by the case name.** The case runs against the model monorepo. `POSTMONO_UPDATE_EXPECTED=1` rewrites the expected plans; read the diff before you commit it. A plan that now runs less needs a reason, the same as in the replay gate.
  `tests/cases.json` feeds only `pick`; lanes keep their reviewed cases in the `CASES` table of `tests/test_lanes.py`, with the expected lane sets inline.
- **A change that can move a plan runs a replay gate against a real repo's history**, and its pull request states the numbers. PostHog runs one against its recorded CI runs.
- **Every addition names the caller that acts on its answer and the decision it replaces.** Evidence production, architecture enforcement, scheduling and outcome scoring stay with their owners.

Run the tests:

```sh
uv run --group test pytest
uv run ruff check .
uv run ruff format --check .
```

CI runs the same checks on every pull request and on `main`.

## Releasing

- A release is one commit, `chore(release): set the version to <version>`, that sets the version in `pyproject.toml` and `uv.lock` and adds a `## <version>` section on top of `CHANGELOG.md`.
- The section has one entry per change a repo notices: a bold lead line, then a short paragraph on what changed, why, and any policy key, flag or format a repo must act on.
- The owner tags that commit `v<version>` and pushes the tag. The push runs `.github/workflows/release.yml`, which:
  - refuses a tag that is not `v<major>.<minor>.<patch>`, whose version differs from `pyproject.toml`, or that has no `## <version>` section in `CHANGELOG.md`;
  - runs the tests, then builds the sdist and the wheel from the tagged commit;
  - publishes them to PyPI through trusted publishing, in the `release` environment, with build attestations;
  - creates the GitHub release, with that `CHANGELOG.md` section as its notes.
- The workflow's manual trigger releases a tag that already exists, such as one pushed before the workflow was on `main`. It takes the tag name.
- A repo then pins the published version.
