# Changelog

## Unreleased

**A stage can defer the targets whose tests already passed on the head.** A stage row applied to its whole group,
so a caller that knew one unit's tests had passed on the commit under test could not leave that unit alone to a later
stage. The facts take a new key, `passed`, a list of targets. A stage takes a new list of rows, `after_pass`, and each
of its rows applies only to a target that `passed` names. The policy still says which kinds such a target defers and
to which stage. `postmono check` treats an `after_pass` row like any other row of a later stage, so an earlier stage
cannot send a kind to a stage whose `after_pass` row defers it again. `postmono explain` shows what a stage does for a
target that passed when that differs. Facts without `passed` plan as before, and a name in `passed` that is no target
defers nothing. See [Stage](REFERENCE.md#4-stage) and [facts.json](REFERENCE.md#factsjson).

## 0.8.0

**`postmono check --root` finds dead lane paths, and a repo can make its findings fail.** The check warned about globs
that match no tracked file in the planner's lists, but not in `[lanes]`, and it always exited 0, so a lane row for
files that moved stayed for good. It now covers every path of `[lanes]`: tripwires, path rules, the partition, the
units, roots and aliases. In every list, a `!` pattern without a wildcard counts too, since a renamed file loses its
exclusion silently. It also reports a tripwire or a path rule that never decides a file, since the rows above it
take every path it can match, whatever the facts say. A new table, `[check]`, holds two keys. `blocking = true` makes
every finding of the check exit 1, those in the planner's lists included, so a repo that sets it clears its warnings
first. `unmatched_ok` lists the globs that match no file on purpose, with the reason in a TOML comment, and an entry
whose glob matches a file again, or that no list holds, is a finding itself. A policy without the table exits as it
did and may print new warnings. `pick` and `lanes` do not run these checks. See
[Checking the policy](REFERENCE.md#checking-the-policy).

**A lane fact for `[lanes.crates] consumers` can name the crates an installed crate is built from.** The reference
called `PackageInstalls.consumers()` the answer for that key. It names the installed directories alone, so when an
installed crate wraps another one from outside the main Cargo workspace, a change to the wrapped crate missed the
lanes of the manifest that installs it. A new method, `consumers_with_crates()`, also lists each of those crates, and
the reference now names it for the key. `consumers()` answers as before. `CargoManifests.tracked(sources)` and
`CargoBuild.tracked(sources)` read the tracked manifests, `CargoManifests.crates(root)` lists the crates below a
directory for a `crates` fact, and `CargoBuild.crates(packages)` gives the crates a build compiles without the globs.
Each raises rather than answer in part. A repo whose fact comes from `consumers()` switches the call. See
[Reader helpers](REFERENCE.md#reader-helpers).

**A writer for lane facts.** A repo that uses `postmono lanes` wrote the envelope of each fact by hand and named its
file and kind twice, once in `[lanes.evidence]` and once in the producer. A kind changed in one place alone made the
fact unknown and widened the lanes without an error. `LaneFactWriter` in `postmono.evidence` takes both from the
policy. It writes a fact its reader function cannot answer as incomplete, and also one whose data `postmono lanes`
would refuse, and returns the problem, so the producer reports it. See
[Evidence helpers](REFERENCE.md#evidence-helpers).

## 0.7.0

**A tripwire claims what the workflows that name a file claim.** A repo's tripwires held the scripts, actions and
config files its CI workflows run or read, each with lanes written by hand: the lanes of the workflows that use the
file, copied once and never checked again. A new key, `consumers` on a tripwire, reads a lane fact of kind `consumers`:
a file also claims what a change to each consumer the fact lists for it claims. `lanes` becomes optional, and the two
add up. A tripwire without lanes passes over a file the fact lists no consumer for, so the tripwires below it keep
deciding the files no workflow names. An unknown fact widens. The fact is matched with every path the aliases read as
the same file, so both copies of a mirrored action count. A new reader, `WorkflowConsumers`, writes the fact: each
tracked file a workflow or composite action names in a step, a `uses: ./` target or a shell glob of a `run:` value,
read from the step's working directory as well as the checkout root, with the workflows and actions that name it.
`postmono explain` shows each tripwire such a file meets until one decides, and `lanes.json` names the fact as
`consumers:<fact>` among a tripwire's refs. A policy without the key claims what it did. See
[Lanes](REFERENCE.md#lanes) and [Reader helpers](REFERENCE.md#reader-helpers).

**A trusted selector can answer for a file outside the units.** A row with `unless_outside_units = true` stops when
the diff changes any file that belongs to no unit, even when the repo's selector follows the imports of that file and
selects its tests. A core file beside a product change then keeps the whole product cascade on the change. A row can
now say `unless_outside_units = "unselected"`. Then such a file does not stop the row for a group when the selector
the group takes its subset from answers for it: the file matches the new `covers` globs of that selector, the answer
is `ok`, sees cascades and requests no full run, and the diff does not delete the file. `covers` is the policy
author's promise that the selector reads those files. `postmono check` refuses `covers` on a selector that no target
reads, and an `"unselected"` row that names a group whose selector has no `covers` or a kind that a subset cannot
stand in for. The plan's `decisions` show the mode. A policy that keeps `true` plans as before. See
[Stage](REFERENCE.md#4-stage) and [Selector evidence](REFERENCE.md#selector-evidence).

## 0.6.0

**`postmono gates` reads the sparse sets of checkout steps.** A job's `sparse-checkout` list names the paths it
checks out by hand, as a gate does, and nothing updates it when code moves. An entry that names the old path checks
out nothing, and the job fails, or passes having read less. `dead_globs` now reads each entry of an
`actions/checkout` step with the anchor git gives it, and an entry without one is dead when it matches no tracked
path at any depth. A new check, `sparse_anchors`, finds a non-cone entry with no leading or middle slash, such as
`proto/`, that git matches at any depth, so the set checks out every `proto/` directory, where the root one was
meant. `/proto/` keeps the root, `**/package.json` says every depth is meant. A policy that runs every check, the
default, runs the new one too, so `[gates] blocking` decides whether its findings fail the run. See [Path
gates](REFERENCE.md#path-gates).

**`postmono gates` checks that a job checks out only what starts it.** A job's gate says when it runs and its
`sparse-checkout` list says what it reads. Both state one fact by hand, and they drift: a test can read files that
its job's sparse set leaves out, and fail on every run, and a job can read files whose change never starts it. A new
check, `sparse_coverage`, reads a `[[gates.sparse]]` rule that names a job and its gate: paths-filter outputs, job
outputs, the workflow's `pull_request` trigger, or several of them. Every tracked file the job's non-cone sparse sets
check out must start the gate, unless the rule's `tooling` globs admit it, and a finding names the entry that checks
the others out. Many jobs check out root files on purpose, so only the jobs a rule names are checked, and a policy
without rules gets no findings. `postmono gates --sparse <workflow>:<job>` prints a sparse set from the rule's gate,
with a `# check:` line before each entry that git may read otherwise. See [Path gates](REFERENCE.md#path-gates).

**A tree and a crate claim what their consumers claim.** The lanes of a proto tree and the binding lanes of a crate
were lists in the policy: a repo stated which crate compiles a tree, which runtimes import its stubs, and which
lanes a binding crate reaches, and a guard test had to check each list against the code. The checked-in stubs and the
manifests that install a crate already state these facts. A lane fact of the new kind `consumers` lists, for a path,
the files that consume it. `[lanes.trees] consumers` and `[lanes.crates] consumers` read one: a tree also claims what
a change to each consumer of a path in it claims, and a crate in the closure claims what a change to each consumer of
its directory claims. The declared tree lanes and `binding_lanes` become optional and add up with what the fact
gives. An unknown fact widens. Two readers produce the facts: `ProtocOutputs` reads which tracked protoc output was
generated from which `.proto` file, and `PackageInstalls` reads which pnpm importer or uv project installs each local
directory. A policy without the keys claims what it did. See [Lanes](REFERENCE.md#lanes) and
[Reader helpers](REFERENCE.md#reader-helpers).

## 0.5.0

**A reach source can walk the importers of the units it names.** A Rust lockfile change rebuilds some crates, and
their importers have to run too, among them a test harness that starts the rebuilt services as processes, an edge
only the policy's `[[imports]]` rows know. A reach answer reached no importer, so its producer had to walk the
graph itself and could not see those rows. `walk_importers = true` on a reach source reads its answer as the units
whose build changed: each one reaches its importers through the graph and `[[imports]]`, as a contract change does,
and without a usable graph every target is `uncertain`. The key is refused on other kinds, beside
`[units] independent`, and in a policy with no graph evidence source. A reach source without it plans what it did.
See [Reach evidence](REFERENCE.md#reach-evidence).

**`CargoBuild` paths match a .cargo config that a change deletes or adds.** The reader listed the tracked
`.cargo/config.toml` and `.cargo/config` files above each crate. A pull request that deleted one, or added one where
none was, left no listed path to match, so a plan built from those paths could run nothing for a change that alters
the build. Cargo also reads the configs above the directory it runs in, which the checkout does not show. The paths now
end with `**/.cargo/config*` in place of the tracked files, and the reader still refuses a tracked config above a crate
that it cannot follow.

**`postmono.readers` reads the formats an adapter builds its policy from.** An adapter that builds the policy from the
repo had to keep its own readers for formats many repos share, and PostHog's adapter kept copies of them: the
checkout, pytest's config, the unit tree, Cargo builds, CI workflows as text and pnpm's lockfile. They now live here,
one module per format family, with the names they had, and only the repo's own conventions stay in the
adapter: which line a comment marks, which subtrees a conftest skips, which lockfile importer to read. A reader
that cannot read its whole source raises `ReaderError`. The copies answered short for some valid layouts, which the
readers now follow or refuse: the members of a Cargo workspace, a `[package] workspace` key, `.cargo` config
overrides, commands in composite actions and on continued lines, Compose's default files, paths read from a step's
`working-directory` or its `defaults.run`, and shell operators after a pytest command. `CargoBuild` takes the `.cargo` config texts in place of the tracked file
list. `CargoBuild` shares `CargoManifests` with the gate checks, so the repo has one Cargo reader. No plan, lane or
gate answer changes. See [Reader helpers](REFERENCE.md#reader-helpers).

**`postmono.evidence` stamps evidence and writes the links answer.** The stamps and the links format are PostMono's,
but each repo had to write its own stamp step and links producer. `StampedEvidenceWriter` and `AnswerStamper` write a
stamped answer atomically, and `LinkReader` writes the links answer from git. See
[Evidence helpers](REFERENCE.md#evidence-helpers).

**`[units] independent` keeps a change inside a unit to that unit.** A job whose units are plugins that never import
each other, such as a directory of warehouse vendors, could not narrow to the changed plugin without graph evidence:
with no usable graph every unit change was `uncertain` for every target, and a graph made a deleted file widen the
plan. `independent = true` declares that no unit imports another, so a placed file gives its unit `changed` and
nothing more, the plan reads no graph and walks no importers, and a deleted file inside a live unit widens nothing.
Files outside the units keep their rules, and a deleted file of a whole unit, nested in another or not, makes every
target `uncertain`, since nothing names what read that unit. The key holds for every unit of the policy and is refused beside a graph
source, `[shared]` paths, `[[imports]]` rows or a `contract = true` input, which would all reach past a unit. `explain`
names the independent unit of a path, and its JSON gains `independent_unit`. `lanes` does not read the key. A policy
without it plans what it did. See [Independent units](REFERENCE.md#independent-units).

**`[plans.<id>]` holds a named plan in the policy file, and `--plan <id>` plans with it.** A repo with more than one
test selection, such as a vendor job and a Rust job beside the backend plan, had to keep a second policy file per
job, with its own owners row and check step. A plan is a policy of its own inside `postmono.toml`: the planner's tables
under `[plans.<id>]`, with the same keys and checks, and no `[lanes]`, `[gates]` or plans, which cover the whole repo.
It inherits nothing from the main tables, so it reads as written and an edit to the main policy cannot move it.
`pick`, `explain`, `check` and `compare` take `--plan <id>`; without it they read the main tables as before. A plan is
read from its own table alone, so the main policy's `[model]` builder does not stop it and a job need not build the
main model to plan with it; a plan that needs one names its own in `[plans.<id>.model]`, and its built model is read
with `--model` alone. A built model that carries `plans` over answers `--plan` too. The plan's `inputs.config` digest
hashes the plan's own table, so an edit elsewhere in the file leaves it. Its errors and glob labels start with
`[plans.<id>]`, and `postmono gates` checks each plan's globs, so a `[[gates.coverage]]` rule can name a plan's
`[admit] paths`. `check` without `--plan` now also refuses a broken plan. A policy without `[plans]` plans and checks
what it did. See [Plans](REFERENCE.md#plans).

**A reach file is read when a link runs a change through one of its triggers.** The planner fires a reach trigger at
the path a tracked link gives a changed file, but the evidence reader read the reach file only when a changed file
itself matched a trigger. So a link onto a trigger, such as `shared/schema.json` linked to `libs/delta/schema.json`,
found the answer unread and made every target `uncertain`, even with complete reach evidence. The reader now matches
the link paths too, and the plan gets the answer's targets.

**`postmono.adapters` exports `UvSources`.** An adapter that admits the local Python packages a project installs
from the checkout has to read `[tool.uv.sources]` and the uv workspace, and PostHog's adapter kept its own reader.
`UvSources(load, pyprojects).directories(project)` names each directory a `path` or `workspace = true` source installs,
`path` relative to its pyproject.toml, through local packages of local packages too, reads a workspace member glob
such as `packages/**/app` as uv does, and raises `UvSourcesError` for an entry it cannot place or a project path
outside the repo. No plan or lane answer changes. See [Helpers for an adapter](REFERENCE.md#helpers-for-an-adapter).

**`[units] ids` names a unit other than its directory.** A unit's id was always its directory's name, so two unit
directories with one name, such as `a/core` and `b/core`, made `pick` and `lanes` refuse the policy, and evidence from
a tool that knows a unit by its package name could not name it. `ids` maps a unit directory to an id, as in
`ids = { "libs/parser" = "parser-core" }`, for `pick`, `lanes` and `explain` alike. A directory that no `[units] glob`
matches, or an id that is not one plain name, is refused; `check --root` also refuses an entry whose directory is no
unit. `policy_digest` covers `ids` once a policy sets it. A file inside nested unit directories now belongs to the
deepest one; it went to the unit whose id sorted first, so an id could hand a nested unit's files to its parent. A
policy without nested unit directories or the key plans and claims what it did, with the same digest. See
[The policy file](REFERENCE.md#the-policy-file).

**An `[[inputs]]` row with `contract = true` reaches the readers' importers.** A row gave its readers an `input`
obligation and walked no importer, so a file that code embeds when it compiles, which changes what every importer of
the reader builds, ran the reader alone. With `contract = true` the path is part of each reader's contract: an
isolated reader's importers get `dependent` or `transitive_dependent` and the suites a `unit_cascade`, and a
non-isolated reader cascades as for a change to its own code. It only adds obligations, and a row without the key plans
what it did. A link's path inside an isolated unit, outside its watched files, now meets the `[run_all]`,
`[[inputs]]` and reach rules too, where it used to skip them. A graph built from package manifests needs no new key to make every file of a unit a contract change:
its `covers` lists only the manifests, so every other file is outside it, and a deleted source file widens nothing.
Files that `[units] tests` or `data` match keep their own rules, so such a policy leaves those keys off the units.
The reference now says so. See [Obligations](REFERENCE.md#2-obligations) and [Graph evidence](REFERENCE.md#graph-evidence).

**`[[imports]]` adds import edges the graph cannot see.** Some units depend on others in ways the graph producer does
not read, such as a test harness that starts other units as processes, so a change to one of those units ran nothing
of the harness. A row such as `unit = "harness"` with `imports = ["api", "worker"]` adds those edges to the graph's
imports for `pick` and `explain`, and the plan walks them like any other. The edges only add importers. A row that names
a unit with no directory writes no plan, and `check --root` refuses it. The lanes read the graph fact as before. See
[Obligations](REFERENCE.md#2-obligations).

**`postmono.adapters` exports `GlobContainment`.** An adapter that checks a CI path filter against the policy needs to
show that a filter glob starts every path a policy glob admits, so a file added under the glob later stays covered.
PostHog's adapter kept its own copy of this check. `GlobContainment(outer, inner).holds()` reads `**` as `GlobSet`
does and answers yes only when it can show it. No plan or lane answer changes. See
[Helpers for an adapter](REFERENCE.md#helpers-for-an-adapter).

**`GlobOverlap` reads a class that starts with `]` as `GlobSet` does.** In `[]a]` or `[!]a]` the first `]` is a
member of the class, as in fnmatch, but the overlap check took it for the end of the class, so it could answer that no
path fits two globs when one does. `postmono check` could then refuse a `[run_all]`, `[[inputs]]` or trigger glob
that `[admit]` does admit, and a filter coverage proof could miss a veto. No plan or lane answer changes.

**`postmono gates` checks CI path gates against the repo, from a `[gates]` table.** Workflow trigger paths and
paths-filter outputs decide which CI jobs start, and nothing updates them when code moves, so a gate that names an old
path stops starting its job with no error. PostHog's workflow lint and its adapter checked this with lint rules and glob
matchers of their own; the new command does it from config, so a repo keeps a `[gates]` table and one CI call. It reads
the repo's workflows and composite actions in GitHub Actions syntax, as GitHub Actions and Depot CI run it, from
`.github/` and `.depot/` unless `workflows` and `actions` say otherwise, and runs three checks: `dead_globs` (a glob of
the CI files, of the filters files their steps name, of the policy itself or of a `[[gates.globs]]` file anchors on no
tracked path), `crate_closure` (a gate that names a Cargo crate misses a local crate it depends on) and
`filter_coverage` (the paths-filter outputs a `[[gates.coverage]]` rule names miss a file the policy admits).
`[[gates.filters]]` names the copies of the paths-filter action, each with its quantifier (`some`, `every`, or `veto`
for a copy whose `!` entries veto) and the inputs that name extra filters files; `dorny/paths-filter` is always known.
`step_lists` names step keys that hold a list of steps, `parallel` and Depot CI's `sequential` unless set. It prints one
line per finding, or `--json`, exits 1 on a finding of a blocking check and 0 with `--warn-only`. CI files are YAML, so the command reads
them with PyYAML (see the next entry). `postmono check` refuses a `[gates]` table the command would refuse. Each glob
reads in the dialect CI runs it in: GitHub Actions' for triggers, which Depot CI runs too, and picomatch 4 for
paths-filter outputs, where the earlier copies did not match it (a class negates with `^` only, a bare `(a|b)` is a
group, a backslash escapes, a trailing `/**` also matches its directory unless a `*` stands right before it, a `**`
inside a segment or after a group's `|` stays in one directory, a brace group without a comma is literal text). A glob
that has no regex, such as `src/[z-a]/**`, is an input error, since the action matches no path with it, and so is a
paths-filter step the action fails, one with a `predicate-quantifier` other than `some` or `every` or with an entry
that is no glob, list or map of globs.
`postmono.pathgates` keeps the dialects, the readers and each check public for an adapter. The planner does
not read `[gates]`, so no plan or lane answer changes. See [Path gates](REFERENCE.md#path-gates).

**PostMono depends on PyYAML.** `postmono gates` reads YAML CI files, and the standard library has no YAML reader.
PyYAML is a regular dependency with a loose bound, `pyyaml>=6`, so it installs next to a repo's own pin of it. It is
the only one: the planner modules import no third-party package, and a test checks that `pick`, `lanes` and `explain`
load neither PyYAML nor the path gates.

**`[[gates.coverage]]` can name a job output.** A job that later jobs start on often sets an output such as
`backend: ${{ steps.filter.outputs.a == 'true' || steps.filter.outputs.b == 'true' }}`, and the later jobs start on
that output, not on the filter outputs. A rule that named the filter outputs could pass while the expression dropped
one, so PostHog's adapter checked the expression itself. `job_outputs` names such outputs, and each counts as the
filter outputs its expression reads. The reader takes only a disjunction it can show starts the job, with a label
override and an `&& 'true' || 'false'` wrapper, and a rule whose output it cannot read is a finding.
`postmono.pathgates` exports it as `OutputExpression`, with `WorkflowReader.job_output_filters`. See
[Path gates](REFERENCE.md#path-gates).

**`postmono gates --list-inputs` prints the files the command reads.** A repo that runs `gates` only when its inputs
change keeps a trigger list by hand, which misses a filters file or a glob file the policy names later. The flag
prints the policy file, the workflow and action globs, each filters file a step names, each `[[gates.globs]]` file and
`**/Cargo.toml` while `crate_closure` runs, so the repo can check its list against them. The checks also read which
files git tracks, which no list of paths covers. `--json` prints `{"inputs": [...]}`. See [Path gates](REFERENCE.md#path-gates).

**`postmono gates` runs on a policy that holds only `[gates]`.** A repo that wants the path gate checks without the
planner had to write `[units]` and a stage it does not use. A policy file with `[gates]` and no planner table now reads
as a gates-only policy: no policy glob lists, so coverage rules name `paths`. `pick` and `check` still refuse it, and a
top-level key that is no policy table is refused. See [Path gates](REFERENCE.md#path-gates).

**`[gates] blocking` names the checks that fail the run.** A repo moving its own gate checks to `postmono gates`
could only make every check block or none, while it needs a check that already blocks there, such as filter
coverage, to keep blocking next to new checks it has not cleared yet. `blocking` lists the checks whose findings exit
1; the others print and only warn. Without it every check blocks, as before, and `--warn-only` still exits 0 for all.
`--json` reports the blocking checks. See [Path gates](REFERENCE.md#path-gates).

**`postmono compare` plans recent commits with two engines and reports what moved.** An engine upgrade moves the
planner under every run, and PostHog's adapter carried its own replay to check a pin bump. The command replays a
branch's last first-parent commits through an old and a new `postmono` executable, each with its own policy (a model or
a policy file), at every stage both name, with and without a full pass, and exits 1 when any plan differs, a pick fails
on either side, or a stage is in one policy only. The repo keeps only the part that knows which engines to compare. See
[Comparing engines](REFERENCE.md#comparing-engines).

**The parsed policy lists its path globs.** `Config.path_globs` and `LaneModel.path_globs` hold every list of repo path
globs the policy readers read, labeled by table and key, such as `[admit] paths`, `[lanes.crates] root` or `[lanes]
tripwires[2] paths`. A check over the policy's paths reads them instead of a list of keys kept by hand, which drifts:
such a copy in an adapter already missed keys. `postmono gates` checks them for dead globs. No plan or lane answer
changes.

## 0.4.0

**One units inventory for `pick` and `lanes`, named by the families.** `lanes` used to take its units from a `units`
lane fact and a `[lanes.units] root`, apart from the `[units] glob` that `pick` reads, so the two lists could disagree.
`lanes` now lists the units from `[units] glob` as `pick` does, from the matching directories that hold a file git
tracks, and gives a unit file to the unit whose directory holds it. Each `[lanes.families]` entry is now a table that
names where its members come from: `{ inventory = "units" }` for one lane per unit, `{ evidence = "<fact>" }` for the
names of a lane fact. A policy must change to adopt it: drop `units_evidence`, the `units` lane fact and `[lanes.units]
root`, and rewrite each family as a table. A bare family name, the `units` fact kind and the removed keys are refused.
When git lists no tracked file under `--root`, `lanes` writes nothing and exits 2, as it did without the units fact,
where `pick` falls back to the directories on disk. `policy_digest` now covers `[units] glob` as well as `[lanes]`, so
an edit to the units changes it, and a built model still gives the policy file's digest. `explain` names the unit of
a path by the same inventory. No lane answer changes for the same units; `evidence_read` no longer lists the `units`
fact. See [Lanes](REFERENCE.md#lanes).

**A `watched` answer without `covers` reads as unknown.** `pick` used to take an absent `covers` to mean every Python
file. Hoglint has written `covers` since 0.3.5, so the guess is gone: an answer without it is malformed, and the plan
widens as for any unreadable graph. The lanes read the group graph and the watched sets, not `covers`, so a missing
`covers` changes no lane answer. See [Watched answer](REFERENCE.md#graph-evidence).

**`lanes.json` names the postmono version that wrote it.** A new `postmono_version` field holds the version of the
installed postmono package, or null when its package metadata cannot be read. It is there for audits, such as telling
which version claimed a change's lanes after an upgrade; no decision reads it, so no lane answer changes. See
[Lanes](REFERENCE.md#lanes).

**`postmono.adapters` exports the checks an adapter needs.** An adapter kept its own copies of the repo path check,
the glob overlap check, the importer closure and the `watched` answer validation, and copies drift: one glob copy read
`[ab]` and `a` as disjoint. The module exports `is_repo_path`, `GlobOverlap`, `ImportGraph` and `WatchedGraphReader`,
and a minor release keeps these names and what they answer. `WatchedGraphReader` requires what `pick` requires of a
whole `watched` answer, a closure for every group included, plus the head stamp. No plan or lane answer changes. See
[Helpers for an adapter](REFERENCE.md#helpers-for-an-adapter).

**A workspace glob with more than two wildcards reads as unknown.** Each `*`, `**` or `?` in a `globs` fact's glob
multiplies the work of matching a path that does not fit, so a producer could make `lanes` slow with one glob. A glob
with more than two now makes the whole fact unknown, and a unit file outside the frontend and backend globs claims the
backend lane again, as it does without the fact. A producer that already refuses to write such a glob sees no lane
answer change. See [Lanes](REFERENCE.md#lanes).

**A binding crate claims the lanes of the kinds it binds.** A binding crate in a change's crate closure claimed every
`binding_lanes` lane, so a crate that builds only one runtime's package also claimed the other runtime's lanes. A crate
in the `crates` fact may now name its binding kinds in `binds`, and `[lanes.crates] binding_lanes` may be a table of
lane refs per kind; the crate then claims only the lanes of the kinds it names. A crate that names no kind, or a kind
the table does not list, claims every binding lane, and a list keeps meaning every binding lane for every binding
crate, so a policy and a fact written before this change claim what they did. A crate that names `binds` without
`binding` true makes the fact unknown. See [Lanes](REFERENCE.md#lanes).

## 0.3.1

**`postmono explain` matches the lane engine in six more cases.** A domain `exclude` with a family wildcard, such as
`svc:*`, now removes that family's members, so `explain` no longer names a lane such as `svc:api` that the engine leaves
out, and it keeps a target that only shares the family's prefix, such as `svc:reserved`, which the engine leaves out
only while the family's fact names it. An `add` rule whose lanes only a fact can name, without `unavailable = "next"`,
widens the change while that fact is unknown, and so does a `crate` rule while the crate inventory is unknown: such a
step now reads `may_widen` ("may widen"), and the default output shows it next to the step that decides. A `narrow`
domain of fixed targets resolves while its evidence is unknown, so a claim of it no longer reads as one that hands the
file on or widens. A domain that others share is spelled out once per path, so a deep chain of shared domains no longer
takes exponential time. The unit notes say that a detached unit, one the `units.detached` fact lists and no unit
imports, claims only its own backend lane. No plan or lane answer changes. See [Explaining a
path](REFERENCE.md#explaining-a-path).

## 0.3.0

**`postmono explain` says which rules decide a path.** It takes one or more repo paths and the policy as `pick` and
`lanes` read it (`--root`, `--config` or `--model`), and prints one Markdown section per path. For the `[lanes]` table: the
alias, then each tripwire or path rule the path matches by position, `id`, pattern and kind, with every `domain:` ref
spelled out to its lanes and what an unknown fact does. For the tests: how `[admit]` treats the path, the rules it
matches, the obligations, and per stage what the planner does with a change to that path alone, by which row and with
its `why`. It runs the planner's own matching, and reads evidence from `--evidence-dir` as `pick` does, so without it
the answer widens. The output is Markdown, with names in backticks, so it reads raw in a terminal and renders on
GitHub. Every list of names in it stops at eight, then counts the rest, while `--json` keeps them all. It shows the
lane step that decides; `--steps` prints the whole walk, and `--json` prints
every step for agents. A bad policy or path exits 2. No plan changes. See
[Explaining a path](REFERENCE.md#explaining-a-path).

**A directory git does not track is no unit.** `[units] glob` matched every directory on disk, so a cache such as
`__pycache__` or `.ruff_cache` beside the units, ignored by git, became a unit in `pick`, `check --root` and
`explain`. Unit discovery now skips a directory that holds no tracked file under `--root`. When git lists no tracked
file there, as outside a repository, every matching directory still counts. A CI checkout tracks every unit it has, so
its plans do not change.

**The glossary covers the lanes.** It now defines lane, universe, family, lane fact, alias, tripwire, path rule, pass,
inert, domain, domain ref, partition and crate, and the stage row terms `*` and `unless_*`.

## 0.2.0

**The `watched` answer can state its `covers`.** A format 2 answer may list the globs its scan read, such as
`["**/*.py", "!docs/**"]`, with exclusions after includes. `pick` then trusts the graph only for those files, so a
changed file the scan skipped counts as a contract change of an isolated unit. Without the field, the answer still
covers every Python file. A malformed `covers` makes the answer unknown.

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
