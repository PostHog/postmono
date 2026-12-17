"""Reads the path gates of a workflow or composite action in GitHub Actions syntax, as GitHub Actions and Depot CI run
it.

The caller parses the file and passes the mapping it got, with a `GateSyntax` that says how the repo's CI files spell
what the readers look for: which actions run a paths filter, which step keys hold a list of steps, and how to load YAML
text and repo files. A YAML 1.1 parser reads the key `on` as true, so both spellings name the triggers.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from postmono.inputs import InputError
from postmono.pathgates.expressions import ExpressionError, OutputExpression, StepOutput
from postmono.pathgates.gates import EVERY, QUANTIFIERS, SOME, FilterOutput, LocatedGate, PathGlob, TriggerPaths
from postmono.pathgates.sparse import CheckoutReader, SparseCheckout
from postmono.pathgates.steps import located_steps

DORNY_USES = "dorny/paths-filter"
QUANTIFIER_INPUT = "predicate-quantifier"
FILTERS_INPUT = "filters"
TRIGGER_PATH_KEYS = ("paths", "paths-ignore")
# The event whose trigger a sparse rule reads with `trigger = true`: the one that runs the job for a change.
PULL_REQUEST = "pull_request"

# Parses YAML text. Returns None for text it cannot read.
YamlLoader = Callable[[str], object]
# Parses the repo file at a path. Returns None for a file it cannot find.
FileLoader = Callable[[str], object]


def _strings(node: object) -> list[str]:
    """Every string in a value: a string itself, or the strings of a list."""
    if isinstance(node, str):
        return [node]
    if isinstance(node, list):
        return [value for item in node for value in _strings(item)]
    return []


def _no_file(path: str) -> object:
    return None


def local_action_directories(steps: object, job: str | None, step_lists: tuple[str, ...]) -> list[str]:
    """The repo directory of each local action that `steps` run, as a step's `uses: ./<directory>` names it."""
    found: list[str] = []
    for located in located_steps(steps, job, step_lists):
        uses = located.step.get("uses")
        directory = uses.removeprefix("./").strip("/") if isinstance(uses, str) and uses.startswith("./") else ""
        if directory:
            found.append(directory)
    return list(dict.fromkeys(found))


@dataclass(frozen=True)
class FilterAction:
    """An action that runs a paths filter, as a step's `uses` names it, without the `@<version>`.

    `quantifier` says how the entries of an output combine. None reads the step's `predicate-quantifier` input, as
    `dorny/paths-filter` does, and takes `some` without it. The action fails the step on any value but `some` and
    `every`, so `quantifier_of` raises ValueError for one. A copy of the action that combines entries its own way
    names its quantifier, such as `veto`.

    `filter_files` maps an input whose value names a YAML file of more filters to the key that holds them in that file,
    or `""` when the whole file is the filters. The file's outputs join the step's own.
    """

    uses: str
    quantifier: str | None = None
    filter_files: tuple[tuple[str, str], ...] = ()

    def runs(self, uses: object) -> bool:
        return isinstance(uses, str) and (uses == self.uses or uses.startswith(f"{self.uses}@"))

    def quantifier_of(self, with_: dict[str, Any]) -> str:
        if self.quantifier is not None:
            return self.quantifier
        raw = with_.get(QUANTIFIER_INPUT)
        # The action toolkit trims an input, and the action takes an empty one as `some`.
        quantifier = (str(raw).strip() if raw is not None else "") or SOME
        if quantifier not in (SOME, EVERY):
            raise ValueError(f"has {QUANTIFIER_INPUT} {quantifier!r}, which {self.uses} refuses")
        return quantifier


DORNY = FilterAction(DORNY_USES)


@dataclass(frozen=True)
class GateSyntax:
    """How a repo's CI files spell the gates.

    - `load_yaml` parses the YAML text of a `filters: |` block. A step whose text it cannot read has no inline outputs.
    - `load_file` parses a filters file that a step names. A step whose file it cannot find gets no outputs from it.
    - `actions` are the paths-filter actions, the first that runs a step wins.
    - `step_lists` are step keys whose value is a list of steps, such as a group of steps a runner starts side by side.
      A step with one of them counts as the steps in it.
    """

    load_yaml: YamlLoader
    load_file: FileLoader = field(default=_no_file)
    actions: tuple[FilterAction, ...] = (DORNY,)
    step_lists: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for action in self.actions:
            if action.quantifier is not None and action.quantifier not in QUANTIFIERS:
                raise ValueError(f"unknown quantifier {action.quantifier!r} for {action.uses}")

    def action(self, uses: object) -> FilterAction | None:
        return next((action for action in self.actions if action.runs(uses)), None)


@dataclass(frozen=True)
class FilterFile:
    """A file of filters that a step names: its repo path, the input that names it, and the key that holds the filters
    in it, `""` for the whole file."""

    path: str
    input: str
    key: str

    def location(self, name: str) -> str:
        return f"{self.key} '{name}'" if self.key else f"filter '{name}'"


@dataclass(frozen=True)
class FilterStep:
    """One paths-filter step: where it is, its inputs, its own filters by output name, the filters files it names with
    their filters, how the entries of each output combine, and its `id`, if it has one."""

    source: str
    location: str
    job: str | None
    with_: dict[str, Any]
    filters: dict[str, object]
    quantifier: str
    files: tuple[tuple[FilterFile, dict[str, object]], ...] = ()
    step_id: str | None = None

    def own_outputs(self) -> dict[str, FilterOutput]:
        return {str(name): FilterOutput(entries, self.quantifier) for name, entries in self.filters.items()}

    def outputs(self) -> dict[str, FilterOutput]:
        """Every output of the step: those of its files, then its own, which win over a file's of the same name."""
        merged: dict[str, FilterOutput] = {}
        for _, filters in self.files:
            merged.update({str(name): FilterOutput(entries, self.quantifier) for name, entries in filters.items()})
        merged.update(self.own_outputs())
        return merged

    def gates(self) -> list[LocatedGate]:
        """The step's own outputs. A file's outputs are gates of the file, read once however many steps name it."""
        return [
            LocatedGate(self.source, f"{self.location} filter '{name}'", output)
            for name, output in self.own_outputs().items()
        ]

    def path_globs(self) -> list[PathGlob]:
        """The globs of the step's own outputs."""
        return [
            PathGlob(self.source, f"{self.location} filter '{name}'", ("!" if rule.negated else "") + rule.glob)
            for name, output in self.own_outputs().items()
            for rule in output.rules
        ]

    def file_references(self) -> list[PathGlob]:
        """Each filters file the step names, as written, which must be a tracked file and not only a directory."""
        return [PathGlob(self.source, f"{self.location} input '{file.input}'", file.path) for file, _ in self.files]


class FilterStepReader:
    """Finds the paths-filter steps in a list of steps, and reads their filters."""

    def __init__(self, source: str, syntax: GateSyntax) -> None:
        self.source = source
        self.syntax = syntax

    @staticmethod
    def _file_path(value: object) -> str | None:
        """The repo path an input names, or None for no path or an expression only the run can resolve."""
        if not isinstance(value, str) or not value.strip() or "${{" in value:
            return None
        return value.strip().removeprefix("./")

    def _inline(self, with_: dict[str, Any]) -> tuple[dict[str, object], FilterFile | None]:
        """The step's own filters, or the filters file its `filters` input names instead."""
        raw = with_.get(FILTERS_INPUT)
        if isinstance(raw, dict):
            return raw, None
        if not isinstance(raw, str):
            return {}, None
        # The action toolkit trims an input, so `filters: |` with one line names a file too.
        raw = raw.strip()
        # As in dorny/paths-filter, one line without a colon names a filters file.
        if "\n" not in raw and ":" not in raw:
            path = self._file_path(raw)
            return {}, None if path is None else FilterFile(path, FILTERS_INPUT, "")
        parsed = self.syntax.load_yaml(raw)
        return (parsed if isinstance(parsed, dict) else {}), None

    def _file_filters(self, file: FilterFile) -> dict[str, object]:
        data = self.syntax.load_file(file.path)
        if file.key:
            data = data.get(file.key) if isinstance(data, dict) else None
        return data if isinstance(data, dict) else {}

    def _files(self, action: FilterAction, with_: dict[str, Any], named: FilterFile | None) -> list[FilterFile]:
        files = [named] if named is not None else []
        for input_name, key in action.filter_files:
            path = self._file_path(with_.get(input_name))
            if path is not None:
                files.append(FilterFile(path, input_name, key))
        return files

    def read(self, steps: object, job: str | None) -> list[FilterStep]:
        """The paths-filter steps among `steps`, with each step list spelled out in place."""
        found: list[FilterStep] = []
        for located in located_steps(steps, job, self.syntax.step_lists):
            with_ = located.step.get("with")
            action = self.syntax.action(located.step.get("uses"))
            if not isinstance(with_, dict) or action is None:
                continue
            filters, named = self._inline(with_)
            files = tuple((file, self._file_filters(file)) for file in self._files(action, with_, named))
            if not filters and not files:
                continue
            location = located.location
            try:
                quantifier = action.quantifier_of(with_)
                step = FilterStep(self.source, location, job, with_, filters, quantifier, files, located.step_id)
                # The action fails a step it cannot read, so the step gates nothing and a check of it proves nothing.
                step.outputs()
            except ValueError as error:
                raise InputError(f"cannot read {self.source} {location}: {error}") from error
            found.append(step)
        return found


class WorkflowReader:
    """The triggers and paths-filter steps of one parsed workflow. `source` is its repo path, for messages."""

    def __init__(self, source: str, workflow: object, syntax: GateSyntax) -> None:
        self.source = source
        self.workflow = workflow if isinstance(workflow, dict) else {}
        self.steps = FilterStepReader(source, syntax)
        self.checkouts = CheckoutReader(source, syntax.step_lists)
        self.step_lists = syntax.step_lists
        self._filter_steps: list[FilterStep] | None = None

    def events(self) -> dict[str, object]:
        """Each event the workflow runs on, with its settings. A string or a list of events gives each one None."""
        on = self.workflow[True] if True in self.workflow else self.workflow.get("on")
        if isinstance(on, str):
            return {on: None}
        if isinstance(on, list):
            return {event: None for event in on if isinstance(event, str)}
        if isinstance(on, dict):
            return {str(event): settings for event, settings in on.items()}
        return {}

    def jobs(self) -> dict[str, dict[str, Any]]:
        jobs = self.workflow.get("jobs")
        if not isinstance(jobs, dict):
            return {}
        return {str(name): job for name, job in jobs.items() if isinstance(job, dict)}

    def filter_steps(self) -> list[FilterStep]:
        """Every paths-filter step, parsed once: each coverage rule that names a job of the workflow reads them."""
        if self._filter_steps is None:
            self._filter_steps = [
                step for name, job in self.jobs().items() for step in self.steps.read(job.get("steps"), name)
            ]
        return self._filter_steps

    def sparse_checkouts(self) -> list[SparseCheckout]:
        """The sparse set of every checkout step of this repository in the workflow's jobs."""
        return [
            checkout for name, job in self.jobs().items() for checkout in self.checkouts.read(job.get("steps"), name)
        ]

    def job_sparse_checkouts(self, job: str) -> list[SparseCheckout]:
        """The sparse set of every checkout step of this repository in one job."""
        return self.checkouts.read(self.jobs().get(job, {}).get("steps"), job)

    def job_full_checkouts(self, job: str) -> list[str]:
        """Where each checkout step of this repository without a sparse set is in one job."""
        return self.checkouts.full(self.jobs().get(job, {}).get("steps"), job)

    def local_actions(self, job: str) -> list[str]:
        """The repo directory of each local action the job's own steps run. The job reads the action's files to run
        it, so a sparse set must check them out."""
        return local_action_directories(self.jobs().get(job, {}).get("steps"), job, self.step_lists)

    def trigger_paths(self, event: str) -> TriggerPaths | None:
        """The `paths` and `paths-ignore` of the event's trigger, or None when the workflow does not run on the event.
        A trigger without either starts for every path."""
        events = self.events()
        if event not in events:
            return None
        settings = events[event]
        if not isinstance(settings, dict):
            return TriggerPaths()
        return TriggerPaths(_strings(settings.get("paths")), _strings(settings.get("paths-ignore")))

    def job_filters(self, job: str) -> dict[str, FilterOutput] | None:
        """The outputs of the job's paths-filter steps, a later step's output over an earlier one of the same name.
        None when the job has no such step."""
        steps = [step for step in self.filter_steps() if step.job == job]
        if not steps:
            return None
        merged: dict[str, FilterOutput] = {}
        for step in steps:
            merged.update(step.outputs())
        return merged

    def job_output(self, job: str, name: str) -> str | None:
        """The text of the job's output `name`, or None when the job has no such output."""
        outputs = self.jobs().get(job, {}).get("outputs")
        value = outputs.get(name) if isinstance(outputs, dict) else None
        return value if isinstance(value, str) else None

    def job_output_filters(self, job: str, name: str) -> dict[StepOutput, FilterOutput]:
        """The paths-filter outputs whose `'true'` makes the job's output `name` `'true'`, by step and output, as
        `OutputExpression` reads it. Raises ExpressionError for an output it cannot read that way, or one that reads
        a step of the job that is no paths-filter step, or an output that step does not have."""
        text = self.job_output(job, name)
        if text is None:
            raise ExpressionError(f"is no output of job '{job}'")
        steps = {step.step_id: step for step in self.filter_steps() if step.job == job and step.step_id is not None}
        found: dict[StepOutput, FilterOutput] = {}
        for reference in OutputExpression(text).step_outputs():
            step = steps.get(reference.step)
            if step is None:
                raise ExpressionError(f"reads step '{reference.step}', which is no paths-filter step of job '{job}'")
            outputs = step.outputs()
            if reference.output not in outputs:
                raise ExpressionError(f"reads output '{reference.output}', which step '{reference.step}' does not have")
            found[reference] = outputs[reference.output]
        return found

    def gates(self) -> list[LocatedGate]:
        """Each trigger's `paths` list, and each own output of each paths-filter step."""
        gates: list[LocatedGate] = []
        for event, settings in self.events().items():
            if isinstance(settings, dict) and "paths" in settings:
                gate = TriggerPaths(_strings(settings["paths"]))
                gates.append(LocatedGate(self.source, f"on.{event}.paths", gate))
        return gates + [gate for step in self.filter_steps() for gate in step.gates()]

    def path_globs(self) -> list[PathGlob]:
        """Every glob of the triggers' path lists and of the paths-filter steps' own outputs."""
        globs: list[PathGlob] = []
        for event, settings in self.events().items():
            if not isinstance(settings, dict):
                continue
            for key in TRIGGER_PATH_KEYS:
                location = f"on.{event}.{key}"
                globs.extend(
                    PathGlob(self.source, location, glob, trigger=True) for glob in _strings(settings.get(key))
                )
        return globs + [glob for step in self.filter_steps() for glob in step.path_globs()]


class ActionReader:
    """The paths-filter steps and sparse checkouts of one parsed composite action. `source` is its repo path, for
    messages."""

    def __init__(self, source: str, action: object, syntax: GateSyntax) -> None:
        self.source = source
        runs = action.get("runs") if isinstance(action, dict) else None
        self.raw_steps = runs.get("steps") if isinstance(runs, dict) else None
        self.steps = FilterStepReader(source, syntax)
        self.checkouts = CheckoutReader(source, syntax.step_lists)
        self.step_lists = syntax.step_lists

    def local_actions(self) -> list[str]:
        """The repo directory of each local action the composite action's steps run."""
        return local_action_directories(self.raw_steps, None, self.step_lists)

    def filter_steps(self) -> list[FilterStep]:
        return self.steps.read(self.raw_steps, None)

    def sparse_checkouts(self) -> list[SparseCheckout]:
        return self.checkouts.read(self.raw_steps, None)

    def gates(self) -> list[LocatedGate]:
        return [gate for step in self.filter_steps() for gate in step.gates()]

    def path_globs(self) -> list[PathGlob]:
        return [glob for step in self.filter_steps() for glob in step.path_globs()]
