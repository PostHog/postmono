# PostMono reference

The full reference for [PostMono](README.md): every term, command, format and rule.
Start with the [README](README.md) to learn what PostMono does and why a change ran the tests it ran.

Every command but `compare` reads one [policy file](#the-policy-file); `compare` reads one for each engine. Find the rest by what you work on:

- **Picking tests** (`pick`): [How a plan is made](#how-a-plan-is-made), then its inputs, [Evidence](#evidence) and [facts.json](#factsjson), its output, [plan.json](#planjson), and the [Edge cases](#edge-cases).
- **Merge-queue lanes** (`lanes`): [Lanes](#lanes).
- **CI path filters** (`gates`): [Path gates](#path-gates).
- **One path** (`explain`): [Explaining a path](#explaining-a-path).
- **The policy** (`check`): [Checking the policy](#checking-the-policy).
- **Upgrading PostMono** (`compare`): [Comparing engines](#comparing-engines).
- **Adopting PostMono in a repo**: [Writing an adapter](#writing-an-adapter).

## Glossary

| Term           | Meaning                                                                                                                                                                                                                                                |
| -------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| policy         | The repo's rules, in `postmono.toml`. It lists what counts as a code change, the units, the suites, the evidence sources and the stages.                                                                                                               |
| unit           | A directory whose tests run as one job, for example one package. `[units] glob` finds them for `pick` and `lanes` alike, and `[units] ids` can give one another id. A `unit` path rule gives a file to the unit whose directory holds it.              |
| suite          | A shared test suite that belongs to no unit, for example the tests of the core application. It has one or more variants.                                                                                                                               |
| variant        | One run of a suite, such as a separate CI leg with its own settings. A plan runs each variant in full, as a subset, or not at all.                                                                                                                     |
| target         | A unit or a suite. Every target gets a verdict in the plan. In `[lanes]`, `targets` lists the fixed lanes, and the `targets` of `lanes.json` are the lanes a change claims.                                                                            |
| stage          | A point in a change's life where tests run, such as a draft, a review or a merge queue. The caller says which stage the current run is. Stages have no order of their own.                                                                             |
| later stage    | The stage that a deferred obligation moves to. Every stage row names one in `later`.                                                                                                                                                                   |
| stage row      | A `defer`, `after_full_pass` or `after_pass` entry of a stage: its `groups` (`units` or a suite id), the obligation `kinds` it defers, its `later` stage, `why` and optional `id`. The first applying row that lists a kind, or whose `*` covers it, defers it.      |
| `*`            | In a row's `kinds`: every kind that no other row of the stage lists for that group, whether that row applies or not. So a row that lists a kind keeps it from `*` even while the row's own conditions stop it. `*` cannot mix with named kinds.        |
| `unless_*`     | The row conditions. A row applies only when all of its conditions hold, so any one `unless_*` key that fires stops the row, an `after_full_pass` row also needs a full pass, and an `after_pass` row a target that passed. See [Stage](#4-stage) for each key.                                   |
| caller         | The CI job that calls PostMono and acts on its plan. When PostMono writes no plan, the caller runs everything.                                                                                                                                         |
| facts          | `facts.json`: the current stage, whether a full run already passed, the units an operator skips, and the targets that already passed. The job that resolves the stage writes it.                                                                                                        |
| evidence       | Files that other tools write about the change or the tree, such as the import graph or a test selector's answer. PostMono checks each file before it uses it.                                                                                          |
| producer       | The tool that writes one evidence file. Producers belong to the repo, not to the core.                                                                                                                                                                 |
| admitted file  | A changed file that the policy treats as a code change, so it can give targets obligations. See [Admission](#1-admission).                                                                                                                             |
| placed file    | An admitted file that PostMono has given to its owner unit, which then has a `changed` obligation, or to the `[shared]` changes. Only placed files start cascades and walks through the import graph.                                                  |
| claimed file   | An admitted file that some rule gives an obligation: a unit owns it, or it matches `[shared]`, `[run_all]`, an `[[inputs]]` path or a reach trigger. An admitted file that no rule claims is `uncertain` for every target.                             |
| ignored file   | A changed file that the plan neither lets in nor places, and that stands behind no obligation. See [Ignored files](#ignored-files).                                                                                                                    |
| obligation     | A reason a target has to run, with a kind such as `changed` or `dependent`. See [the kinds table](#2-obligations).                                                                                                                                     |
| witness        | The files or reasons behind an obligation. `--explain` prints them after each kind.                                                                                                                                                                    |
| isolated unit  | A unit that other targets can reach only through a fixed list of its files, its watched files. The graph evidence says which units are isolated. A change to any other file of the unit reaches no other target, unless a `[shared]` file changed too. |
| independent unit | A unit of a policy with `[units] independent = true`, which declares that no unit imports another. A change inside it runs that unit alone, with no graph read. See [Independent units](#independent-units). |
| plan (named)   | A `[plans.<id>]` table: a policy of its own inside the same file, which `--plan <id>` reads instead of the main tables. See [Plans](#plans). |
| watched files  | The files of an isolated unit that other code may import or load, as the graph evidence lists them per unit. A unit that is not isolated has no such list: other code may use any of its files.                                                        |
| contract       | The part of an isolated unit whose change can reach its importers: its watched files, any deleted file, any file the graph does not cover, and its `[[inputs]]` paths with `contract = true`. A change to one is a contract change.                    |
| cascade        | Running more than the changed unit, because the change can reach other targets. The three cascade kinds are `test_cascade`, `unit_cascade` and `model_cascade`.                                                                                        |
| graph          | Evidence of kind `graph`: which units are isolated, their watched files, and which unit imports which.                                                                                                                                                 |
| selector       | Evidence of kind `selector`: a tool's answer about which test files a change needs (its subset), whether it sees cascades, and whether it requests a full run. Only an `ok` answer is trusted.                                                         |
| subset         | The test files that a trusted selector names, per variant. A suite can run its subset now and the rest at a later stage.                                                                                                                               |
| reach          | Evidence of kind `reach`: the targets that a special kind of change reaches, for example a schema change. It is read only when one of its trigger files changed, or a link runs a change through one.                                                                                       |
| links          | Evidence of kind `links`: the repo's symbolic links, so a change to a link target counts at the link's path too.                                                                                                                                       |
| full pass      | A full run of every test already passed for this change. Stage rows under `after_full_pass` can then defer more.                                                                                                                                       |
| verdict        | What the plan says for a target: `run`, `deferred` (waits for a later stage), `skipped` (an operator skip from the facts) or `unaffected` (nothing asks for it).                                                                                       |
| `uncertain`    | The obligation kind for "PostMono cannot tell": evidence is missing or broken, or no rule claims an admitted file. A stage row can defer it to a later stage, but nothing narrows it.                                                                  |
| widen          | Claim more when in doubt. In a plan, missing or bad evidence adds `uncertain` or `selector_full` and more targets run. In lanes, a widened change claims the universe, or is `unknown` when the universe cannot be named.                              |
| lane           | A name a change claims in a merge queue. Two changes may run side by side only when their lane sets do not overlap. A lane is a `[lanes] targets` entry, a conditional target while its unit exists, or a family member.                               |
| universe       | Every lane a rule can claim: the fixed targets, each conditional target whose unit exists, and one lane per family member. A widened change claims it. It is unknown while the fact of any family is unknown.                                          |
| family         | A `[lanes.families]` entry: a lane prefix, such as `svc:`, and where its members come from, the units inventory or a lane fact. Each member is a lane, the prefix plus a name (`svc:api`). A family over the units has one lane per unit.              |
| lane fact      | An evidence file that `postmono lanes` reads, named in `[lanes.evidence]`: an envelope with a `kind`, or a format 2 `watched` answer. A missing or bad fact reads as unknown.                                                                          |
| alias          | A `[lanes.aliases]` prefix rewrite, such as `mirror/` to `ci/`. Only the first alias whose prefix matches applies. Tripwires match the rewritten path; path rules match the path as changed.                                                           |
| tripwire       | A `[lanes] tripwires` rule. Tripwires are tried first, in order, and the first that matches decides: kind `claim` claims its lanes, and a lane it cannot name widens the change; kind `pass` sends the file on to the path rules. A tripwire with `consumers` and no lanes passes over a file its fact lists no consumer for. |
| path rule      | A `[lanes] paths` rule, tried in order after the tripwires. Its `kind` says what a match does: `claim` (the default), `inert`, `add`, `linked`, `partition`, `crate` or `unit`. A file that no rule decides widens the change.                         |
| pass           | A tripwire kind: a match sends the file on to the path rules, without claiming. A path rule may also have kind `pass`; it then claims its `lanes`, if any, as `claim` does.                                                                            |
| inert          | A path rule kind. An inert file claims nothing, so beside other files it adds no lane, and a change of inert files alone claims only the `only_inert` lane.                                                                                            |
| domain         | A named lane set in `[lanes.domains]`. Its `kind` says how the set is built: `lanes` (less `exclude`), `widen`, `universe`, `crate-closure`, `trees`, `languages` or `narrow`. See [Lanes](#lanes).                                                    |
| domain ref     | In a lane list, `domain:<name>` stands for the lanes of that domain. Any other ref names lanes itself: a target (`core`), a family member (`svc:api`), a family wildcard (`svc:*`) or a path segment (`svc:{1}`).                                      |
| partition      | `[lanes.partition]`: a tree under its `root` whose files claim the lanes a `lane_map` fact gives them, or their owner lane when the map leaves them out. A file the map cannot place, or an unknown map, claims every partition lane.                  |
| crate          | An entry of the crate inventory fact: a name, a directory under `[lanes.crates] root`, a binding flag and the binding kinds. A file in a crate claims the crate's family lane and the crates the closure answer says it reaches.                       |
| path gate      | A path list that decides whether a CI job starts: a workflow trigger's `paths` and `paths-ignore`, or one output of a paths-filter step. See [Path gates](#path-gates).                                                                                |
| reader         | Code that takes facts from a file of the repo. PostMono has readers for formats many repos share, and an adapter has them for sources that are one repo's own. A producer differs: it is a tool that writes an evidence file.                          |
| adapter        | The repo's own code that builds or checks the policy from its sources and writes the evidence. It is the `[model] builder` when the policy is built from the repo. See [Writing an adapter](#writing-an-adapter).                                      |
| model monorepo | The invented repo in `tests/model_monorepo/` that the tests and the examples plan against. Its unit, suite and stage names differ from any real repo's on purpose.                                                                                     |
| `chooser`      | The model monorepo's selector evidence source. Its units and its `core` suite take their subsets from it.                                                                                                                                              |
| `gate`         | The model monorepo's stage that stands for a merge queue. It has no rows, so it defers nothing, and the `local` and `review` stages defer cascades to it.                                                                                              |

## Commands

```sh
# The plan for a CI run: two revisions, the evidence directory and the facts file.
postmono pick --base <sha> --head <sha> --evidence-dir <dir> --facts facts.json --out plan.json [--require-stamps] [--explain] [--plan <id>]

# A local run: a saved diff and a stage name. full_pass is false and no unit is skipped.
git diff --name-status --no-renames <base>...<head> > diff.txt
postmono pick --diff-file diff.txt --evidence-dir <dir> --stage <name> --out plan.json --explain

# Check the policy file, or one of its plans.
postmono check --root . [--plan <id>]

# The merge-queue lanes a change claims. See Lanes.
postmono lanes --root . --files changed.txt --evidence-dir <dir> --out lanes.json

# Which rules decide a path, and what each stage does with a change to it alone. See Explaining a path.
postmono explain --root . [--evidence-dir <dir>] [--steps] [--json] [--plan <id>] <path> [<path> ...]

# Whether the CI path gates still point at the code they gate. See Path gates.
postmono gates --root . [--json] [--warn-only]

# The files `gates` reads, for the paths that start its CI step.
postmono gates --root . --list-inputs [--json]

# Whether two engines plan a branch's recent commits alike, before an upgrade. See Comparing engines.
postmono compare --root . --base <sha> [--commits 50] --old-engine <exe> --old-root <dir> (--old-model <file> | --old-config <file>) \
  --new-engine <exe> (--new-model <file> | --new-config <file>) [--jobs <n>] [--plan <id>]
```

`pick`, `lanes`, `explain`, `check` and `gates` read the policy from `<root>/postmono.toml` (`--root` defaults to `.`), or from the file that `--config` names.
`--model <file>` takes the policy as JSON instead, a model built from the policy file: the same tables, read through the same checks.
See [Policies built from the repo](#policies-built-from-the-repo).
`pick`, `explain`, `check` and `compare` take `--plan <id>`, which plans with the policy's `[plans.<id>]` table instead of its main tables; see [Plans](#plans).
`--explain` prints the written plan: its ignored files, one line per diagnostic, then one line per target that is not `unaffected`, then its obligations with their witnesses, then the stage rows that deferred any of them.
The evidence directory must lie outside `--root`; see [Where evidence is read from](#where-evidence-is-read-from).
Without `--evidence-dir`, every evidence source reads as missing, so the plan widens.

**Exit codes.**

- `0`: `pick` wrote the plan, `explain` printed its answer, `check` found the policy valid and nothing that `[check] blocking` makes fail, or `gates` found nothing that blocks: no finding, findings of checks that `[gates] blocking` leaves out, or a run with `--warn-only`.
- `1`: a blocking check of `gates` found something, `check --root` found something while `[check] blocking` is true, or `compare` found a plan that differs.
- `2`: no plan was written. The policy, the facts or the diff could not be read, the facts name another head than `--head`, the facts carry no `head` under `--require-stamps`, `--require-stamps` came without `--base` and `--head`, or the command line was wrong. The caller then runs everything. `explain` exits 2 for the same policy errors, and for a path that is no relative repo path or holds a control character. `gates` exits 2 for a policy without a `[gates]` table, or a file it cannot read. `compare` exits 2 when git cannot list or diff the commits or lists none, or the policies' stages cannot be read or share none, since a comparison that plans nothing would pass.

A diff line must have the status `A`, `M`, `D` or `T` and one path, relative and with no empty, `.` or `..` segment.
So a rename line from a diff without `--no-renames` is refused, with exit 2.

### Comparing engines

An engine upgrade moves the planner under every run, and a repo's own tests only show that the new engine reads its policy.
`postmono compare` replays the `--commits` first-parent commits of `--base` in `--root` through both engines: the old one plans in `--old-root`, a checkout of the old side, and the new one in `--root`, each with its own policy, a built model or a policy file.
Each commit is planned at every stage both policies name, with and without a full pass, from `git diff --name-status --no-renames <commit>^ <commit>` and facts with no skips and no passed targets, and with no evidence, so an evidence-gated unit widens the same way under both.
The policy digest in `inputs.config` is left out of the comparison, since two checkouts give two digests for the same tables.
`--plan <id>` compares that plan: both engines get `--plan`, and the stages come from the plan's tables. An old engine that does not know `--plan` fails every pick, so the comparison fails.
It prints one line with the counts, then up to ten plans that differ, each with the keys and targets that moved, and exits 1 when a plan differs, a pick fails on either side (on both sides too, so a replay where every pick fails does not pass), or a stage is in one policy only.

### Explaining a path

`postmono explain` prints, for each path it is given, the rules that decide it, so a reader of a large policy file need not trace them by hand.
It changes nothing and writes no file. It runs the same matching and the same planner as `lanes` and `pick`.

- **Lanes**, when the policy has a `[lanes]` table and no `--plan` is named, since the lanes belong to the main policy: the alias that rewrote the path, if any, then each tripwire or path rule the path matches, in the order the engine tries them, until one decides for every set of facts. A tripwire with `consumers` and no lanes may go on, so the tripwires after it show too. Each step names the rule by position (`paths[3]`) and `id`, the pattern that matched, its `kind`, and its lanes with every `domain:` ref spelled out. It reads no lane fact, so for a lane only a fact can name, it says which fact and what happens while that fact is unknown. When no rule decides, it says the file widens the change.
- **Tests**: how `[admit]` treats the path, the rules it matches (the `matched_rules` of [Files](#files)), the evidence that could not be used, the diagnostics, and the obligations it gives each target. Then, per stage, what the planner does with a change to the path alone: which targets run, run the selector's subset, or defer to which later stage, by which rows, with each row's `why`. The path counts as changed, not deleted. Each stage plans with `full_pass` false and no passed target. An answer after a full pass, and one for a target that passed, are shown only when they differ from it.

The test answer reads evidence from `--evidence-dir` as `pick` does, so without it every source reads as missing and the answer widens.
It compares no stamps, because it has no revisions. So for a path outside the units, the answer of an `unless_outside_units = "unselected"` row depends on the selector file in `--evidence-dir`, which can be the answer for another change.
The output is Markdown that reads raw in a terminal and renders on GitHub: per path, a `### <path>` heading, then a **Lanes** and a **Tests** section, each a bullet list, with paths, globs, rule ids and lane and target names in backticks.
Every list of names in it, in a note too, shows at most eight names, then `and <n> more`; a list of every target reads `every target`. The JSON keeps every name.
Its lanes part shows the step that decides, and each step that widens the change while a fact is unknown (an `add` step whose lane cannot be named, or a `crate` step without the crate inventory), after one bullet that names the other steps that matched the path and passed it on; `--steps` prints each of those steps in full too, with its lanes and notes as nested bullets.
`--json` prints a list with one object per path: `path`; `lanes` (null without a `[lanes]` table) with `alias`, `steps` and `widens`, each step with `step`, `id`, `pattern`, `kind`, `refs`, `lanes`, `then` (`decides`, `goes_on`, `may_go_on` or `may_widen`) and `unknown`; and `tests` with `starts`, `admitted_by`, `matched_rules`, `independent_unit` (the unit of an admitted path when `[units] independent` holds, which no other unit imports, else null; other rules can still claim the path, so the stages say what runs), `evidence`, `diagnostics`, `obligations`, `stages` and `rows`. With `--plan`, `lanes` is null.
Its notes spell names as the policy writes them, without backticks.
A target list is `"all"` when it holds every target.

## The policy file

The policy file has these tables:

| Table           | What it holds                                                                                                                                                                                 |
| --------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `[admit]`       | Which changed files start a plan and which are admitted. See [Admission](#1-admission).                                                                                                       |
| `[units]`       | `glob` finds the units, `ids` can rename them, `independent` declares that none imports another, and `tests`, `models`, `data` and `tests_beside` sort their files. `subset_from` names a selector. `testless` lists units with no test module. |
| `[suites.<id>]` | One suite: its `variants`, its selector (`subset_from`), and `empty_ok`, `empty_ok_beside` and `subset_needs` for empty subsets.                                                              |
| `[shared]`      | `paths`: code outside the units that any unit can import, so a change to it walks the graph and asks the selector.                                                                            |
| `[run_all]`     | `paths`: files whose change runs every target, such as lock files or the policy itself.                                                                                                       |
| `[[inputs]]`    | One row per data path, with the `units` that read it, for readers the import graph cannot see. `contract = true` makes the path part of each reader's contract.                               |
| `[[imports]]`   | One row per importer the import graph cannot see: the `unit` that imports and the units it `imports`.                                                                                         |
| `[evidence]`    | One entry per evidence source: its `kind` (`graph`, `selector`, `reach` or `links`), its `file` name, `triggers` and `walk_importers` for a reach, and `covers` for a selector.                |
| `[model]`       | `builder`: the command that builds the full policy from this file and the repo. See [Policies built from the repo](#policies-built-from-the-repo).                                            |
| `[[stages]]`    | One entry per stage: its `name`, `everything = true` for a stage that runs everything, and its `defer`, `after_full_pass` and `after_pass` rows.                                                            |
| `[gates]`       | Which CI files `postmono gates` reads, how they spell their path gates, and which checks run. See [Path gates](#path-gates).                                                                  |
| `[check]`       | Whether a finding of `postmono check --root` fails it (`blocking`), and which globs match no file on purpose (`unmatched_ok`). See [Checking the policy](#checking-the-policy).                   |
| `[plans.<id>]`  | A named plan: a policy of its own, read with `--plan <id>`. See [Plans](#plans).                                                                                                             |

`[units] glob` matches directories under `--root`. A directory that holds no file git tracks there, such as a cache that a tool or an ignore rule leaves beside the units, is no unit.
When git lists no tracked file under `--root`, as outside a repository, every matching directory is a unit for `pick`; `lanes` then writes nothing (see [Lanes](#lanes)).
`[units] glob` is the one inventory of units: `lanes` reads it too, so the test plan and the merge-queue lanes always name the same units.

A unit's id is the name of its directory, unless `[units] ids` maps the directory, as a repo path, to another id: `ids = { "libs/parser" = "parser-core" }`.
Use it when two unit directories share a name, or when the tools that write evidence know a unit by another name, such as a package name that differs from its directory.
The id is the unit's name everywhere: in the plan, in the evidence, in `[[inputs]]`, `[[imports]]`, `testless`, the facts' skips and passed targets, and in the lanes of a family over the units.
A directory that no `[units] glob` matches, or an id that is not one plain name, is refused.
`postmono check --root` also refuses an entry whose directory is no unit, such as one that a move left behind.
When one unit directory lies inside another, a file belongs to the deepest unit directory that holds it, whatever the ids.

Every path list is a list of globs.
`**` spans directories, and the last pattern that matches a path decides.
So a `!` pattern removes what earlier patterns matched, and a later pattern adds it back.

### Independent units

`[units] independent = true` declares that no unit imports another, such as a directory of vendor plugins that each stand alone.
A placed file of a unit then gives that unit `changed` and nothing more: the plan reads no graph and walks no importers, so a test file cascades nowhere, and a deleted file inside a unit widens nothing.
Files outside the units keep their rules: a `[run_all]`, `[[inputs]]` or reach rule claims them as usual, and an unclaimed admitted file is still `uncertain` for every target.
A suite gets nothing from a unit's change either, so a suite in such a policy runs only for what `[run_all]`, a reach source or `uncertain` gives it.
A deleted unit directory is no unit, and nothing names what read a whole unit, so each of its deleted files makes every target `uncertain` (`deleted_under_unit`), whatever rule also matches it. That holds for a unit nested in another too: its files do not fall to the outer unit.
The policy may not hold what would reach past a unit: a graph evidence source, `[shared]` paths, `[[imports]]` rows, a `contract = true` input or a reach source that walks importers.
The key holds for every unit of the policy, so a repo whose other units import each other keeps the independent ones in a [plan](#plans) of their own.
`lanes` does not read it: the lanes take a unit's reach from their own evidence.

### Plans

A repo with more than one test selection, such as a job per language or a job for a directory of plugins, keeps each as a named plan in the same policy file:

```toml
[plans.vendors.admit]
paths = ["**"]
start_only = ["**/*.md"]

[plans.vendors.units]
glob = "plugins/*"
independent = true

[plans.vendors.run_all]
paths = ["**", "!plugins/*/**", "plugins/sdk/**"]

[[plans.vendors.stages]]
name = "review"
```

A plan holds the planner's tables, `[admit]`, `[units]`, `[suites.<id>]`, `[shared]`, `[run_all]`, `[[inputs]]`, `[[imports]]`, `[evidence]` and `[[stages]]`, with the same keys and checks as the main policy, and `[model]` when the repo builds it.
It holds no `[lanes]`, `[gates]`, `[check]` or plans: those cover the whole repo, so they stay in the main policy.
A plan inherits nothing from the main tables, so it reads as written and a change to the main policy cannot move it.
Its id is lowercase letters, digits, `-` and `_`, starting with a letter.

`pick`, `explain`, `check` and `compare` take `--plan <id>` to plan with it; without the flag they read the main tables exactly as before.
A plan is read from its own table alone, so the main policy's `[model]` builder does not stop it: a job can plan from the policy file with `--config` and never build the main model.
A plan whose own lists are derived from the repo names its builder in `[plans.<id>.model]`; reading it from the file is then refused, and its builder writes the plan's tables as a standalone model, which `--model` reads without `--plan`.
A built model that carries the main model's `plans` over also answers `--model <file> --plan <id>`.
A file that holds only plans is refused without `--plan`, and the error names its plans.

The plan's `inputs.config` digest hashes the plan's own table, as `{"plans": {"<id>": <table>}}` in sorted JSON, so an edit elsewhere in the file leaves it.
An error in a plan names it first, as in `[plans.vendors] [units] glob names no unit directories`, and the labels of its glob lists read `[plans.<id>] <label>`, such as `[plans.vendors] [admit] paths`.
`check` without `--plan` checks the main policy, its lanes and gates, and each plan that names no builder, since a gates coverage rule can name a plan's glob lists; with `--root` it runs the repo checks for each of those plans too, and a finding names the plan first. `check --plan <id>` checks that plan alone.

## How a plan is made

A plan is made in four steps.

### 1. Admission

A changed file **starts** the plan when it matches `[admit] paths` or `[admit] runtime`.
With no changed file that starts it, nothing starts and every target is `unaffected`, unless the stage runs everything.

A changed file is **admitted**, which lets it give obligations, when it matches `runtime`, or matches `paths` and not `[admit] start_only`.
A start-only file starts the plan and asks for nothing itself, so alone it runs nothing, and it is never `uncertain`.

`[admit] runtime` holds files that tests read while they run, such as prompt templates, which a broad exclude such as `!**/*.md` would otherwise drop.
`joins` admits a file only once another file started the plan; see [Joining files](#joining-files).

### 2. Obligations

Each admitted file gives targets obligations of a kind, each with a witness.
An admitted file that no rule claims is `uncertain` for every target.

| Kind                   | In short                                  | Made when                                                                                    |
| ---------------------- | ----------------------------------------- | -------------------------------------------------------------------------------------------- |
| `changed`              | the unit's own files changed              | the unit owns the file                                                                       |
| `dependent`            | the unit imports what changed             | the unit imports a changed unit: one hop to an isolated unit's contract, any depth otherwise |
| `transitive_dependent` | the unit imports it through another unit  | more than one hop to an isolated unit's contract                                             |
| `selected`             | the selector named it                     | the selector names the unit or test files, and the target has a kind the subset narrows      |
| `outside_selector`     | the rest of a shared change               | a `[shared]` file changed: the part the selector did not name                                |
| `test_cascade`         | only tests of a non-isolated unit changed | a non-isolated unit changed, and only its test files changed (`[units] tests`)               |
| `unit_cascade`         | a non-isolated unit or a contract changed | a non-isolated unit changed (every target), or an isolated unit's contract changed (suites)  |
| `model_cascade`        | a data model changed                      | a `unit_cascade` whose file matches `[units] models`                                         |
| `selector_full`        | the selector asked for a full run         | the selector requested a full run                                                            |
| `run_all`              | a run-everything file changed             | a `[run_all]` file changed                                                                   |
| `reach`                | a reach evidence file names it            | a reach evidence file names the target                                                       |
| `input`                | a data file it reads changed              | an `[[inputs]]` path changed                                                                 |
| `uncertain`            | PostMono cannot tell                      | evidence is missing or incomplete, the selector is untrusted, or no rule claims a file       |

`outside_selector` and the three cascade kinds are the kinds that a trusted selector's subset can narrow.
A file matching `[units] data` claims its owner and its `[[inputs]]` readers, and starts no cascade.

An `[[inputs]]` row with `contract = true` names a path that its readers build into what their importers use, such as a file that code embeds when it compiles.
A change to that path is then also a change of each reader: of its contract when the reader is isolated, and of the reader as a whole otherwise.
So it reaches the readers' importers and cascades as a change to the reader's own code does, even when the path matches `[units] data`.
Without the key, a reader gets its `input` obligation and nothing walks its importers.

An `[[imports]]` row adds import edges that the graph evidence cannot see, such as a test harness that starts other units as processes:

```toml
[[imports]]
unit = "harness"
imports = ["api", "worker"]
```

The plan reads each edge as if the graph listed it, so the importer and its own importers are reached as for any other import.
The edges only add importers. A row that names a unit with no directory writes no plan, and `postmono check --root` refuses it.

The plan walks importers in the graph when a non-isolated unit has a placed file, when an isolated unit's contract changed, when a reader of a `contract = true` input changed, when a `[shared]` file changed, or when a reach source with `walk_importers = true` names a unit.
When a `[shared]` file changed too, any changed file of an isolated unit reaches its importers, contract or not.
A policy of [independent units](#independent-units) never walks them: a unit's placed file gives it `changed` alone.
The finer rules for test cascades, deletions, links and empty subsets are in [Edge cases](#edge-cases).

### 3. Trust

The selector's answer counts only as far as it can be trusted:

- A selector that failed, or whose file is missing, turns `selected` and every kind its subset narrows into `uncertain`.
- A selector blind to cascades turns the three cascade kinds into `uncertain`.
- A trusted selector that selects no test for a suite with a `unit_cascade` turns every `unit_cascade` into `uncertain`, since an empty subset cannot stand in for the cascade.
  A suite's `subset_needs` lists the variants that count here: a subset with no test in any of them is empty. It defaults to every variant, and each name must be a variant of the suite.
- A full-run request turns `outside_selector` and `test_cascade` into `selector_full`, and adds `selector_full` beside every `unit_cascade`.
  `selected` stays, so only a stage row can drop the subset.

### 4. Stage

The current stage's rows remove kinds per group (`units`, or a suite id) and send them to a `later` stage.

- `defer` rows always apply. `after_full_pass` rows apply only when the facts say a full run passed.
- `after_pass` rows apply to one target at a time: a unit of the row's `units` group, or the row's suite, only when the facts list it under `passed`. The other targets of the group keep their kinds.
- The rows are tried in that order: `defer`, then `after_full_pass`, then `after_pass`.
- A row's `later` stage must run what the row defers, whatever the facts say. So no row may send a kind to a stage whose `after_pass` or `after_full_pass` row defers that kind again. `postmono check` refuses such a policy.
- `"*"` is every kind that no other row of the stage lists for that group.
- `why` is free text that the plan and `--explain` show for the row.
- The plan names a row `<stage>.defer[<n>]`, `<stage>.after_full_pass[<n>]` or `<stage>.after_pass[<n>]`, counted from 0 in its list. A row can carry an optional `id`, and the plan then names it `<stage>.<id>`, so adding or moving a row does not rename the others. An `id` is lowercase letters, digits, `-` and `_`, starting with a letter, so it cannot spell a generated id. An `id` is unique in its stage, across the three lists.

A row can carry conditions. It applies only when all of them hold:

| Condition                             | The row applies only when                                                                                                |
| ------------------------------------- | ------------------------------------------------------------------------------------------------------------------------ |
| `unless_shared = true`                | no admitted `[shared]` file outside a unit changed                                                                       |
| `unless_triggered = [...]`            | none of the named reach sources was triggered                                                                            |
| `unless_models = true`                | no changed file of the diff, admitted or not, matches `[units] models` without matching `[units] data` or `tests_beside` |
| `unless_outside_units = true`         | every changed file of the diff, admitted or not, belongs to a unit or matches `[units] data` or `tests_beside`           |
| `unless_outside_units = "unselected"` | as with `true`, but a trusted selector can answer for a changed file outside the units (see below)                       |

With `"unselected"`, a changed file outside the units does not stop the row for a group when the group's own selector answers for it.
The group's selector is the one its `subset_from` names: `[units] subset_from` for `units`, and the suite's `subset_from` for a suite.
The selector answers for the file when all of these hold:

- The file matches the selector's `covers`. See [Selector evidence](#selector-evidence).
- The selector's answer is `ok`, sees cascades and requests no full run. A `not_run` answer does not count, and neither does a selector file that is missing or that the plan reads as unknown or failed.
- The diff does not delete the file, because the selector cannot follow the imports of a deleted file.

The row relies on the group running that selector's subset on the same stage. When the selector follows the imports of each file it covers, that subset holds the tests that the file needs.
A row of the same stage that defers `selected` for the group removes that subset too, and `postmono check` does not refuse the combination: the deferral still lands in a stage that runs it, but the stage then runs neither the cascade nor the subset.
Any other file outside the units still stops the row for the group.
An `"unselected"` row can only defer `outside_selector`, `test_cascade`, `unit_cascade` and `model_cascade`, the kinds that a subset stands in for.

Then each target gets its verdict:

- A target with no obligation is `unaffected`.
- A target whose obligations are all removed is `deferred`, with its `later` stages.
- A target that the facts skip is `skipped` on every stage, also one that runs everything, once it has an obligation or the stage runs everything.
  A skip on the `later` stage also counts as running what was deferred there: the skip is the operator's call, and that stage's plan shows it with its reason.
- A suite whose only remaining kind is `selected` runs the selector's subset per variant, and the rest of each variant at the `later` stages.
- An `everything = true` stage runs every unit and every variant.
- Any other target runs, and a suite then runs every variant in full.

`postmono check` makes sure that every deferral lands in a stage that runs it. See [Checking the policy](#checking-the-policy).

## Evidence

### Where evidence is read from

`pick` reads each evidence file by its `[evidence]` `file` name from `--evidence-dir`.
The config is refused, like any policy bug, when a `file` is not a plain file name: one with a `/` or `\`, `.`, `..` or an empty name.
Without `--evidence-dir` there is no evidence: every source reads as missing with the reason `no --evidence-dir given`, so the plan widens.
Evidence never comes from inside `--root`, where the change under test could have written it.
When the evidence directory, or the resolved path of an evidence file, lies inside the resolved root, that source reads as missing, with the reason.

### Stamps

Any evidence file may carry `"base"` and `"head"`, the full SHAs of the revisions it describes.
With `--base` and `--head`, `pick` resolves both with `git rev-parse`, and a stamp that differs makes its file read as missing (`<file> describes head <sha>, not <sha>`).
A file without stamps is read without this check.
With `--require-stamps`, a file without a `head` stamp reads as missing too.
A selector or reach file also needs a `base` stamp then, since its answer holds for one diff only.
The graph and links files describe the head tree alone, so they need only `head`.
`--require-stamps` also needs `--root` to have `--head` checked out, since the units come from the directories under `--root`.
A diff file names no revision, so with `--diff-file` stamps are not compared, and `--require-stamps` is refused.

### Graph evidence

`kind = "graph"`:

```json
{
  "format": 1,
  "complete": true,
  "covers": ["**/*.py"],
  "units": {
    "alpha": { "isolated": false, "watched": [] },
    "gamma": { "isolated": true, "watched": ["apps/gamma/api.py"] }
  },
  "imports": { "beta": ["alpha", "gamma"] }
}
```

`covers` lists the files that the graph describes, such as every Python file.
A unit the graph does not list counts as non-isolated, so a producer must list every unit that can be isolated.
The file needs a `units` table with `isolated` true or false on every entry, a `watched` list on every isolated unit, `covers`, and an `imports` table, which may leave out a unit that imports nothing.
Without them the graph reads as malformed, which widens the plan.
A graph whose `units` or `imports` names a unit with no directory, as a key or an imported unit, is unusable: every cascade it would decide is `uncertain`, and the plan's evidence entry names the unit.
A changed file under a unit the `units` table leaves out, when `covers` matches it, makes every unit and suite `uncertain`, since nothing says whether that unit is isolated.

A graph built from package manifests, such as one a build tool writes from its dependency table, reads no source file.
Its `covers` then lists only the manifests, and each isolated unit's `watched` list holds its own manifest.
Every other file of the unit is then outside `covers`, so a change to it is a contract change and reaches its importers, and so is any deletion.
Two kinds of file stay out of that: a file `[units] tests` matches is a contract change only when deleted or watched, and a file `[units] data` matches starts no cascade.
A policy that wants every file of a unit to reach its importers leaves both keys empty, or keeps them off the units' files.
A deleted source file widens nothing, since `covers` leaves it out and no import edge can name it ([Deleted files](#deleted-files)); a deleted manifest still makes every unit `uncertain`.

The graph file may instead be a `watched` answer in format 2.
Hoglint's `hoglint watched --level <level>` is one producer that writes it:

```json
{
  "format": 2,
  "head": "<full sha>",
  "dirty": false,
  "complete": true,
  "problems": [],
  "groups": {
    "alpha": { "claimed": null, "passes": false, "closure": [] },
    "gamma": { "claimed": null, "passes": true, "closure": ["apps/gamma/api.py"] }
  },
  "graph": { "beta": ["alpha", "gamma"] }
}
```

- Each group is the unit of the same id, and its `closure` is the unit's watched list.
- A unit is isolated when the answer is complete and the group's `passes` is true.
- `claimed` is the file that claims the level for the group, or null when nothing claims it. It does not decide isolation, but a value that is neither a path nor null makes the answer unknown.
- `graph` is the `imports` table.
- `covers` lists the globs the scan read, with every `!` exclusion after every include. Every closure file is covered either way. A changed file of an isolated unit that `covers` leaves out is a contract change, and a deleted one still counts as a deleted import target (see [Deleted files](#deleted-files)).

It reads as unknown when `head` is not a string, `dirty` is not exactly `false`, `complete` is not exactly `true` (the reason lists `problems`), a group has no `closure` list, a group's `passes` is not exactly true or false, or `covers` is absent or not a non-empty list of globs with every exclusion after every include.
Its `head` stamp is compared like any evidence file's. It has no `base`, since it describes the head tree only.

### Selector evidence

`kind = "selector"`:

```json
{
  "format": 1,
  "status": "ok",
  "reason": "",
  "full_run": [],
  "sees_cascades": true,
  "subset": { "core": ["shared/test_core.py"] },
  "units": ["beta"]
}
```

`subset` lists test files per variant, `units` names the units the selector wants to run, `full_run` lists the reasons for a full-run request, and `sees_cascades` says whether the answer accounts for cascades.

The policy's `[evidence]` entry for a selector can have `covers`: a list of path globs, with `!` exclusions, for the files that the selector reads and answers for.
`covers` is a promise by the policy author that the selector follows the imports of those files. PostMono cannot check it.
A row with `unless_outside_units = "unselected"` reads it. See [Stage](#4-stage).
Only a selector that a target takes its subset from can have `covers`.

```toml
[evidence]
chooser = { kind = "selector", file = "chooser.json", covers = ["shared/**/*.py", "!shared/scripts/**"] }
```

`status` is `ok`, `failed`, `not_run` or `disabled`:

- `ok` is a trusted answer. It needs `subset`, `full_run` and `units`, each empty when it names nothing. Without one the file reads as malformed, since a missing field would otherwise read as an empty answer. `subset` may leave out a variant it selects no test for.
- `failed` means the selector could not answer, for example because its test durations are missing or it crashed.
- `not_run` means the selector did not run, because no changed file can be in its answer. The planner reads it as an `ok` answer that sees every cascade, requests no full run and names nothing.
- `disabled` means the selector is switched off for the run, so it gave no answer. The planner reads it like `failed`: untrusted, and blind to cascades.

A missing file reads as `not_run` too, but stays untrusted: the planner runs in full what the subset would have narrowed.
The plan's evidence summary tells the two apart with `present`.
The producer rules for `not_run`, and the reasons a selector file reads as unknown, are in [Edge cases](#selector-files-that-read-as-unknown).

### Reach evidence

`kind = "reach"`, read only when a changed file, or a path a tracked link runs a changed file through, matches its `triggers`:

```json
{ "format": 1, "complete": true, "targets": ["core", "gamma"] }
```

Each target it names gets a `reach` obligation, witnessed by the trigger files.
A missing or incomplete reach file, or one that names an unknown target, makes every target `uncertain`.

A reach source with `walk_importers = true` names the units whose build changed, such as the crates a lockfile change rebuilds, and leaves their importers to the plan.
Each unit it names then reaches its importers as a contract change does: through the graph and the `[[imports]]` rows, `dependent` at one hop and `transitive_dependent` further, witnessed by the trigger files.
So an edge that only the policy knows, such as a test harness that starts the named units as processes, still runs.
Without a usable graph every target is `uncertain`, and a policy with such a source and no graph evidence source is refused.
A suite gets nothing from the walk, as from any reach.

### Links evidence

`kind = "links"`: every tracked symbolic link and each repo path it runs through, one pair per path.

```json
{ "format": 1, "links": [{ "link": "apps/alpha/catalog/current.json", "target": "apps/alpha/catalog/items.json" }] }
```

A producer leaves out a link that sits where no test runs, so a change that reaches only that link plans nothing.
Each `link` and `target` is a repo path spelled as the diff spells it: not empty, no leading or trailing `/`, no `//`, and no `.` or `..` segment. A link is matched against changed paths as a string, so any other spelling would match nothing.
A missing or malformed links file, one without a `links` list or with a path spelled otherwise included, makes every target `uncertain`, since any changed path could be a link's target.
[Edge cases](#links) says how a change at a link target is placed.

## facts.json

The job that resolves the stage writes it:

```json
{
  "stage": "review",
  "full_pass": false,
  "skips": { "some_unit": "quarantined" },
  "passed": ["other_unit"],
  "stage_source": "pull_request",
  "head": "<full sha>"
}
```

`skips` maps a unit to the reason an operator skips it.
`passed` is optional. It lists the targets, units or suites, whose tests already passed on this head outside this run. The caller decides what counts as a pass. A listed target changes nothing by itself: only a stage's `after_pass` rows read the list. A name that is no target defers nothing.
`stage_source` says what decided the stage, and the plan repeats it.
`head` is the optional full SHA the job resolved the stage for.
With `--base` and `--head`, facts with a `head` other than `--head` write no plan, so the stage, the skips and the passed targets never reach another commit.
With `--require-stamps`, facts without a `head` write no plan either.
A diff file names no revision, so with `--diff-file` the `head` is not compared.
`full_pass` is not bound to the head: it may describe earlier heads of the same change.
In a local run, `--stage <name>` stands in for the file, with `full_pass` false, no skips and no passed targets.

## plan.json

The plan lists every unit and suite with a verdict: `run`, `deferred` (with `later` stages), `skipped` (with the facts' reason) or `unaffected`.

- Each entry carries its obligations and the ids of the rows that removed any of them. `decisions` explains each row, with its `later` stage, its `why` and the conditions it carries, as the policy spells them. For example, `"unless_outside_units"` is `true` or `"unselected"`.
- A suite entry has `full` and, per variant, `{"run": "full"}`, `{"run": "subset", "files": [...], "rest_later": [...]}` or `{"run": "deferred", "later": [...]}`.
- `admission` says whether anything `started` the plan, lists under `uncertain` the admitted files that no rule claims, and lists under `ignored` the changed files that the plan leaves out. See [Ignored files](#ignored-files).
- `diagnostics` lists each place that widened the obligations, with a code. See [Diagnostics](#diagnostics).
- `files` has one record per changed file: how it got into the plan, the rules that match it and the targets it stands behind. See [Files](#files).
- `reached` lists the units with a `changed`, `input`, `dependent` or `transitive_dependent` obligation. It is empty when nothing started.
- `inputs` holds the digests of the policy and the facts, and `facts_head` when the facts carry a `head`.
- `testless` repeats `[units] testless`, less names with no unit directory: units whose directory holds no test module, which a runner gives no job whatever their verdict.
- The `evidence` summary has one entry per evidence source, with the reason the source was not used, if any. It also has `sha256`, the hex digest of the file's bytes, for every file `pick` read, so a recorded artifact can be checked against what the plan used.
  A selector entry has `present`: false when its file could not be read, because it is missing, unreadable, of another format or stamped for another revision. Its `not_run` status is then no answer.

The same inputs give the same bytes.

**Reading a plan.** Format 1 can get new keys in any object of the plan. A reader must ignore keys it does not know.
A change that removes a key, renames it or changes what it means sets a new `format`.

### Ignored files

`admission.ignored` lists, sorted, each changed file whose [file record](#files) has `admitted_by` null and no targets:

- `[admit]` does not let it in: it matches neither `runtime` nor `paths`. A start-only file is not ignored, because it starts the plan.
- The plan did not place it through a joining rule or a link, or placed it while nothing started. A joining file that counts for nothing beside a `[shared]` change is ignored.
- It stands behind no target's obligation. So a deleted file under a unit that makes every unit `uncertain` (see [Deleted files](#deleted-files)) is not ignored.

Some checks of the whole diff still read an ignored file, and can change the kind of another file's obligation:

- [Test cascades](#test-cascades) need every changed file of the diff to be a unit's test file or to match `data` or `tests_beside`.
- [Empty subsets](#empty-subsets) need every other changed file to belong to a unit or to match `empty_ok_beside`.
- The row conditions `unless_models` and `unless_outside_units` judge every changed file.

### Diagnostics

`diagnostics` lists one record per place that adds `uncertain` or `selector_full` to a target, or converts one kind into another.
The witnesses stay as they are; a diagnostic only says which cause widened which targets.

```json
{
  "code": "selector_untrusted",
  "source": "chooser",
  "targets": ["alpha", "core"],
  "from_kind": "outside_selector",
  "to_kind": "uncertain"
}
```

- `code` is one of the codes below.
- `source` is the evidence source, the path or the unit behind the cause, as the table says.
- `targets` is `"all"` when the record widened every target, or else a sorted list of target ids.
- `to_kind` is the kind the record added or converted into. `from_kind` is there only for a conversion: the kind the targets had before.

Records with the same code, source and kinds merge into one. The list is sorted by code, source, `from_kind` and `to_kind`.
A plan that nothing started lists no diagnostics: nothing started, so no obligation counts.

| Code                      | `source`                     | Cause                                                                                         |
| ------------------------- | ---------------------------- | --------------------------------------------------------------------------------------------- |
| `unclaimed_file`          | the path                     | an admitted or placed path that no rule claims                                                |
| `links_unknown`           | the links source             | the links evidence is missing or malformed                                                    |
| `graph_unusable`          | the graph source, or `graph` | a unit file changed and no usable graph exists                                                |
| `unit_not_in_graph`       | the unit                     | the graph's units table leaves out a unit whose file changed                                  |
| `deleted_under_unit`      | the deleted file             | a deleted file under a unit, while the plan walks importers ([Deleted files](#deleted-files)), or a deleted file of a whole [independent unit](#independent-units) |
| `shared_without_graph`    | the graph source, or `graph` | a `[shared]` file changed and no usable graph exists                                          |
| `shared_selects_nothing`  | the `[shared]` file          | a trusted selector selects no test for a suite ([Empty subsets](#empty-subsets))              |
| `reach_unknown`           | the reach source             | a reach source was triggered, and its file is missing or incomplete                           |
| `reach_unknown_target`    | the reach source             | a reach file names a target that does not exist                                               |
| `cascade_selects_nothing` | the selector                 | a trusted selector selects no test in a suite's `subset_needs` variants for a unit cascade    |
| `selector_untrusted`      | the selector                 | the selector failed, is disabled or its file is missing, so its kinds become `uncertain`      |
| `selector_blind`          | the selector                 | the selector is blind to cascades, so the cascade kinds become `uncertain`                    |
| `selector_full_run`       | the selector                 | the selector requests a full run: `selector_full` is added beside `unit_cascade`, or converts |

### Files

`files` has one record per changed file, sorted by path:

```json
{
  "path": "apps/gamma/vendor/client.py",
  "admitted_by": null,
  "matched_rules": ["unit:gamma", "joins"],
  "targets": []
}
```

- `admitted_by` is the `[admit]` key that let the file in: `runtime`, `paths`, or `start_only` for a file that starts the plan and asks for nothing. For a file the plan placed without letting it in, it is `joins` or `link`. Otherwise it is null. A placement counts only once something started the plan.
- `matched_rules` lists every rule whose globs match the path, in this order: `run_all`, `inputs:<path>` per `[[inputs]]` row, `shared`, `unit:<id>`, `tests`, `models`, `data`, `tests_beside`, `start_only`, `joins`, `reach:<source>`, `empty_ok:<suite>`, `empty_ok_beside:<suite>`, and `link:<path>` per link path the change counts at. A file can match several rules. A match gives obligations only through a file that `admitted_by` names.
- `targets` lists the targets with an obligation that the file witnesses, at its own path or at a link path, or that a diagnostic with the file as its `source` widened. A `selected` witness does not count: it is a test file that the selector named. `targets` is `"all"` for every target, and empty when nothing started.

## Lanes

`postmono lanes` maps a change to merge-queue lanes: two changes may run in parallel only when their lane sets are disjoint.
It reads the `[lanes]` table of the policy file, the changed paths (one per line, quoted as `git diff --name-only` quotes them, and read as written) and lane fact files, and writes `lanes.json`.
It refuses the table as `pick` refuses the rest of the policy: an unknown key, a value of the wrong type, or a path, glob, root or alias that is no relative path inside the repo exits 2.
It also refuses a lane the universe would leave out, since a change that claims every lane would not overlap it: a `backend_lane` or `frontend_lane` that is not a family prefix over the units followed by `{unit}`, a `[lanes.partition]` lane that is no target, an owner lane outside the partition lanes, a `[lanes.crates] family` that is no family over the crate inventory, and an `only_inert` that is no target.

```sh
postmono lanes --root . --model model.json --files changed.txt --evidence-dir lane-facts/ --out lanes.json \
  [--head <sha> --base <sha> [--require-stamps]] [--per-file]
```

Every rule leans towards claiming more.
A file no rule claims, a lane a rule cannot name in full, and unknown evidence all widen the change to every lane.
`tests/model_monorepo/lanes.toml` shows each part of the table:

- **`targets`, `conditional_targets` and `families`.** The lanes a rule can claim. A family names where its members come from: `"back:" = { inventory = "units" }` has one lane per unit that `[units] glob` finds, and `"svc:" = { evidence = "services" }` one lane per name in that lane fact. A family names exactly one of the two; a bare name is refused, so no family takes its members from the units without saying so. A conditional target exists only while its unit does.
- **`tripwires`.** Tried first, in order, on the path after `[lanes.aliases]`; the first match decides. Kind `pass` sends the file on to `paths`.
  With `consumers = "<fact>"`, a fact of kind `consumers`, a tripwire also claims what a change to each consumer that fact lists for the file claims, such as the workflows that run a script. The fact is matched with the path as changed and with every path the aliases read as the same path, so each copy of a mirrored directory counts, at the path or at a directory above it. `lanes` is optional then, and the two add up. A tripwire without lanes does not decide a file the fact lists no consumer for: the next tripwire that matches decides it, or the path rules when none does. An unknown fact widens every file the tripwire's paths match, with or without lanes. Only a tripwire of kind `claim` takes the key.
- **`paths`.** Tried in order on the path as changed. Kinds: `claim` (the default), `inert` (counts towards `only_inert`), `add` (claims and goes on), `linked`, `partition`, `crate` and `unit`, each configured in its own table. `from` limits a rule to the files an evidence fact lists, and `fallback_paths` says which files it decides when that fact is unknown. Without `fallback_paths`, every file the rule's paths match claims its lanes when that fact is unknown and goes on to the next rule. `unavailable = "next"` hands a file to the next rule when a lane cannot be named, where the default widens.
- **Lane refs.** A target, a family member (`"svc:api"`, which must exist), a family wildcard (`"svc:*"`), a path segment (`"svc:{1}"`, whose lane must exist too) or a domain (`"domain:back"`).
- **`[lanes.domains]`.** Named lane sets. Kinds: `lanes` (with `exclude`), `widen`, `universe`, `crate-closure`, `trees`, `languages` (one domain per rule file, from the languages it declares) and `narrow` (drops each `narrowable` lane the evidence did not reach; evidence that names a lane outside the universe narrows nothing and counts as missing).
- **`[lanes.crates]`.** Claimed crates are seeds. The `affected` fact names what they reach; a missing answer, or one that omits a seed, claims every crate.
  A binding crate in that closure, one that builds a package for another language, also claims `binding_lanes`. As a list, every binding crate claims all of it. As a table of lane refs per binding kind, such as `{ node = ["domain:node"], python = ["domain:python"] }`, a crate claims the lanes of the kinds its `binds` names; a crate that names no kind, or a kind the table does not list, claims every lane of the table.
  With `consumers = "<fact>"`, a fact of kind `consumers`, each crate in the closure also claims what a change to each file that fact lists for the crate's directory, or a directory around it, claims: the manifest that installs it, say. `binding_lanes` is optional then, and the two add up. An unknown fact widens the change.
- **`[lanes.trees]`.** The trees a `trees` domain claims: `root`, and per tree under `[lanes.trees.trees]` the lanes it claims. A file in one tree claims that tree's lanes, and a file directly in `root` or outside it claims every tree's.
  With `consumers = "<fact>"`, a fact of kind `consumers`, a tree also claims what a change to each file that fact lists for a path in the tree, or for the tree's directory, claims, such as the checked-in stubs generated from it and the build script that compiles it, and each directory under `root` that the fact names a path in is a tree, declared or not. The declared lanes are then optional, and the two add up. An unknown fact widens the change, even for a declared tree, and a tree that declares no lane and has no consumer widens, as an undeclared tree does without the key. The tree of a path is its first directory below `root`, which may itself be several directories deep.
- **Consumers.** The claim of a consumer is what `postmono lanes` claims for a change to that file alone, run through the tripwires and rules from the top, with the importer cascade and the crate closure that change needs. A consumer that widens widens the claim, and so does one whose claim reads the same tree, crate or tripwire consumers again, and one nested more than 32 consumers deep. A consumer that is inert claims nothing, and any other consumer that claims no lane widens, as a change to it alone would.
- **`[lanes.units]`.** How a unit's files claim lanes. The units themselves come from `[units] glob`, and a file belongs to the unit whose directory holds it; a file no unit holds widens the change. `backend_lane` and `frontend_lane` must each be a family over the units followed by `{unit}`. A unit file is backend, frontend or neither. A backend change claims the unit's own lane and the lanes of every unit that imports it, directly or through other units, from the graph fact, unless the unit is isolated and the file is outside its watched set and contract declarations.
  The whole chain counts because a change can alter what an importer does without the importer naming a changed symbol, and that reaches the importer's own importers. Lanes serve only the merge queue, so the wider claim costs queue parallelism and runs no test on the pull request.

When the change widens, `lanes.json` claims the universe. When the universe cannot be enumerated (an inventory fact is unknown), `status` is `unknown` and `targets` is null, which is a different statement from "every lane".
`lanes` lists the units as `pick` does, from the directories `[units] glob` matches under `--root` that hold a file git tracks. Unlike `pick`, it never falls back to the directories on disk: when git lists no tracked file under `--root`, the units are unknown, and it writes no file and exits 2, so the caller claims every lane.
A missing or unreadable file list, a path in it that is no relative path inside the repo or holds a control character, a policy without a valid `[lanes]` table or `[units] glob`, or units that cannot be listed, writes no file and exits 2.
With `--require-stamps`, a missing `--base` or `--head`, a revision `git rev-parse` cannot resolve, or a `--root` that has not checked out `--head` also writes no file and exits 2.
`postmono check` reads the `[lanes]` table too, so a table `lanes` would refuse fails its own pull request.

`lanes.json` also carries:

- `policy_digest`: the digest of every value `lanes` reads from the policy, the `[lanes]` table and `[units] glob` and `ids`, so an edit to any of them changes it. A built model gives the same digest as the policy file it was built from.
- `evidence_read` and `evidence_missing`: the evidence the change's answer and the universe consulted, and the part of it that was unknown. A caller that can produce a missing fact runs the producer and `lanes` again.
- `tripwires`: each file a tripwire claims, with the refs it claims. A `languages` domain shows as the ref the file maps to, or `widen`. A tripwire's consumers show as `consumers:<fact>` after its own refs, and as `widen` alone while that fact is unknown.
- `postmono_version`: the version of the postmono package that wrote the file, or null when its package metadata cannot be read. It is there for audits, such as telling which version claimed a change's lanes; no decision reads it.
- With `--per-file`, `files`: each file's claim alone (the universe when it widens, `unknown` without one), and `per_file_evidence_missing`, the evidence those single-file runs found unknown as well.

The `watched` evidence is Hoglint's format 2 `watched` answer as it writes it, read with pick's reader (`WatchedAnswerReader`) in its lane reading: a missing head, `dirty` not false, or a head other than `--head` reads as unknown; an incomplete answer, or a group without a closure, isolates no unit but keeps the graph; an unreadable graph keeps the isolated units.

Every other **lane fact** shares one envelope, and a missing file, another `format` or `kind`, `complete` not true, or a `head` or `base` stamp other than `--head` or `--base` reads as unknown:

```json
{
  "format": 1,
  "kind": "crates",
  "producer": "...",
  "head": "<sha>",
  "base": null,
  "complete": true,
  "problems": [],
  "data": { "crates": [{ "name": "core-lib", "dir": "core", "binding": true, "binds": ["node"] }] }
}
```

`data` per kind: `names` `{"names": [...]}`; `crates` as above, where each crate may also carry `binds`, the binding kinds it builds, and a crate that names one without `binding` true makes the fact unknown; `lane_map` `{"files": {path: [lanes]}, "packages": {name: [lanes]}}`; `linked` `{"dirs": {dir: [packages]}}`; `globs` `{"units": {unit: {"include": [...], "exclude": [...]}}}`, where a glob with more than two wildcards (`*`, `**` or `?`) makes the fact unknown, since each one multiplies the matching work; `languages` `{"files": {path: [languages]}}`; `files` `{"files": [...]}`; `reached` `{"lanes": [...]}`; `crates_affected` `{"crates": [...]}`; `consumers` `{"consumers": {path: [paths]}}`, where a key covers itself and every path under it, and a key or a consumer that is no repo path makes the fact unknown.

A fact without a `head` or `base` stamp is read without that comparison, unless `--require-stamps` is given.
With `--require-stamps`, `lanes` resolves `--head` and `--base` to full SHAs as `pick` does, and a fact without a `head` stamp reads as unknown.
A `reached` or `crates_affected` fact also needs a `base` stamp then, since its producer compares the two revisions and its answer holds for one diff only.
Every other kind describes the head tree alone and needs only `head`.
The file list names no revision, so `--require-stamps` needs both `--head` and `--base`.

A file that the `lane_map` leaves out claims only its owner lane, so the engine trusts the map to be right in full.
The map reads as unknown, so every file the partition places and every file in a linked package claims every partition lane, when one of its lane sets is empty or names a lane outside `[lanes.partition] lanes`, or when a file whose owner names a lane leaves out that lane.

## Path gates

A CI path gate is a path list that decides whether a CI job starts: a workflow trigger's `paths` and `paths-ignore`, or one output of a paths-filter step.
Nothing updates a gate when code moves, so a gate that names an old path stops starting its job with no error.
`postmono gates` checks the gates of a repo's workflows and composite actions, in GitHub Actions syntax as GitHub Actions and Depot CI run it, against the files git tracks under `--root`, from the policy's `[gates]` table.
It prints one line per finding, `<file>: <place>: <message>`, then a count, and exits 1 when a blocking check found anything: every check, unless `[gates] blocking` names some, and then the others only warn.
`--json` prints `{"blocking": [...], "checks": [...], "findings": [...], "warn_only": ...}` instead, each finding with `check`, `source`, `location` and `message`.
`--warn-only` prints the same and exits 0 whatever `blocking` says, so a repo can roll the checks out before they block.
`--sparse <workflow>:<job>` checks nothing and prints a non-cone sparse set for a job that a `[[gates.sparse]]` rule names, one entry per line, or `{"workflow": ..., "job": ..., "entries": [...]}` with `--json`; see `[[gates.sparse]]` below. A job without such a rule exits 2.
`--list-inputs` checks nothing and prints what the command reads, one per line, or `{"inputs": [...]}` with `--json`: the policy file, the `workflows` and `actions` globs, each filters file a step names, each `[[gates.globs]]` file, and `**/Cargo.toml` while `crate_closure` runs. A CI step that runs `gates` only for some changes can check its own trigger list against them. A filters file added later is named in a workflow, which a glob there already covers. The list is not the whole input, though: the checks also read which files git tracks, so a change that only adds or deletes files elsewhere can make a glob dead or leave a file uncovered. A step that starts only on these paths reports such a finding on the next change that does touch one.

CI files are YAML, which the standard library cannot read, so `gates` reads them with PyYAML, PostMono's one dependency.
The planner modules do not import it.
A tracked file it cannot read or parse exits 2, a `Cargo.toml` included while `crate_closure` runs, since a manifest it skipped would drop its crate's edges.
It reads YAML as GitHub Actions, Depot CI and the paths-filter actions do, where only `true` and `false` are booleans, so a filter output named `off` or a path named `yes` keeps its name.

The checks:

- **`dead_globs`.** Every glob of the workflow triggers, the paths-filter outputs, the filters files the steps name, the sparse sets of the `actions/checkout` steps, the policy, and the `[[gates.globs]]` files must anchor on a tracked path. The anchor is the fixed path in front of the first segment with a wildcard; a glob whose first segment is already one, such as `**/tox.ini`, is never dead, and a negation or a `${{ }}` expression is not checked. A trigger glob with braces or an extglob group is a finding too, since a trigger reads those characters literally. The policy's globs come from the parsed policy, every list that the readers read, `[lanes]` and each plan included, so a key added later is checked without a list to update. A plan that names its own `[model]` builder is left out, since its derived lists exist only in its built model.
- **`crate_closure`.** A gate that names a Cargo crate must start for the local crates it depends on. A glob names a crate when it anchors on a directory whose `Cargo.toml` has `[package]` and matches that file. The dependencies are the `path` and workspace `path` dependencies, dev, build and target tables included, at any depth. A dependency counts as covered when the gate starts for one of its own tracked files, not those of a crate nested in its directory, for every change type that starts it for the crate's `Cargo.toml`.
- **`filter_coverage`.** For each `[[gates.coverage]]` rule, the named outputs of a workflow job's paths-filter steps must, together, start every tracked file that the rule's policy globs admit, for every change type. An output that contains a policy glob passes without reading files, so a file added under the glob later is covered too; an output glob with a `**` inside braces, at any depth, is checked file by file, since picomatch reads it more narrowly than its expansion. A rule that names a workflow, job or output that is not there is a finding.
- **`sparse_anchors`.** A sparse set entry without `sparse-checkout-cone-mode: false` is a directory from the root. With it, git reads each entry as a `.gitignore` pattern, the last match winning: an entry with a slash at its start or in its middle starts at the root, and one without, such as `proto/` or `package.json`, matches at any depth. Such an entry is a finding when the set checks out a tracked path through it below the root, since it was often written for the root alone. `/proto/` keeps the root one, and `**/package.json` says that every depth is meant.

- **`sparse_coverage`.** A job's gate says when it runs, and its sparse set says what it reads. Both state one fact by hand, and they drift: a file the job reads but whose change does not start it can break the job with no run to show it. For each `[[gates.sparse]]` rule, every tracked file that one of the job's non-cone sparse sets checks out, in its own steps or in a local composite action it runs, at any depth, must start the job's gate for a modification, unless the rule's `tooling` admits it. The finding names the entry that checks the files out, as git decides it, with their count and the first one. A job with a cone-mode set is a finding, since cone mode checks out every file at the root, and so is a job with no sparse checkout, or with a checkout of this repository that has no sparse set, whatever its `path`, since that checks out every tracked file. A rule that names a workflow, job, output or trigger that is not there is a finding too. Many jobs check out files on purpose that do not start them, such as root files, so the check reads only the jobs that a rule names.

For `dead_globs`, a sparse set entry is dead when its literal anchor is no tracked path: the entry from the root up to its first segment with a wildcard or a backslash, `.` segments dropped. Git reads every other character as text, braces and `+` included. An unanchored entry has no anchor and is never dead, as a gate glob that watches for a file that may not exist yet, and neither is a negation or `.`, the repo root in cone mode. Cone mode is on only when `sparse-checkout-cone-mode` reads `true` in any case, or is empty, as the action reads it. Not read: an entry with a `${{ }}` expression, a step whose `repository` names another repository, and a step whose `ref` names another revision, such as a tag, whose tree may still hold a path HEAD lost. A `ref` of `github.sha`, `github.ref`, `github.head_ref` or the pull request head is read.

The `[gates]` table:

```toml
[gates]
# The checks to run. Default: all five.
checks = ["dead_globs", "crate_closure", "filter_coverage", "sparse_anchors", "sparse_coverage"]
# The checks whose findings exit 1; the others only warn. Default: every check that runs.
blocking = ["filter_coverage"]
# Tracked files to read as workflows and as composite actions, as policy globs. These are the defaults: GitHub Actions
# reads .github/, Depot CI reads .depot/.
workflows = [".github/workflows/*.yml", ".github/workflows/*.yaml", ".depot/workflows/*.yml", ".depot/workflows/*.yaml"]
actions = [
  ".github/actions/**/action.yml",
  ".github/actions/**/action.yaml",
  ".depot/actions/**/action.yml",
  ".depot/actions/**/action.yaml",
]
# Step keys whose value is a list of steps, read as the steps in it. The default: `parallel`, which GitHub Actions and
# Depot CI run side by side, and Depot CI's `sequential`, a group inside it.
step_lists = ["parallel", "sequential"]

# A copy of the paths-filter action. dorny/paths-filter is always known, read by its predicate-quantifier input.
[[gates.filters]]
uses = "./.github/actions/paths-filter"
quantifier = "veto"
# The input `shared-filters` names a YAML file whose `filters` key holds more filters for the step.
filter_files = { shared-filters = "filters" }

# Another tool's file of path globs: each key is a dotted path, and a list on the way applies the rest to each item.
[[gates.globs]]
file = "tools/rules.toml"
keys = ["rule.globs"]
base = "tools"

[[gates.coverage]]
workflow = ".github/workflows/ci.yml"
job = "changes"
outputs = ["migrations"]
# backend: ${{ steps.filter.outputs.backend == 'true' || steps.filter.outputs.prompts == 'true' }}
job_outputs = ["backend"]
covers = ["[admit] paths", "[admit] runtime"]
paths = ["pytest.ini"]

# The job `build` checks out only files that start the outputs of job `changes` or the workflow's pull_request trigger.
[[gates.sparse]]
workflow = ".github/workflows/ci.yml"
job = "build"
filter_job = "changes"
outputs = ["backend"]
job_outputs = []
trigger = true
tooling = [".github/actions/paths-filter/**", "pyproject.toml"]
```

- **`workflows` and `actions`.** Both CI systems run the same syntax, so a Depot CI workflow under `.depot/workflows/` reads as a GitHub Actions one does, and a step names a local action by its repo path either way, such as `uses: ./.depot/actions/paths-filter`. A composite action's own paths-filter steps are gates of the action, reported at its `action.yml`; a workflow step that uses the action is not followed into it. A repo that keeps its CI files elsewhere sets both keys.
- **`[[gates.filters]]`.** `uses` is the action as a step names it, with or without `@<version>`; a step whose `uses` no entry names is no paths-filter step. A copy that both trees carry, such as `./.github/actions/paths-filter` and `./.depot/actions/paths-filter`, needs one entry per path. `quantifier` is how an output's entries combine: `some`, as dorny does by default, where one entry that holds is enough and a `!` entry holds for every path it does not match; `every`, dorny's `predicate-quantifier: every`, where each entry must hold; or `veto`, for a copy where one include must match and any matching `!` entry vetoes. Without it, the step's `predicate-quantifier` input decides, as in dorny. `filter_files` maps an input that names a YAML file of more filters to the key that holds them there, `""` for the whole file; the file's outputs join the step's own, which win over a file's of the same name. As in dorny, a `filters` input that is one line without a colon, once trimmed, names a filters file too. A filters file is read once, however many steps name it, and its findings are reported at the file. A file the repo does not track gives no outputs, and `dead_globs` reports the step that names it, a directory too.
- **`[[gates.globs]]`.** `file` is a tracked TOML, JSON or YAML file, read by its suffix, `keys` the dotted paths to its globs, and `base` the directory they start from, the repo root by default. A file the repo does not track, or a key that holds no glob, is a `dead_globs` finding.
- **`[[gates.coverage]]`.** `workflow`, `job` and `outputs` name the outputs, any of which may start a file; they are the outputs of every paths-filter step of the job, a later step's over an earlier one's. `job_outputs` names outputs of the job itself instead, for a job that later jobs start on: each counts as the filter outputs its `${{ }}` expression reads, as `OutputExpression` reads it, and one it cannot read is a finding. A rule needs `outputs`, `job_outputs` or both. `covers` names policy glob lists by their label, the table and key, such as `[admit] paths`, `evidence 'schema' triggers` or a plan's `[plans.rust] [admit] paths`. `paths` lists more globs, read as the policy reads them. A rule needs one of the two.

- **`[[gates.sparse]]`.** `workflow` and `job` name the job whose `actions/checkout` sparse sets are checked. Its gate is `outputs` and `job_outputs` of the paths-filter steps of `filter_job`, `job` by default, read as a coverage rule reads them, and, with `trigger = true`, the `paths` and `paths-ignore` of the workflow's `pull_request` trigger. A file starts the job when one of them starts for it. A rule needs at least one of the three, and `filter_job` needs an output. `tooling` lists policy globs for files the job checks out to run, such as the local paths-filter action, whose change need not start it. A job has one rule.

  `--sparse <workflow>:<job>` prints a set from the rule. Git lets the last entry that matches decide, so the gate's positive globs come first, then its negations as `!` entries, then the `tooling` globs, and last each local action directory the job runs (`uses: ./<directory>`), with the local actions those composite actions run in turn. A directory under the `path` that a checkout of this repository puts it in, as `./repo/.github/actions/setup` after `path: repo`, is read from the repo root. So a negation of the gate does not remove a tooling file or an action. A gate glob becomes an entry anchored at the root: a trailing `/**` becomes the directory, as `/lib/`, and any other glob gets a leading `/`. A tooling glob keeps its trailing `/**` and an action directory gets one, as `/.github/actions/setup/**`, since a negation such as `!/**/*.yml` decides at each file, where only an entry that matches the file overrides it. A filter glob's braces expand to one entry each, and a gate with no positive glob gives `/*`, every path. A glob that git may read otherwise, such as a trigger glob with `?`, `+` or a `**` inside a segment, or a filter glob with a class, group or extglob, is printed after a `# check:` line that says why, which git reads as a comment. So is a negation that may remove a file the gate starts: one under the `some` quantifier, where a `!` entry adds paths, one that a later trigger glob adds back, one of a gate with more than one part, a filter entry limited to some change types, as `deleted: '!src/old/**'`, one whose last segment has a wildcard, as `!src/*`, which git also matches with directories and so removes every file below them, and a `tooling` negation, which comes after the gate's entries. The set may check out more than the gate starts, such as a file in a directory a negation removes that an include matches again deeper down, so run `gates` on it before relying on it.

A built model carries `[gates]` over from the policy file like any other table, so `postmono gates --model <file>` checks the built policy's globs.
A finding in them names `postmono.toml` under `--root`, when it is there, since the model is a build output and its globs come from that file.
Like the rest of the policy, a key that `[gates]` does not know is refused.
A repo can adopt the gates alone: a policy file that holds `[gates]`, with or without `[plans]` and `[check]`, and no table the planner reads is a valid policy for `gates`, with no glob lists of its own beside its plans', so a coverage rule there names `paths` or a plan's lists. `pick` and `check` still refuse it without `--plan`.
The planner does not read `[gates]`, so it changes no plan and no `policy_digest` beyond the bytes of the policy file.

## Checking the policy

`postmono check` refuses a policy that the planner could not honor:

- an unknown kind, group, stage or `unless_triggered` reach source;
- a row whose `later` is its own stage, and a row whose `later` stage would defer one of the row's kinds again, with or without a full pass, a target that passed, a `[shared]` change or a triggered reach source;
- a `[run_all]` path, an `[[inputs]]` path or a reach trigger that `[admit]` never admits, since rules only see admitted files. A path without wildcards must be admitted itself; a glob must overlap an `[admit] paths` or `runtime` glob, and excludes and `start_only` are not checked for it;
- a second graph or links evidence source, since `pick` reads only one of each;
- a key it does not know in any table or row, since a misspelled rule or row condition would read as absent, and a value of the wrong type;
- a glob that, less a leading `!`, is not a relative path spelled as git spells one: no leading `/`, and no empty, `.` or `..` segment. `[units] glob` takes no `!` pattern;
- a `[lanes]` or `[gates]` table that `lanes` or `gates` would refuse, and a `[check]` table with an unknown key or a value of the wrong type;
- `[units] independent` beside a graph evidence source, `[shared]` paths, `[[imports]]` rows, a `contract = true` input or a reach source that walks importers;
- `walk_importers` on a source that is no reach, or on a reach in a policy with no graph evidence source;
- `covers` on a source that is no selector, or on a selector that no target takes its subset from;
- an `unless_outside_units` value that is not `true`, `false` or `"unselected"`, and a row with `"unselected"` that names a group whose selector has no `covers`, or a kind other than `outside_selector`, `test_cascade`, `unit_cascade` and `model_cascade` (`"*"` included);
- a `[plans]` entry that is no table or has no plain lowercase id, and, without `--plan`, any plan that names no builder and that `--plan` would refuse.

With `--root`, it also refuses an `[[inputs]]` or `[[imports]]` row that names a unit with no directory, and a `[units] ids` entry whose directory is no unit.
It also reports, on standard error, what the policy names that no file git tracks under `--root` needs:

- **An unmatched glob.** Each glob of `[admit]`, `[units] tests`, `models`, `data` and `tests_beside`, `[shared]`, `[run_all]`, `[[inputs]]`, the suites' `empty_ok` lists, the selectors' `covers`, the evidence triggers and `[lanes]` that matches no tracked file. Such a glob is often a path that a rename or a deletion left behind, and an admitting or claiming glob that drifted from its files stops seeing them. A `!` pattern counts only when it has no wildcard: after a rename the list takes the file it kept out. One with a wildcard may keep out files that do not exist yet.
  In `[lanes]`, that is every path of a tripwire, a path rule (`fallback_paths` too), `[lanes.partition]` and `[lanes.units]`, each `root` and each alias prefix. A `root` and an alias prefix must hold a tracked file; they are compared as text, not as globs. The globs match whole paths, as `lanes` matches them, so `"web"` does not match the files below `web/`: it is there for a file or a submodule in the directory's place. A lane path that names a directory with a tracked file in it therefore counts as matched. A tripwire's globs are matched with each file after its alias, so one that names the aliased copy of a directory matches nothing. Every other glob is matched with the file as changed.
- **A shadowed lane row.** A tripwire or a path rule that never decides a file, since the rows above it take every path that its own globs can match. The finding names the row that takes each glob. It is reported only when it holds for every fact, unit and change, and for files to come: a row that may pass a file on takes nothing, such as a row with `if_target`, `from` or `unavailable = "next"`, the kinds `add`, `linked` and `crate`, or a tripwire with `consumers` and no `lanes`. So a last row such as `lib/**` below a row per directory of `lib/` is no finding, even while those rows take every file of today.

The findings warn and exit 0, unless the policy's `[check]` table makes them fail the check:

```toml
[check]
# Whether a finding exits 1. Default: false, so each one is a warning.
blocking = true
unmatched_ok = [
  # The rules are .yaml today; a .yml one must claim the same lanes.
  "rules/**/*.yml",
]
```

`unmatched_ok` lists the globs that match no tracked file on purpose, spelled as the policy spells them, the `!` included; a TOML comment gives the reason. An entry excuses its glob in every list that holds it, in the plans too, and says nothing about shadowed rows or about `postmono gates`.
An entry that excuses nothing is a finding itself: its glob now matches a tracked file, or no checked list holds it. A run with `--plan` reads one plan's lists alone, and a plan with a `[model]` builder of its own has lists that this file does not hold, so in both cases a glob that no list holds is not reported.
The table covers the plans too, so a plan has none of its own, and a built model carries it over from the policy file. With `blocking`, a `--root` whose tracked files git cannot list exits 2, since nothing was checked.
`pick` runs the same checks, apart from the `--root` one, so a policy that `check` refuses writes no plan.

## Edge cases

### Joining files

Some files count only beside another change, such as vendored files inside a unit.

- A changed file that matches `[admit] joins` and is not admitted starts nothing.
- Once another file started the plan, it is placed like an admitted file, with or without a `[shared]` change. So a `[shared]` file added to a diff never takes away what a joining file asks for.

### Test cascades

A `test_cascade` needs every changed unit file to be a test file or to match `[units] tests_beside`, the files that may change beside tests, such as docs.
A link's path is judged by the changed paths it stands for, and a `contract = true` input counts as code whatever its name.
Otherwise the test files cascade like code.
Without a `[shared]` change in the diff, it also needs at least one changed unit file that is a test file, and every changed file of the diff, admitted or not, to be a unit's test file or to match `[units] data` or `[units] tests_beside`.

### Deleted files

The graph describes the head tree, so no edge names a deleted module's importers.
When the plan walks importers, a deleted file under a unit directory that the graph covers makes every unit `uncertain`, admitted or not. For a `watched` answer with `covers`, a file its exclusions leave out counts too, since other files can still import it.
Without a walk a deletion widens nothing, as in a policy of [independent units](#independent-units).

### Links

A changed path that a links evidence pair names as a target, or a path under one or a directory above one, also counts as a change at the link's path (`link` plus the part under the target), whether or not it is admitted.
That path is placed like an admitted file, with two differences:

- `[units] data` does not stop its cascade.
- A link inside an isolated unit makes the unit `changed` and nothing more, unless the graph evidence names the link's path in the unit's `watched` list, which makes it a contract change. The policy's rules still match the link's path, so an `[[inputs]]` row that names it gives its readers their obligations, and a `contract = true` row reaches their importers.

### Shared changes without a usable graph

A `[shared]` file makes every unit `uncertain` when no usable graph exists: no graph evidence is configured, or the file is missing, malformed, incomplete or names a unit with no directory.
Only the graph can say which units the change reaches.

### Empty subsets

A `[shared]` file whose trusted selector selects no test for a suite is `uncertain` for every target, unless the suite's `empty_ok` explains the empty answer.
It does when every changed `empty_ok` file still exists, the selector sees cascades, and every other changed file belongs to a unit or matches the suite's `empty_ok_beside` without being admitted.

### Selector files that read as unknown

A producer writes `not_run` only for a run that would otherwise give an `ok` answer that sees every cascade, requests no full run and names nothing, because no changed file can be in the selector's answer.
A selector that cannot answer writes `failed`, never `not_run`, even when no changed file could be in its answer.
An answer blind to cascades or with a full-run request is not `not_run` either: the producer writes it as it is (`sees_cascades: false`, or the `full_run` reasons) or as `failed`.
A `not_run` file with `sees_cascades` other than true, or a non-empty `full_run`, `subset` or `units`, contradicts its status and reads as malformed (`failed`).

A list field that is not a list of strings makes the whole file unknown, so the plan widens as if it were missing.
So does a `subset` key that is no variant of a suite whose `subset_from` names this selector.
So does a `subset` entry that is no repo path, such as an empty name, since it would stand for a selected test that does not exist.
A trusted answer whose `units` names a unit with no directory reads as `failed`, since it may have meant a unit it left out.
A suite counts only the files under its own variants, so a selector that several suites share can leave one of them with an empty selection.

## Rules kept from a replaced planner

Several rules above match the planner that a policy replaced, so that a replay against that planner can prove the policy runs at least what it ran.
Parity alone is no reason to keep a rule once that planner is gone.
Each rule below has the reason it holds on its own, or the condition under which it has to be decided again.
A rule that widens is safe by the trust rule and only costs runs. A rule that narrows rests on the reason in the table.

| Rule                                                                                                                | Effect  | Reason it holds without parity                                                                                                   | Decide again when                                                                                     |
| ------------------------------------------------------------------------------------------------------------------- | ------- | -------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| A link outside an isolated unit's `watched` list makes the unit `changed` and nothing more                           | narrows | The graph says code outside an isolated unit reads only its `watched` files, so no other unit reads the link                      | The graph producer stops listing links it follows in `watched`                                         |
| Beside a `[shared]` change, test files cascade as `test_cascade` without the whole-diff check                         | narrows | Weak. Another unit's code does not import test files, and a selector that sees cascades follows the tests that do                  | The replaced planner is retired: apply the whole-diff check with or without a `[shared]` change        |
| An empty selection counts as complete when every changed file is `empty_ok`, a unit file or `empty_ok_beside`         | narrows | The selector follows imports out of each `empty_ok` file, so an empty answer means no test imports one                            | A selector stops following imports for those paths                                                    |
| A `[shared]` change walks the importers of every changed unit file, and of no unit when it reached none              | widens  | Safe; costs runs                                                                                                                 | The policy wants to narrow the walk to declared inputs, as a decision of its own                       |
| A start-only file stops an empty selection from counting as complete                                                 | widens  | Safe; costs runs                                                                                                                 | Same                                                                                                  |
| A deleted unit file, or a changed `watched` test file, counts as a contract change of an isolated unit              | widens  | The graph describes the head tree, so it cannot clear a deleted file, and a `watched` test file is read from outside the unit     | Never: holds on its own                                                                               |
| A missing or failed selection keeps every cascade `uncertain`, after a full pass too                                 | widens  | An answer that is not there narrows nothing                                                                                      | Never                                                                                                 |
| A unit cascade whose trusted subset is empty for `subset_needs` becomes `uncertain`                                  | widens  | An empty subset can come from a selector that read no changed file, so it says nothing about the cascade                          | Never                                                                                                 |
| A `[shared]` change without a usable graph makes every unit `uncertain`                                              | widens  | Only the graph says which units the change reaches                                                                               | Never                                                                                                 |
| `[units] data` does not stop the cascade of a link's path                                                            | widens  | A link's target can be read as code from where the link sits                                                                     | Never                                                                                                 |

## Writing an adapter

PostMono owns the planning rules and the readers for formats that many repos share.
Everything that knows a particular repo lives in that repo:

| Concern                                                                                                                | PostMono (this package) | The repo (its `postmono.toml`, adapter, producers and CI)     |
| ---------------------------------------------------------------------------------------------------------------------- | ----------------------- | ------------------------------------------------------------- |
| Obligation kinds, the trust rule, stage deferral, the plan format                                                      | yes                     | no                                                            |
| The config check (every deferral lands in a stage that runs it)                                                        | yes                     | no                                                            |
| Unit globs, paths, stage names, suite and variant names                                                                | no                      | yes, as data in `postmono.toml`                               |
| Which stage the current run is (events, labels, kill switch, history)                                                  | no                      | yes: the job that holds the tokens writes `facts.json`        |
| Reading formats many repos share (workflows in GitHub Actions syntax, paths-filter steps, Cargo manifests, uv sources, pytest configs, pnpm lockfiles) | yes                     | no                                                            |
| Which CI files to read, and how the repo's paths-filter copies combine entries                                         | no                      | yes, as data in the `[gates]` table                           |
| Which uv project's local packages count as code                                                                        | no                      | yes: the adapter calls `UvSources` and admits what it returns |
| Reading a source only this repo has (its test config, its CI job matrix)                                               | no                      | yes: a reader in the adapter                                  |
| Evidence production (import graph, test selector, reach scans)                                                         | no                      | yes: each producer writes its documented format               |
| Scheduling, sharding, running, outcome scoring                                                                         | no                      | yes                                                           |
| Comparing two engines before an upgrade                                                                                | yes: `postmono compare` | yes: which two engines, and each side's policy                |

A repo that adopts PostMono:

1. Writes `postmono.toml`, and runs `postmono check` on it in CI, so a broken policy fails its own change.
2. Writes one producer per evidence source, in the formats above, into a fresh directory outside the checkout. A producer that fails writes no file, so the plan widens.
3. Writes `facts.json` from the job that knows the stage.
4. Runs `pick`, and runs everything when `pick` exits nonzero or writes no plan. PostHog's adapter README shows one such job in [How it runs in CI](https://github.com/PostHog/posthog/blob/master/tools/postmono-posthog/README.md#how-it-runs-in-ci).
5. Schedules the plan's work, and makes sure that each `later` stage really runs.
6. Adds a `[gates]` table and runs `postmono gates` in CI, with `blocking` set to the checks whose findings are cleared. This step needs none of the others, so a repo can start with it, in a policy file that holds only `[gates]`.

### Policies built from the repo

Some lists in a policy repeat what the repo already states elsewhere, such as the test file names in a pytest config, or the local packages that a `pyproject.toml` installs.
A list the repo states nowhere else is a decision, and belongs in `postmono.toml`.
A repo can keep only its decisions in `postmono.toml`, add a `[model]` table with `builder = "<command>"`, and let that command write the full policy as JSON, the model.
`pick` and `check` then take `--model <file>`.
They refuse such a policy file without `--model` and name the builder, because its derived lists would read as empty and the plan would run nothing.
The builder holds for the main tables only: a `[plans.<id>]` table reads without it, and names its own builder when it needs one. See [Plans](#plans).

The builder is the adapter.
PostHog's adapter, [`tools/postmono-posthog`](https://github.com/PostHog/posthog/tree/master/tools/postmono-posthog), is one example; it also fills `[units] testless`.

### Helpers for an adapter

An adapter often needs a check that PostMono already makes, such as whether a builder's glob can cancel another, or which units a lib change reaches.
`postmono.adapters` exports those checks, so the adapter calls them and its answers cannot drift from the core's.
A minor release keeps these names and what they answer; any other module of the package may change in any release.
Installing PostMono adds one package, PyYAML, and `postmono.adapters` imports no third-party package, so a script that otherwise runs on the standard library alone can depend on it.

- **`is_repo_path(path)`.** Whether `path` is spelled as git spells a repo path: relative, with no empty, `.` or `..` segment. The policy refuses any other path, because it would match nothing.
- **`is_under(path, directory)`.** Whether `path` is `directory` or a path inside it, compared as strings.
- **`GlobOverlap(left, right).exists()`.** Whether one path can match both globs. `**` spans directories and a `[...]` class counts as any one character, so it can answer yes when no path fits both, never no when one does.
- **`GlobContainment(outer, inner).holds()`.** Whether every path that `inner` matches, `outer` matches too, with `**` spanning directories as `GlobSet` reads it. It answers yes only when it can show it: a `[...]` class in `outer` or a `**` inside a name gives no, so the adapter falls back to checking files.
- **`ImportGraph(imports).importers(units)`.** Each unit that imports one of `units`, directly or through other units, with its shortest hop count. `imports` maps each unit to the units it imports. The `units` themselves are left out, even on a cycle.
- **`UvSources(load, pyprojects).directories(project)`.** Each repo directory that the uv project in the directory `project` (`""` for the root) installs from the checkout through `[tool.uv.sources]`: a `path` source, relative to the pyproject.toml that names it, or the workspace member a `workspace = true` source names by its `[project] name`, compared as PEP 503 does. `git`, `url` and `index` sources are skipped. Each directory found is read in turn, so the local packages of a local package count too, and a workspace member gets its workspace root's sources as well, as uv applies them; a project the closest workspace does not list, or excludes, belongs to no workspace. Every entry counts, whether or not the project lists the dependency. `load(path)` returns the parsed pyproject.toml at a repo path, or None when there is none, and is called once per path; `pyprojects` lists the repo's pyproject.toml paths, for a member glob such as `packages/*` or `packages/**/app`, where `**` spans any number of directories as in uv, which is refused without it. A `project` or source outside the repo, a source with no path, or a member that names no project raises `UvSourcesError`, which the adapter reads as unknown.
- **`WatchedGraphReader(head, base).read(file, data)`.** The parsed `watched` answer (format 2) as a `WatchedGraph`: `imports`, each group's imported groups, and `isolated`, the groups that pass the level. It requires what `pick` requires of the whole answer except `covers` (see [Graph evidence](#graph-evidence)): clean, complete, a closure for every group. It also requires the `head` stamp, and a `base` stamp only when the answer carries one. Anything less raises `WatchedGraphError`, which the adapter reads as unknown.

### Reader helpers

`postmono.readers` reads the source formats that many repos share, for an adapter that builds its policy from the repo ([Policies built from the repo](#policies-built-from-the-repo)).
Each module reads one format family and may name that format and its tools, never a repo; `readers/workflows.py` reads CI workflows as text, so it names GitHub Actions and Depot CI.
The planner does not use the package, and it imports no third-party package, nor the path gates.
Its `__all__` is public on the same terms as `postmono.adapters`.

A reader that cannot read its whole source raises `ReaderError`, so the adapter writes no model and its caller runs everything. A partial list would narrow.

- **`RepoSources(root)`.** The checkout at `root`: `tracked()` lists every path in git's index once, in its order, `tracked_set()` the same as a set, and `tracked_symlinks()` the ones whose mode is a symlink. `text(path)`, `toml(path)` and `ini(path)` read and parse a file of the work tree once, and `is_file(path)` and `link_target(path)` look at it. A file or a `git ls-files` it cannot read raises.
- **`literal_assignment(text, name, where)`.** The literal value of the first module-level `<name> = ...` in Python source, read with `ast` so no repo code runs, or `NOT_ASSIGNED`. A value that is no literal raises.
- **`PytestConfigReader(sources).read()`.** The root `pytest.ini` as a `PytestConfig`: `python_files` (pytest's default without one), `plugin_files`, the repo files that each `-p <module>` of `addopts` loads, found on `pythonpath`, `config_files`, every tracked pytest config with `pytest.ini` first, `root_conftest`, and `addopts` as written, for an adapter that refuses an option it cannot follow. `test_globs()` gives `**/<pattern>` per name pattern. A root without a `[pytest]` section, a plugin it cannot place, and a nested config with its own `python_files` over a file the root patterns match raise, since the root globs would misname those tests.
- **`TestlessUnits(python_files, test_directories).testless(parent, tracked, skipped, skipped_in_unit)`.** The units directly under `parent` that hold no test module the run collects, from the tracked paths. `skipped` lists subtrees, relative to `parent`, that the run does not collect, and `skipped_in_unit` directory names inside each unit. A `python_files` pattern with a `/` raises, since pytest matches it against the whole path. A unit with Python under a `test` or `tests` directory but no test module raises, since a new naming layout would read as testless.
- **`PytestTargets.from_words(runs, ignores, where)`.** The targets of each run of one pytest command, from its arguments, and the `--ignore=` subtrees the runs share. A target is a word that is no option and no value of an option such as `-k` or `--ignore` written without `=`, and every word after `--`. A word after an option the reader does not know may be its value, so it raises, as does a run with no target or a shared argument that is no `--ignore=`. `target_roots()` drops each target inside another, and `ignored_elsewhere()` names each ignored subtree no run targets, which must run in another job. `literal_words(text, where)` splits shell text into words, less a trailing comment, and refuses one that could expand, and `normal_path(word)` spells an operand as a repo path.
- **`PytestCommandLines(lines).targets()`.** The paths that lines of shell pass to pytest: the literal operands of each line that starts with `pytest `, and the words of a `NAME=(...)` array that such a line expands whole as `"${NAME[@]}"`, as its last assignment above the line sets it. Option values and comments are no targets, a word after an option it does not know counts as none, and an array whose assignment it cannot read expands to nothing. Any other operand with a `$` counts as no target, a shell operator such as `&&`, `;` or `|` ends the pytest command, and each line is read alone, so the list is never longer than what runs.
- **`UnitTreeReader(sources).read(glob)`.** For a `[units] glob` of the form `<directory>/*`, the `UnitTree`: the `parent` directory and the `link_targets` of each tracked symlink directly in it, with `<target>/**`, since a file loose in the parent loads for every unit. Another glob, or a link out of the repo, raises.
- **`ProtocOutputs(sources).by_source(roots)`.** Each `.proto` file under the directories `roots` that a tracked protoc output names, with those outputs: the files named `*_pb2.py`, `*_pb.ts`, `*_pb.js` or `*.pb.go` (not `*_grpc.pb.go`), whose header names the source as `# source: <file>`, `// source: <file>` or `@generated from file <file>`. Their siblings without a header, such as `_pb2_grpc.py` and `.pyi`, sit beside one that has one. An output whose source no tracked file has, by any path, is left out, since the checkout does not hold it. An output without the header, a source that is no relative path, and a source that some tracked file ends with but no single root holds, as a generator run with another include path writes it, raise.
- **`PackageInstalls(sources).consumers()`.** Each local directory a package manager installs from the checkout, with the manifests that install it, both sorted: each `<importer>/package.json` of the root `pnpm-lock.yaml` whose importer links the directory, directly or through another linked directory, and each tracked `pyproject.toml` whose uv project installs it, as `UvSources` reads it, for a package the project, or a local package it installs, names in its dependencies, optional dependencies, dependency groups, `[tool.uv] dev-dependencies` or `[build-system] requires`, since uv applies a source to nothing else. A directory without a project name counts for every project whose sources reach it. It names only the directories themselves, not the crates one of them is built from, so it is not enough for `[lanes.crates] consumers`. A lockfile without an importer or older than format 6, which writes importer links on one line, a link outside the repo, a uv source `UvSources` refuses, and a uv project that installs the repo root raise.
- **`PackageInstalls(sources).consumers_with_crates()`.** The answer of `consumers()`, and each local crate that an installed crate is built from with the same manifests: the answer of a `consumers` lane fact, for `[lanes.crates] consumers`. A binding crate often wraps a crate outside its own directory and sits outside the main Cargo workspace, where a tool that lists the affected crates of that workspace never names it. With `consumers()` alone, a change to the wrapped crate would then miss the lanes of the manifest that installs the binding. The crates of an installed directory are those with a tracked `Cargo.toml` at it or below it, and what they are built from is `CargoBuild(...).crates`. A crate that the package names in another way, such as a build backend's setting with a path outside the directory, is not found. An installed `Cargo.toml` without a `[package]`, a crate in the repo root, which no key can name, a tracked `Cargo.toml` that does not parse and everything `CargoBuild` refuses raise.
- **`CargoManifests(texts)`** and **`CrateGraph`.** The repo's `Cargo.toml` texts read once, for the build reader and the gate checks alike; see [Path gate helpers](#path-gate-helpers). `CargoManifests.tracked(sources)` reads every one the checkout tracks, and raises for one that does not parse.
- **`CargoManifests(texts).crates(root)`.** Every crate below the directory `root` as a `LocalCrate`, with its `name` and its `directory` relative to `root`, by manifest path: the crates of a `crates` lane fact, with `[lanes.crates] root` as `root`. A manifest without a `[package]` is no crate. A manifest that does not parse, a `[package]` without a name, two crates with one name, since the name is the lane, a crate in `root` itself, whose directory the fact cannot name, and a root with no crate below it raise.
- **`CargoBuild(manifests, configs).paths(packages)`** and **`.crates(packages)`.** What a build of the package directories `packages` compiles, with `.` or `""` for the repo root: `<crate>/**` for each of them with a `Cargo.toml`, the members a workspace root among them builds (its `default-members`, or every member when it has no `[package]`, glob members less `exclude`), and each local crate they reach through `path` and workspace `path` dependencies, build and target tables but not dev, then each `Cargo.toml` above those crates up to the closest workspace root, or only the root a `[package] workspace` key names, and `**/.cargo/config*`, since Cargo reads the configs above the directory it runs in and a change can delete or add one. `crates` gives the crate directories alone, `""` for the repo root, and refuses the same. `manifests` is a `CargoManifests` of every tracked `Cargo.toml`, and `configs` the text of every tracked `.cargo` config by repo path; `CargoBuild.tracked(sources)` reads both from the checkout. Unlike the gate checks it refuses what it cannot follow: a manifest or `.cargo` config that does not parse, a dependency or member outside the repo or without a tracked `Cargo.toml`, a workspace dependency with no workspace root above it, a `[package] workspace` key that names no tracked workspace root, a workspace root or a package outside any workspace with `[patch]` or `[replace]`, and a `.cargo` config above those crates with `paths` or `[patch]`.
- **`WorkflowText(path, text).job(name)`.** The lines of one job inside the top-level `jobs:` block, its key line first, comments kept, so a repo can mark a line for its own reader. A file with no such job, or more than one, raises. `indent_of(line)`, `is_content(line)` (not blank, not a comment) and `nested_lines(lines, start)` (every line nested under `lines[start]`) are the indentation reads it uses, for a marker reader of the repo's own.
- **`WorkflowConsumers(sources).consumers()`.** Each tracked file and local action directory that a tracked workflow (`.github/workflows/*.yml` or `.yaml`, the same under `.depot/`) or composite action (`action.yml` or `action.yaml` under `.github/actions/` or `.depot/actions/`) names, with the files that name it, both sorted: the answer of a `consumers` lane fact, for a tripwire's `consumers`. A file names the target of each `uses: ./...` step, a reusable workflow or an action directory, with a file under `.depot/` running `./.github/actions/<name>` from `.depot/actions/<name>`; each word of a line that is a tracked file, after a leading `./`, `/` or workspace prefix such as `$GITHUB_WORKSPACE/`; and in a `run:` value, each tracked file that a shell glob in it matches, with `*` and `?` inside one path segment. A `run:` value is read without its YAML quotes, and a quoted one that does not read as one YAML string raises. Its words count from the step's working directory, set by the step, the job's `defaults.run` or the workflow's, and also from the checkout root, since a command may `cd` there and `hashFiles` and git read paths from it. A working directory that is no literal repo path, such as `${{ matrix.dir }}`, could be any, so each word there names every tracked file it matches below any directory. It skips comments and the top-level `on:` block, whose paths say when the workflow starts, not what its jobs read. A glob a quote or brace touches names nothing, since the shell passes it to a tool as written, and so does a word that is a directory, since a lint or a checkout list would make every file below it a consumer. A word it cannot read as a path, such as `$SCRIPT`, names nothing, so the list is what the workflows name literally. A `uses: ./` target that is no tracked action directory or file raises.
- **`WorkflowInputsReader(sources).read(workflow)`.** What a workflow reads from the checkout besides the code it tests, as `WorkflowInputs`: `actions`, the directory of each local action a `uses: ./...` step runs, the actions those run included, with a workflow under `.depot/` running `./.github/actions/<name>` from `.depot/actions/<name>`; `compose_files`, each file `COMPOSE_FILE` or a `-f` or `--file` of `docker compose` names before its subcommand and each file their services extend; and `packages`, each `./` operand of `pip install` or `pip wheel` and each `npm ci --prefix` or `--prefix=` directory, with a command continued on the next line read whole. The commands of the local actions count as the workflow's. Each path is read from the working directory of the step that runs the command or sets `COMPOSE_FILE`: the step's `working-directory`, else its job's `defaults.run.working-directory`, else the workflow's, where an action step takes only its own. A path that is no tracked file or directory, an inline `extends:`, a compose `include:` in any form, a compose file that is a flow mapping, a `docker compose` whose global options continue on the next line or that names no file without `COMPOSE_FILE`, a governing `working-directory` that is no literal repo path (an expression other than `${{ github.workspace }}`, a block value, or a path outside the repo), and a shell word that does not split raise.
- **`parse_lockfile(text)`** and **`parse_workspace_globs(text)`.** A `pnpm-lock.yaml` as its `Section`s by name, or None for text pnpm never writes, and the `packages:` list of a `pnpm-workspace.yaml` as a block sequence; any other shape, such as a flow sequence, yields no globs, and a walk that then meets a link no glob names reads as unknown. The reader keeps the JavaScript semantics of the producer it was ported from (`postmono.readers.js`), and `readable_globs(globs)` refuses a glob with more than two wildcards.
- **`workspace_links(lockfile, importer)`.** Each workspace directory that the importer links, directly or through another linked directory, with the dependency names that reach it, or None.
- **`lockfile_reach(base, head, importer)`** and **`unchanged_lockfile_reach(head, importer)`.** What a change between two `LockfileSide`s (the parsed lockfile and the workspace file's text) reaches in one importer, as a `LockfileReach`: `everything`, when the workspace packages or any section outside the resolution change, or the `packages` of the importer, and of the root importer that it does not declare, whose resolution moved. None when either side cannot be followed. The second answers for a base with the same bytes, with one walk.

### Evidence helpers

`postmono.evidence` holds what an evidence producer shares, public on the same terms.

- **`StampedEvidenceWriter(base, head).write(path, data)`.** Writes `data` with the [stamps](#stamps) `base` and `head`, through a temporary file in the same directory, so the file appears only once its bytes are complete. A stamp that is no full commit id, or data that already carries one, raises `EnvelopeError`. `write_atomically(path, text)` is the write alone, and `FULL_SHA` the commit id pattern.
- **`LaneFactWriter(policy, out_dir, producer=, head=, base=None).write(name, read)`.** Writes the [lane fact](#lanes) `name`, with the file name and the kind that `[lanes.evidence]` of the policy file gives it, so a producer states neither again. `read` is a function that returns the fact's `data`. It returns "" when the fact is known. When `read` raises `ReaderError`, `OSError` or `UnicodeDecodeError`, or `postmono lanes` would refuse the data for that kind, it writes the fact with `complete` false and returns the problem, so the producer can print what a later run would only read as unknown. The check is the reader of `postmono lanes` itself, run on the written file. A `reached` or `crates_affected` fact also carries the `base` stamp. These raise `EnvelopeError` and write nothing: a `head` or `base` that is no full commit id, a policy whose `[lanes]` table cannot be read, a name `[lanes.evidence]` does not have, a `watched` fact, which has a format of its own, and a `reached` or `crates_affected` fact without a `base`. It writes only the facts it is asked for, so `out_dir` must be fresh for each run.
- **`AnswerStamper(writer, answers, evidence).stamp_all()`.** Stamps every `*.json` answer in the directory `answers` into `evidence` under the same name, and returns the names written. An answer that is no JSON object, or that carries its own stamp, is skipped and leaves no file, removing one an earlier run wrote there, so `pick` reads it as missing. It cannot know of an answer a producer never wrote, so the evidence directory must be fresh for each run. `write_answer(path, answer)` writes a plain answer for it.
- **`LinkReader(root).evidence(under)`.** The [links evidence](#links-evidence) for every tracked symlink inside the directories `under`: each hop of its chain, the real location of the link and of each hop, and the real path the chain ends at, with a symlinked directory resolved before a `..` after it and named too, since retargeting it moves the chain, without stamps. A dangling chain still names its missing file, and a path outside the checkout is left out. A failed `git ls-files`, a link that runs through the checkout root and a file system error other than a missing path raise `ReaderError`.

### Path gate helpers

`postmono.pathgates` is what [`postmono gates`](#path-gates) runs on, for an adapter that needs one check alone or reads its CI files its own way.
The planner does not use it, and it is the one module that may name a CI system; no module names a repo.
Its `__all__` is public on the same terms as `postmono.adapters`.

Every check is a function of values: the tracked files, the parsed workflows and the manifest texts that the caller reads.
The readers take each workflow as a YAML parser gives it, and a `GateSyntax` that says how the repo's CI files spell the gates.

Globs, in `postmono.pathgates.dialects`:

- **`PicomatchGlob(glob).match(path)`.** As a paths-filter action reads it: picomatch 4 with `dot: true`, braces and extglob groups. A class negates with `^` only, a class of plain characters such as `[id]` also matches its own text, a bare `(a|b)` is a group, a backslash escapes the next character, a path that spells the glob exactly matches it, a trailing `/**` also matches the directory it hangs from unless a `*` stands right before it, as in `src/*/**`, a `**` that is not a whole segment or that follows a group's `|` stays inside one directory, and a brace group without a comma, such as `{app}`, is literal text. A range such as `{1..3}` is literal text too, where picomatch reads a class, so such a glob matches less here. A glob that has no regex, such as `src/[z-a]/**`, raises `InputError`. A `!` negation matches nothing; the gate decides what it removes. `reads_as_globset()` says whether `GlobSet` reads the glob alike, which is what lets a check compare it with a policy glob by its text.
- **`GithubGlob(glob).match(path)`.** As GitHub Actions reads a trigger path, and Depot CI with it: `?` makes the character before it optional, `+` repeats it, and braces and parentheses are literal. `unsupported()` says why a glob written for picomatch matches nothing there.
- **`RustGlob(glob).match(path)`.** As the Rust `globset` crate's `Glob::new` reads it: `*` and `?` cross `/`.
- **`anchor(glob)`.** The fixed leading path up to the first segment with a special character in any dialect, or `""`.
- **`rebase(base, glob)`.** A glob written relative to the directory `base` as a repo path, or None when it leaves the repo.
- **`is_negated(glob)`.** A leading `!` that negates the whole glob, not an extglob group.
- **`Braces(glob)`.** `expand()` gives one glob per brace option, nested groups too; `matrix()` gives each combination with the option it picked from each group. Both share a budget of 256 alternatives and give the glob back whole over it.

Gates and readers:

- **`TriggerPaths(paths, paths_ignore)`** and **`FilterOutput(entries)`.** The two gate kinds. Each answers `fires(path, change_type)`, `excluded(path, change_type)` (the includes select the path but a negation removes it), `positive_globs()`, `alternatives(glob)` and `glob_matches(glob, path)` in its own dialect; `PathGate` names that protocol. Trigger globs apply in order and ignore the change type. An entry such as `{"added|modified": "src/**"}` matches only those change types, and `CHANGE_TYPES` lists the three types. An entry that is no glob, list or map of globs, such as a number, raises ValueError, as the action fails its step on one. A filter output's entries combine by its quantifier, one of `QUANTIFIERS`: `SOME`, the default of `dorny/paths-filter`, where one entry that holds is enough and a `!` entry holds for every path its glob does not match; `EVERY`, its `predicate-quantifier: every`, where each entry must hold; and `VETO`, for a copy of the action where one include must match and any matching `!` entry vetoes.
- **`GateSyntax(load_yaml, load_file, actions=(DORNY,), step_lists=())`.** How a repo's CI files spell the gates. `load_yaml` parses the YAML text of a `filters: |` block, and returns None for text it cannot read, so the step has no outputs of its own. `load_file` parses a filters file a step names, and returns None for a file it cannot find. `actions` are the paths-filter actions, as `FilterAction`s; the first that runs a step wins. `step_lists` are step keys whose value is a list of steps, such as a group a runner starts side by side; a step with one counts as the steps in it.
- **`FilterAction(uses, quantifier=None, filter_files=())`.** A paths-filter action as a step's `uses` names it, with or without `@<version>`. Its outputs combine their entries by `quantifier`; None reads the step's `predicate-quantifier` input as `dorny/paths-filter` does (`DORNY`), `some` without it, and raises ValueError for any value but `some` and `every`, which the action refuses. `filter_files` pairs an input that names a YAML file of more filters with the key that holds them there, `""` for the whole file. As in dorny, a `filters` input that is one line without a colon, once trimmed, names a filters file too.
- **`WorkflowReader(source, workflow, syntax)`.** One parsed workflow: `events()`, `jobs()`, `filter_steps()` (raises `InputError` for a step the action would fail, such as one with an unknown quantifier or entry), `job_filters(job)` (every output of the job's paths-filter steps, files included, a later step's over an earlier one), `gates()` (each trigger's `paths` and each output of a step's own filters, as `LocatedGate`) and `path_globs()` (every trigger and filter glob, and each filters file a step names, as `PathGlob`). `job_output(job, name)` is the text of a job output, and `job_output_filters(job, name)` the filter outputs it reads, by `StepOutput`, each resolved to the job's paths-filter step of that `id`; it raises `ExpressionError` for an output it cannot read or resolve.
- **`OutputExpression(text).step_outputs()`.** A job output value, one `${{ }}` expression, as the `StepOutput`s (`step`, `output`) whose `'true'` makes it `'true'`. It reads a disjunction whose terms are `steps.<id>.outputs.<name> == 'true'`, `(steps.<id>.outputs.<name> || '<default>') == 'true'`, `<condition> && 'true'` (the condition's terms count when it is such a disjunction; a condition that reads no step output, such as a label check, adds nothing), a comparison or `contains`-style call that reads no step output, and `steps.<id>.outputs.<name>` or a literal such as `'false'`, after which no term may read a step output. Anything else that reads a step output, such as `&&` between outputs, a negation or `!=`, raises `ExpressionError`, as does a term that could end the value with something other than `'true'`, since either could count an output that does not start the job.
- **`ActionReader(source, action, syntax)`.** The same for the steps of a composite action.
- **`FilterStep`.** One paths-filter step: `location`, `job`, `step_id`, `with_`, `filters`, `quantifier`, `files` (each `FilterFile` it names, with its filters), `own_outputs()`, `outputs()` (a file's outputs, then its own, which win), `gates()` and `path_globs()`.
- **`GateSources(workflows, actions, syntax)`.** Every gate of a repo's parsed workflows and composite actions, by repo path: `filter_steps()`, `filter_files()`, `gates()`, `sparse_checkouts()` and `path_globs()`, which holds the sparse set entries too. `filter_files()` keys each file's outputs by the file and a quantifier that a step reads it with. A filters file that several steps name is read once, its gates are checked once per quantifier, and its gates and globs are located at the file.
- **`CheckoutReader(source, step_lists).read(steps, job)`.** The `actions/checkout` steps with a sparse set in a list of steps, step lists spelled out, as `SparseCheckout`s: `location`, `cone` and `entries`. Each `SparseEntry` has its `pattern`, `negated`, `directory_only`, `anchored` and `anchor()`, the literal path git reads it from, `""` when it has none. `WorkflowReader.sparse_checkouts()` and `ActionReader.sparse_checkouts()` read every job and composite action, and `GateSources.sparse_checkouts()` collects them once.
- **`SparseCoverage(tracked).unstarted(checkouts, gates, tooling)`.** Each entry of a job's non-cone `checkouts` through which the job checks out a tracked file that the `GlobSet` `tooling` does not admit and that no gate of `gates` starts for a modification, as an `UnstartedEntry` with the `count` and the first such file. A file one of the sets checks out is checked out, and the entry that decides it there is reported. `GateSources.job_checkouts(workflow, job)` gives the sets, `WorkflowReader.trigger_paths(event)` the `TriggerPaths` of a trigger, or None without one, and `GateChecks(inputs).sparse_gates(rule)` the gates of a `SparseRule` with why any cannot be read.
- **`SparseSuggestion(gates, tooling, actions).lines()`.** A non-cone sparse set for a job, as `--sparse` prints it, with a `# check:` line before each entry git may read otherwise; `entries()` gives them as `SuggestedEntry`s with `entry` and `check`. `GateSources.job_checkouts(workflow, job)` gives what a job reads as a `JobCheckouts`: `actions`, the directories of the local actions it runs and of those that the composite actions among them run, each once and as repo paths; `sparse`, the sparse sets of the job and of those actions; and `full`, each `FullCheckout` of this repository without a sparse set. `WorkflowReader.local_actions(job)` and `ActionReader.local_actions()` give one level of actions, and `CheckoutReader.full(steps, job)` and `CheckoutReader.paths(steps, job)` the full checkouts and the `path` of each checkout of a list of steps.
- **`SparseIndex(tracked).loose_entries(checkout)`.** Each unanchored entry of a non-cone set through which the set checks out tracked paths below the root, as a `LooseEntry` with the `count` and the first such path.
- **`TrackedPaths(files)`.** The tracked files and every directory that holds one: `in`, `is_file(path)`, `files_under(directory)`, where `""` is the repo root, and `files_named(name)`.

Checks:

- **`GateChecks(inputs).findings()`.** What `postmono gates` prints, as `Finding`s with `check`, `source`, `location` and `message`, for the checks `inputs.settings` turns on. `GateInputs` holds the values: the `GateSettings` that `GateSettingsReader(labels).read(policy)` reads from `[gates]`, the `TrackedPaths`, the `GateSources`, the policy's glob lists and their file, the parsed `[[gates.globs]]` files and the `Cargo.toml` texts.
- **`DeadGlobs(tracked).findings(path_globs)`.** A `DeadGlob` for each glob whose anchor is no tracked file or directory, one per brace option that no combination keeps alive, and an `UnreadableGlob` for a trigger glob with braces or an extglob group. A glob with no anchor, a negation and a `${{ }}` expression are not checked. `PathGlob.base` is the directory a relative glob starts from.
- **`FilterCoverage(tracked).check(globs, outputs)`.** The files that the policy globs `globs` admit, read as `GlobSet` reads them, and that none of `outputs` starts for some change type, as `MissedFile`s in a `Coverage`. A glob that an output contains passes without reading files: an include without change types contains it, and, under `VETO`, each exclude that could veto one of its paths lies inside a `!` glob that follows it. An `EVERY` output is always checked file by file. Otherwise every tracked file the glob admits is checked, or the glob itself when it has no wildcard.
- **`CrateClosure(graph, tracked).gaps(gate)`.** For each crate the gate names, a `ClosureGap` for each local crate it depends on, directly or not, that the gate starts for on no tracked file, per change type, and whether a negation is why. A dependency that several named crates share is reported once per set of missing change types. A glob names a crate when it anchors on the crate's directory and matches its `Cargo.toml`.
- **`CargoManifests(texts)`.** From `postmono.readers.cargo`, which `CargoBuild` reads too. The repo's `Cargo.toml` texts by path: `graph()` gives the `CrateGraph` of `path` and workspace `path` dependencies, dev, build and target tables included, with the workspace a `[package] workspace` key names or else the closest one above. A manifest that does not parse reads as empty, and `unreadable` lists it, so a caller can refuse to check without it.
