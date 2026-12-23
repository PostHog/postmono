# PostMono

PostMono is the one place in a monorepo that knows which code affects which CI job.

It reads that from the code, adds the few decisions only you can make, and answers every part of CI from the same facts: which tests a change runs, which merge-queue lanes it claims, and which paths start a job.
It replaces the test selection scripts that people keep by hand, and checks the path lists they still write, one per job, which go stale when code moves.

## The problem

A monorepo's CI says "this code affects that job" in many places: the `paths` of a workflow trigger, the outputs of a paths-filter step, a test selection script, the rules of a merge queue.
People write these lists by hand, and nothing updates them when code moves.
A filter that names an old path stops starting its job, with no error.

Most of these facts are already in the code: in its imports, its `Cargo.toml` files, its workspace and package files.
PostMono holds each fact once. It comes from the code where the code has it, and from one policy file, `postmono.toml`, where it is a decision.

## What it answers

| Question                                                   | Command                                                             |
| ---------------------------------------------------------- | ------------------------------------------------------------------- |
| Which tests does this change need now, and which can wait? | [`postmono pick`](#how-it-picks-tests)                              |
| Which changes can the merge queue test side by side?       | [`postmono lanes`](#merge-queue-lanes)                              |
| Do the path filters in CI still match the code they gate?  | [`postmono gates`](#ci-path-gates)                                  |
| Which rules decide what happens to this file?              | [`postmono explain`](#your-tests-ran-differently-than-you-expected) |
| Does a new PostMono version still plan the same?           | [`postmono compare`](REFERENCE.md#comparing-engines)                |

## Quick start

PostMono needs Python 3.13 or newer. This example repo has two Rust crates, and `app` depends on `util`.
Its CI workflow starts for two paths:

```yaml
on:
  pull_request:
    paths:
      - "crates/app/**"
      - "src/billing/**"
```

To check these filters, `postmono.toml` needs one empty table:

```toml
[gates]
```

Run the check:

```console
$ uvx postmono gates --root .
.github/workflows/rust.yml: on.pull_request.paths: 'src/billing/**' anchors on 'src/billing', which is no tracked path; repoint it to where the code moved, or delete it
.github/workflows/rust.yml: on.pull_request.paths: covers crates/app but not its dependency crates/util (crates/app -> crates/util via Cargo.toml); add 'crates/util/**' or a broader glob
postmono gates: 2 findings (dead_globs 1, crate_closure 1)
```

Both are real gaps: `src/billing` moved, and a change to `util` does not start the tests of `app`.

To pick tests too, add what counts as code, what the units are, and one stage:

```toml
[admit]
paths = ["crates/**"]

[units]
glob = "crates/*"

[[stages]]
name = "ci"
```

`pick` reads a diff and writes the plan:

```console
$ printf 'M\tcrates/util/src/lib.rs\n' > /tmp/diff.txt
$ uvx postmono pick --root . --diff-file /tmp/diff.txt --stage ci --out /tmp/plan.json --explain
stage ci (full_pass=false)
widened by graph_unusable (graph): adds uncertain for every target
app: run
    uncertain: crates/util/src/lib.rs
util: run
    changed: crates/util/src/lib.rs
    uncertain: crates/util/src/lib.rs
```

Nothing has told PostMono yet which unit imports which, so it runs both.
With an import graph as evidence, it can leave out the units the change does not reach.

## Install

PostMono is on PyPI as `postmono`. A repo pins a released version, for example in a dependency group of its own:

```sh
uv add --group postmono 'postmono==<version>'
uv run --only-group postmono postmono gates --root .
```

PostMono installs one other package, PyYAML, which `postmono gates` reads CI files with.
To try a change that is not released yet, pin its commit instead: `uv add --group postmono git+https://github.com/PostHog/postmono --rev <commit>`.

`python -m postmono` runs the same command line.

## The safety rule

When PostMono does not know, it runs more.

- Missing, broken or stale evidence makes the affected tests run in full, and claims more merge-queue lanes.
- A policy, facts or diff that PostMono cannot read writes no plan at all (exit 2). The CI job that calls PostMono then runs everything.
- `gates` exits 2 for a CI file or manifest it cannot read, so a gate it could not check does not pass.

So missing input costs CI time and does not skip tests.
The facts must still be true: evidence that is complete and wrong, or a policy row that defers too much, can leave out a test.

## Where the facts come from

PostMono is generic, and this repository names no repo that uses it. A fact reaches it in one of four ways:

1. **PostMono reads it.** Formats that many repos share have a reader here: workflows and composite actions in GitHub Actions syntax (as GitHub Actions and Depot CI run it), paths-filter steps (`dorny/paths-filter` and copies of it), Cargo manifests, the local packages a uv project installs, and TOML, JSON or YAML files of globs.
2. **The policy states it.** `postmono.toml` holds the decisions, such as what may wait for the merge queue, and where this repo keeps its files.
3. **Another tool writes it, as evidence.** PostMono does not parse application code. An import graph or a test selector's answer is a file that your own tool writes in a [documented format](REFERENCE.md#evidence).
4. **An adapter reads it.** Where a source is one repo's own, that repo keeps a small reader for it, beside the wiring that calls PostMono in CI. [Writing an adapter](REFERENCE.md#writing-an-adapter) says what goes there.

A fact the code already states should not be a policy entry too, because the copy goes stale.

## When not to use it

- **Your whole test suite is quick.** A policy is something to maintain. Running everything is simpler.
- **You have no import graph or test selector, and want fewer tests.** Without evidence, most changes run everything. `gates` is still useful.
- **Your CI does not run GitHub Actions syntax, and you want `gates`.** It reads the workflows of GitHub Actions and Depot CI only. `pick` and `lanes` work with any CI.
- **You want something that runs tests.** PostMono writes a plan. Your CI schedules and runs it.

## What is still to come

The commands work as this page describes them. These parts are not there yet:

- **Generated path filters.** You still write the filters in your CI files. `gates` checks them against the code and says which to fix. The plan is to generate them from the same facts, so there is nothing left to check.
- **Gates that follow more than Cargo.** `gates` follows the dependencies between local Rust crates only, so it does not report a gate that misses a local Python or JavaScript package. An adapter can already read a uv project's local packages with [`UvSources`](REFERENCE.md#helpers-for-an-adapter), for example to build its policy. JavaScript workspaces have no reader yet.
- **A stable policy format.** It can change in a minor release before 1.0. [CHANGELOG.md](CHANGELOG.md) says what to change.

[REFERENCE.md](REFERENCE.md) has every format, rule and edge case, and a glossary.

## Your tests ran differently than you expected

The plan gives every unit (a directory whose tests run as one job) and every suite (shared tests that belong to no unit) a verdict, with the reasons behind it.
The reasons are obligations, and the four you meet most are these:

- `changed`: your change touched a file of this unit.
- `dependent`: this unit imports the unit you changed, as the import graph or an `[[imports]]` row of the policy says. A data file that a unit builds in, an `[[inputs]]` path with `contract = true`, counts here as a change to that unit.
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

## How it picks tests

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
- A stage can also have `after_pass` rows. Each applies only to a target whose tests the facts say already passed on this head.
- A row removes some obligation kinds from the units or from one suite, and sends them to its `later` stage. Its `why` is the text that `--explain` prints.
- A row can carry conditions, such as "unless a shared file changed". It then applies only when they all hold.
- A stage with `everything = true` runs every unit and every variant.

`postmono check` refuses a policy in which a deferral does not land in a stage that runs it.
With `--root`, it also reports what the policy still names after files moved: a glob that matches no tracked file, and a lane row that the rows above it shadow. `[check] blocking` makes those findings fail it; see [Checking the policy](REFERENCE.md#checking-the-policy).
The row conditions, the verdict rules and the check are in [the reference](REFERENCE.md#4-stage).

## Merge-queue lanes

`postmono lanes` answers a second question for a merge queue that runs changes in parallel: which lanes a change claims.
Two changes run side by side only when their lane sets do not overlap.
The rules sit in the policy's `[lanes]` table, and the same safety rule holds: a file no rule claims, or evidence it cannot read, claims every lane.
[Lanes](REFERENCE.md#lanes) in the reference has the table, the lane facts and `lanes.json`.

## CI path gates

A path gate is a path list that decides whether a CI job starts: the `paths` of a workflow trigger, or an output of a paths-filter step.
`postmono gates` reads workflows and composite actions in GitHub Actions syntax, as GitHub Actions and Depot CI run it, from `.github/` and `.depot/`, and checks their gates against the files git tracks:

- `dead_globs`: a glob points at a path that no longer exists. This covers the CI files, the sparse sets of their checkout steps, the policy itself, and other files of globs that the policy names.
- `crate_closure`: a gate names a Cargo crate and misses a local crate it depends on.
- `filter_coverage`: a paths-filter output misses a file that the policy says it has to start for.
- `sparse_anchors`: a sparse set entry such as `proto/`, with no leading or middle slash, also checks out every `proto/` directory below the root.
- `sparse_coverage`: a job named in the policy checks out a file whose change does not start the job. `postmono gates --sparse <workflow>:<job>` suggests a sparse set that matches the job's gate.

The policy's `[gates]` table says which files to read, which actions are copies of paths-filter and how each combines its entries, and which checks run.
A repo that wants only these checks needs no other table.

The command exits 1 on a finding. If `[gates] blocking` names some checks, only their findings do so and the others warn. `--warn-only` exits 0 for all of them. So a repo can clear its findings before a check blocks.
[Path gates](REFERENCE.md#path-gates) in the reference has the checks and the table.

## Changing PostMono

These rules hold for every change here.

- **A reader belongs here when many repos share the format, and in an adapter when one repo owns it.** What differs between two repos that share a format is a policy key here, such as how a copy of paths-filter combines its entries. It is never a branch on a repo's layout. When an adapter has to copy something PostMono already does, move it here.
- **PostMono names no repo, CI system, merge queue or stage.** `tests/test_pick.py::test_core_names_no_repo_and_no_stage` checks the Python sources. A repo specific belongs in the repo's `postmono.toml`, its adapter or a producer.
  The path gates name the formats they read, such as Cargo, and so `postmono/pathgates/` may name the CI systems whose workflows they read: GitHub Actions and Depot CI. `postmono/readers/workflows.py`, which reads the same files as text, may too. Neither names a repo.
- **PyYAML is the one dependency, and only the path gates use it.** A repo installs PostMono next to its own pinned tools, so each dependency could clash with the repo's pins and slows every CI job that installs PostMono. `postmono gates` needs PyYAML to read YAML CI files. The planner modules import no third-party package.
- **The planner does not import `postmono/pathgates/`.** Neither `pick`, `lanes` nor `explain` may depend on how a CI system spells its files. Only `cli.py` names the package, to run `gates`. `tests/test_pick.py::test_planner_never_imports_the_path_gates` checks both, and that the planner modules load no PyYAML.
- **Code that decides is a functional core, and I/O stays in a thin shell.** The core decides: it plans, selects lanes, and parses the policy, evidence, facts and diffs. It takes values and returns values, with no git, disk, subprocess, network or environment access. The shell reads, calls the core, and writes. Tests call the core directly over many cases, such as property tests or differential runs against an oracle, and give the shell a few wiring tests. A core that plans in memory keeps the suite fast enough to check far more cases than a run that sets up a repo on disk. Apply it pragmatically:
  - It is for logic that decides something and needs checking against many cases. Thin glue, one-shot scripts and code that only moves bytes stay as they are.
  - A function that takes data and returns data is enough. Add no abstraction layer only to make code pure, and keep the shell boring.
  - New logic lands as a core and a shell from its first commit. Existing code moves when someone works on it and its test cost shows, with no sweeping rewrite.
  - A move to a core and a shell must not change behavior. Gate it with a parity check: `tests/expected.json` stays byte-identical, or a differential run against the old path finds no difference.
- **Missing or bad evidence widens the plan, and a bad policy, facts or diff writes no plan.** The caller treats a missing plan as "run everything". `tests/test_properties.py` checks every case for this: with an evidence file missing, or with one more changed file, each stage still runs what it ran, or defers it to a stage that runs it.
- **A new behavior gets a case in `tests/cases.json` with a reviewed plan in `tests/expected.json`, both keyed by the case name.** The case runs against the model monorepo. `POSTMONO_UPDATE_EXPECTED=1` rewrites the expected plans; read the diff before you commit it. A plan that now runs less needs a reason, the same as in the replay gate.
  `tests/cases.json` feeds only `pick`; lanes keep their reviewed cases in the `CASES` table of `tests/test_lanes.py`, with the expected lane sets inline.
- **A change that can move a plan runs a replay gate against a real repo's history**, and its pull request states the numbers. PostHog runs one against its recorded CI runs.
- **Every addition names the caller that acts on its answer and the decision it replaces.** Parsing application code, evidence production, architecture enforcement, scheduling and outcome scoring stay with their owners.

Run the tests:

```sh
uv run --group test pytest
uv run ruff check .
uv run ruff format --check .
```

CI runs the same checks on every pull request and on `main`.

### Where things live

The code, in `postmono/`:

- `cli.py`: the command line, and the text and Markdown renderers. `--explain` renders the written `plan.json` and recomputes nothing, so a wrong line there is either a renderer bug or a wrong plan.
- `config.py`: reads the policy file, and `postmono check`.
- `inputs.py`: reads the diff, the facts, the units on disk and the evidence, and turns them into values.
- `planner.py`: the plan itself: obligations, trust in evidence, stage rows and diagnostics.
- `explain.py`: `postmono explain`, which rules decide a path.
- `lanes.py`, `lanes_model.py`, `lane_facts.py`: `postmono lanes`, with the lane engine, the `[lanes]` table and the lane facts.
- `compare.py`: `postmono compare`, which plans recent commits with two engines and reports the plans that differ.
- `stale.py`: the findings of `postmono check --root`, with the `[check]` table: globs that match no tracked file, and shadowed lane rows.
- `globs.py`, `paths.py`, `tracked.py`: glob matching, repo path checks, and the files and directories git tracks.
- `adapters.py`: the checks and readers an adapter calls, so its answers match the core's.
- `readers/`: the readers of formats many repos share that an adapter builds its policy from, one module per format family: the checkout, Python literals, pytest, the unit tree, Cargo, CI workflows as text and pnpm.
- `evidence/`: what an evidence producer shares: the stamp envelope, the lane fact writer and the links answer.
- `pathgates/`: `postmono gates`, with the `[gates]` table (`settings.py`), the CI file readers, the checks (`checks.py`) and the command shell (`command.py`).

The tests, in `tests/`:

- `model_monorepo/`: the invented repo every case plans against. Its evidence is not on disk: it is `DEFAULT_EVIDENCE` in `test_pick.py`.
- `cases.json` and `expected.json`: the reviewed `pick` plans, keyed by case name. `test_pick.py` runs them and also holds the command line tests, the policy refusals (the table of `test_config_check_refuses_unsound_policy`), bad input (`test_bad_input_writes_no_plan`) and the lint of the first rule.
- `test_properties.py`: the safety rule, over every case.
- `test_lanes.py`: `postmono lanes`, with its reviewed `CASES` table.
- `test_explain.py`: `postmono explain`.
- `test_stale.py`: the findings of `postmono check --root` and the `[check]` table.
- `test_compare.py`: `postmono compare`.
- `test_pathgates.py`: the glob dialects, the gate readers and each check alone.
- `test_gates.py`: the `[gates]` table, the checks together, and `postmono gates` on a small repo on disk.
- `test_readers.py`: each reader of `postmono/readers/` on small repos on disk.
- `test_evidence.py`: the stamp envelope, the lane fact writer and the links answer.

### A case in tests/cases.json

A case has a `diff` (lines of `git diff --name-status`) and either a `stage` or full `facts`.
`evidence` names only the files that differ from `DEFAULT_EVIDENCE`, and `null` removes one.
`policy_edits` is a list of `[old, new]` text replacements applied to a copy of the model policy.
Use it instead of editing `tests/model_monorepo/postmono.toml`: the plan records the policy's digest, so an edit there changes every reviewed plan.
`plan` names a `[plans.<id>]` table to plan with, which the case's `policy_edits` add; the invariant and property tests then run at that plan's stages.

### Running the model monorepo by hand

The worked example above runs like this, from the repo root:

```sh
mkdir -p /tmp/postmono-model/evidence
uv run python -c "
import json, sys
sys.path.insert(0, 'tests')
from test_pick import DEFAULT_EVIDENCE
for name, content in DEFAULT_EVIDENCE.items():
    open(f'/tmp/postmono-model/evidence/{name}', 'w').write(json.dumps(content))
"
printf 'M\tapps/alpha/api.py\n' > /tmp/postmono-model/diff.txt
uv run postmono pick --root tests/model_monorepo --diff-file /tmp/postmono-model/diff.txt \
  --evidence-dir /tmp/postmono-model/evidence --stage review --out /tmp/postmono-model/plan.json --explain
```

The evidence must sit outside `--root`, which is why it goes to a temporary directory.
`postmono check --root tests/model_monorepo` warns that some globs match no tracked file. That is expected: the cases name files that the model repo does not hold.

### Adding a policy key

Look for an existing key of the same kind and follow it everywhere it goes. For a stage row condition, `rg -n unless_models postmono tests REFERENCE.md` lists the parser, the row, the row context, the plan's `decisions` and the docs.
`ConfigChecker` builds its own row context to check later stages, and is the place most easily missed.

## Releasing

- A release is one commit, `chore(release): set the version to <version>`, that sets the version in `pyproject.toml` and `uv.lock` and adds a `## <version>` section on top of `CHANGELOG.md`.
- The section has one entry per change a repo notices: a bold lead line, then a short paragraph on what changed, why, and any policy key, flag or format a repo must act on.
- The owner tags that commit `v<version>` and pushes the tag. The push runs `.github/workflows/release.yml`, which:
  - refuses a tag that is not `v<major>.<minor>.<patch>`, whose version differs from `pyproject.toml`, or that has no `## <version>` section in `CHANGELOG.md`;
  - runs the tests, then builds the sdist and the wheel from the tagged commit;
  - waits for an approval in Slack, in `#approvals-devex`;
  - publishes them to PyPI through trusted publishing, in the `release` environment, with build attestations;
  - creates the GitHub release, with that `CHANGELOG.md` section as its notes.
- The workflow's manual trigger releases a tag that already exists, such as one pushed before the workflow was on `main`. It takes the tag name. Start it from that same tag, not from `main`.
- A repo then pins the published version.
