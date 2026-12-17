"""Every path gate of a repo's CI files: the workflows, the composite actions, and the filters files their
paths-filter steps name. Also the sparse sets of their checkout steps, which name paths by hand as a gate does.

A filters file that several steps name is read once, so a finding in it is reported once, at the file.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from postmono.pathgates.gates import FilterOutput, LocatedGate, PathGlob
from postmono.pathgates.sparse import FullCheckout, SparseCheckout
from postmono.pathgates.workflows import ActionReader, FilterFile, FilterStep, GateSyntax, WorkflowReader

# The files GitHub Actions and Depot CI read a local action from, in its directory.
ACTION_FILES = ("action.yml", "action.yaml")


@dataclass(frozen=True)
class JobCheckouts:
    """What one job reads of this repository: the checkouts of its own steps and of the local composite actions it
    runs, and the repo directory of each of those actions."""

    actions: tuple[str, ...]
    sparse: tuple[SparseCheckout, ...]
    full: tuple[FullCheckout, ...]


def _in_repo(directory: str, checkout_paths: list[str]) -> str:
    """A local action directory as a repo path: a step names it under the directory a checkout put the repo in."""
    for path in checkout_paths:
        if directory.startswith(f"{path}/"):
            return directory.removeprefix(f"{path}/")
    return directory


class GateSources:
    """The parsed workflows and composite actions of a repo, by repo path, read with the repo's `GateSyntax`."""

    def __init__(self, workflows: Mapping[str, object], actions: Mapping[str, object], syntax: GateSyntax) -> None:
        self.workflows = {path: WorkflowReader(path, data, syntax) for path, data in workflows.items()}
        self.actions = {path: ActionReader(path, data, syntax) for path, data in actions.items()}
        self._sparse_checkouts: list[SparseCheckout] | None = None

    def filter_steps(self) -> list[FilterStep]:
        steps = [step for reader in self.workflows.values() for step in reader.filter_steps()]
        return steps + [step for reader in self.actions.values() for step in reader.filter_steps()]

    def filter_files(self) -> dict[tuple[FilterFile, str], dict[str, FilterOutput]]:
        """The outputs of each filters file that a step names, by the file and the quantifier of a step that reads it.
        Steps that read one file with different quantifiers start for different paths, so each quantifier is a gate
        of its own."""
        files: dict[tuple[FilterFile, str], dict[str, FilterOutput]] = {}
        for step in self.filter_steps():
            for file, filters in step.files:
                key = (FilterFile(file.path, "", file.key), step.quantifier)
                if key not in files:
                    files[key] = {
                        str(name): FilterOutput(entries, step.quantifier) for name, entries in filters.items()
                    }
        return files

    def gates(self) -> list[LocatedGate]:
        """Every trigger `paths` list and paths-filter output, each where it is written."""
        gates = [gate for reader in self.workflows.values() for gate in reader.gates()]
        gates += [gate for reader in self.actions.values() for gate in reader.gates()]
        for (file, _), outputs in self.filter_files().items():
            gates += [LocatedGate(file.path, file.location(name), output) for name, output in outputs.items()]
        return gates

    def file_references(self) -> list[PathGlob]:
        """Each filters file that a step names, where the step names it."""
        return [reference for step in self.filter_steps() for reference in step.file_references()]

    def job_checkouts(self, workflow: str, job: str) -> JobCheckouts:
        """What a workflow job reads of this repository, through its own steps and the local actions it runs, and
        those they run in turn, as far as `actions` reads them. Each action once, so one that runs an earlier one
        ends the walk."""
        reader = self.workflows[workflow]
        steps = reader.job_steps(job)
        sparse = reader.checkouts.read(steps, job)
        full = reader.checkouts.full(steps, job)
        checkout_paths = reader.checkouts.paths(steps, job)
        pending = [_in_repo(directory, checkout_paths) for directory in reader.local_actions(job)]
        found: list[str] = []
        while pending:
            directory = pending.pop(0)
            if directory in found:
                continue
            found.append(directory)
            for name in ACTION_FILES:
                action = self.actions.get(f"{directory}/{name}")
                if action is None:
                    continue
                sparse += action.sparse_checkouts()
                full += action.full_checkouts()
                pending += [_in_repo(inner, checkout_paths) for inner in action.local_actions()]
        return JobCheckouts(tuple(found), tuple(sparse), tuple(full))

    def sparse_checkouts(self) -> list[SparseCheckout]:
        """The sparse set of every checkout step of this repository, in the workflows' jobs and the actions' steps,
        read once."""
        if self._sparse_checkouts is None:
            readers = [*self.workflows.values(), *self.actions.values()]
            self._sparse_checkouts = [checkout for reader in readers for checkout in reader.sparse_checkouts()]
        return self._sparse_checkouts

    def path_globs(self) -> list[PathGlob]:
        """Every glob of the triggers and paths-filter outputs, filters files included."""
        globs = [glob for reader in self.workflows.values() for glob in reader.path_globs()]
        globs += [glob for reader in self.actions.values() for glob in reader.path_globs()]
        # A glob reads the same under any quantifier, so each file's globs are listed once.
        files = {file: outputs for (file, _), outputs in self.filter_files().items()}
        for file, outputs in files.items():
            globs += [
                PathGlob(file.path, file.location(name), ("!" if rule.negated else "") + rule.glob)
                for name, output in outputs.items()
                for rule in output.rules
            ]
        return globs
