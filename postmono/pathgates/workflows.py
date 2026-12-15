"""Reads the path gates of a GitHub Actions workflow or composite action.

PostMono has no YAML parser, so the caller parses the file and passes the mapping it got, with a loader for the YAML
text of a `filters: |` block. A loader that cannot read the text returns None, and the step then has no outputs. A
YAML 1.1 parser reads the key `on` as true, so both spellings name the triggers.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from postmono.pathgates.gates import EVERY, SOME, FilterOutput, LocatedGate, PathGlob, TriggerPaths

PULL_REQUEST_EVENTS = ("pull_request", "pull_request_target")
DORNY = "dorny/paths-filter@"
TRIGGER_PATH_KEYS = ("paths", "paths-ignore")

YamlLoader = Callable[[str], object]


def _strings(node: object) -> list[str]:
    """Every string in a value: a string itself, or the strings of a list."""
    if isinstance(node, str):
        return [node]
    if isinstance(node, list):
        return [value for item in node for value in _strings(item)]
    return []


def is_paths_filter(uses: object, with_: object) -> bool:
    """Whether a step runs a paths-filter action, `dorny/paths-filter` or a copy of it, with inputs."""
    return isinstance(uses, str) and "paths-filter" in uses and isinstance(with_, dict)


@dataclass(frozen=True)
class FilterStep:
    """One paths-filter step: where it is, its inputs, its filters by output name, and how their entries combine."""

    source: str
    location: str
    job: str | None
    with_: dict[str, Any]
    filters: dict[str, object]
    quantifier: str

    def outputs(self) -> dict[str, FilterOutput]:
        return {str(name): FilterOutput(entries, self.quantifier) for name, entries in self.filters.items()}

    def gates(self) -> list[LocatedGate]:
        return [
            LocatedGate(self.source, f"{self.location} filter '{name}'", output)
            for name, output in self.outputs().items()
        ]

    def path_globs(self) -> list[PathGlob]:
        return [
            PathGlob(self.source, f"{self.location} filter '{name}'", ("!" if rule.negated else "") + rule.glob)
            for name, output in self.outputs().items()
            for rule in output.rules
        ]


class FilterStepReader:
    """Finds the paths-filter steps in a list of steps, and reads their filters.

    A `dorny/paths-filter` step combines its entries by its `predicate-quantifier` input, `some` by default. Any other
    paths-filter action is a copy, and its entries combine by `copy_quantifier`, since only the caller knows what the
    copy changed.
    """

    def __init__(self, source: str, load_yaml: YamlLoader, copy_quantifier: str = SOME) -> None:
        self.source = source
        self.load_yaml = load_yaml
        self.copy_quantifier = copy_quantifier

    def _quantifier(self, uses: str, with_: dict[str, Any]) -> str:
        if not uses.startswith(DORNY):
            return self.copy_quantifier
        quantifier = str(with_.get("predicate-quantifier", SOME)).strip().lower()
        return quantifier if quantifier in (SOME, EVERY) else SOME

    def _filters(self, with_: dict[str, Any]) -> dict[str, object] | None:
        raw = with_.get("filters")
        if isinstance(raw, dict):
            return raw
        if not isinstance(raw, str):
            return None
        # One line without a colon names a filters file, which the action reads and this reader does not.
        if "\n" not in raw and ":" not in raw:
            return None
        parsed = self.load_yaml(raw)
        return parsed if isinstance(parsed, dict) else None

    def read(self, steps: object, job: str | None) -> list[FilterStep]:
        """The paths-filter steps among `steps`. A step with a `parallel` list counts as the steps in it."""
        if not isinstance(steps, list):
            return []
        flat: list[object] = []
        for step in steps:
            if isinstance(step, dict) and isinstance(step.get("parallel"), list):
                flat.extend(step["parallel"])
            else:
                flat.append(step)
        found: list[FilterStep] = []
        for index, step in enumerate(flat):
            if not isinstance(step, dict) or not is_paths_filter(step.get("uses"), step.get("with")):
                continue
            filters = self._filters(step["with"])
            if filters is None:
                continue
            reference = f"step id '{step['id']}'" if isinstance(step.get("id"), str) else f"step[{index}]"
            location = f"job '{job}' {reference}" if job is not None else reference
            quantifier = self._quantifier(step["uses"], step["with"])
            found.append(FilterStep(self.source, location, job, step["with"], filters, quantifier))
        return found


class WorkflowReader:
    """The triggers and paths-filter steps of one parsed workflow. `source` is its repo path, for messages."""

    def __init__(self, source: str, workflow: object, load_yaml: YamlLoader, copy_quantifier: str = SOME) -> None:
        self.source = source
        self.workflow = workflow if isinstance(workflow, dict) else {}
        self.steps = FilterStepReader(source, load_yaml, copy_quantifier)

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

    def trigger(self, event: str) -> TriggerPaths | None:
        """The event's path lists, or None when the workflow does not run on the event."""
        events = self.events()
        if event not in events:
            return None
        settings = events[event]
        if not isinstance(settings, dict):
            return TriggerPaths()
        return TriggerPaths(_strings(settings.get("paths")), _strings(settings.get("paths-ignore")))

    def pull_request_starts(self, path: str, change_type: str = "modified") -> bool:
        """Whether a pull request that changes `path` that way starts the workflow."""
        for event in PULL_REQUEST_EVENTS:
            trigger = self.trigger(event)
            if trigger is not None and trigger.fires(path, change_type):
                return True
        return False

    def jobs(self) -> dict[str, dict[str, Any]]:
        jobs = self.workflow.get("jobs")
        if not isinstance(jobs, dict):
            return {}
        return {str(name): job for name, job in jobs.items() if isinstance(job, dict)}

    def filter_steps(self) -> list[FilterStep]:
        return [step for name, job in self.jobs().items() for step in self.steps.read(job.get("steps"), name)]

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

    def gates(self) -> list[LocatedGate]:
        """Each trigger's `paths` list, and each output of each paths-filter step."""
        gates: list[LocatedGate] = []
        for event, settings in self.events().items():
            if isinstance(settings, dict) and "paths" in settings:
                gate = TriggerPaths(_strings(settings["paths"]))
                gates.append(LocatedGate(self.source, f"on.{event}.paths", gate))
        return gates + [gate for step in self.filter_steps() for gate in step.gates()]

    def path_globs(self) -> list[PathGlob]:
        """Every glob of the triggers' path lists and of the paths-filter steps' outputs."""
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
    """The paths-filter steps of one parsed composite action. `source` is its repo path, for messages."""

    def __init__(self, source: str, action: object, load_yaml: YamlLoader, copy_quantifier: str = SOME) -> None:
        self.source = source
        runs = action.get("runs") if isinstance(action, dict) else None
        self.raw_steps = runs.get("steps") if isinstance(runs, dict) else None
        self.steps = FilterStepReader(source, load_yaml, copy_quantifier)

    def filter_steps(self) -> list[FilterStep]:
        return self.steps.read(self.raw_steps, None)

    def gates(self) -> list[LocatedGate]:
        return [gate for step in self.filter_steps() for gate in step.gates()]

    def path_globs(self) -> list[PathGlob]:
        return [glob for step in self.filter_steps() for glob in step.path_globs()]
