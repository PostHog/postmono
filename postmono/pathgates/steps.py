"""Walks the steps of a job or a composite action as GitHub Actions and Depot CI run them, with where each step is
written, for messages."""

from dataclasses import dataclass
from typing import Any


def flatten_steps(steps: list[object], step_lists: tuple[str, ...]) -> list[object]:
    """The steps in order, each step that holds a list of steps under one of `step_lists` spelled out in its place."""
    flat: list[object] = []
    for step in steps:
        nested = [step.get(key) for key in step_lists] if isinstance(step, dict) else []
        lists = [value for value in nested if isinstance(value, list)]
        if lists:
            flat.extend(flatten_steps([item for value in lists for item in value], step_lists))
        else:
            flat.append(step)
    return flat


@dataclass(frozen=True)
class LocatedStep:
    """One step, its `id` if it has one, and where it is: `job 'build' step id 'filter'`, or `step[2]` by its place
    among the flattened steps."""

    step: dict[str, Any]
    step_id: str | None
    location: str


def located_steps(steps: object, job: str | None, step_lists: tuple[str, ...]) -> list[LocatedStep]:
    """Each step of `steps` that is a mapping, step lists spelled out, with where it is."""
    if not isinstance(steps, list):
        return []
    found: list[LocatedStep] = []
    for index, step in enumerate(flatten_steps(steps, step_lists)):
        if not isinstance(step, dict):
            continue
        step_id = step["id"] if isinstance(step.get("id"), str) else None
        reference = f"step id '{step_id}'" if step_id is not None else f"step[{index}]"
        found.append(LocatedStep(step, step_id, f"job '{job}' {reference}" if job is not None else reference))
    return found
