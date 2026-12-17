"""Every path gate of a repo's CI files: the workflows, the composite actions, and the filters files their
paths-filter steps name. Also the sparse sets of their checkout steps, which name paths by hand as a gate does.

A filters file that several steps name is read once, so a finding in it is reported once, at the file.
"""

from collections.abc import Mapping

from postmono.pathgates.gates import FilterOutput, LocatedGate, PathGlob
from postmono.pathgates.sparse import SparseCheckout
from postmono.pathgates.workflows import ActionReader, FilterFile, FilterStep, GateSyntax, WorkflowReader

# The files GitHub Actions and Depot CI read a local action from, in its directory.
ACTION_FILES = ("action.yml", "action.yaml")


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

    def local_actions(self, workflow: str, job: str) -> list[str]:
        """The repo directory of each local action a workflow job runs, and of each local action those run in turn, as
        far as `actions` reads them. Each directory once, so an action that runs itself again ends the walk."""
        pending = list(self.workflows[workflow].local_actions(job))
        found: list[str] = []
        while pending:
            directory = pending.pop(0)
            if directory in found:
                continue
            found.append(directory)
            for name in ACTION_FILES:
                reader = self.actions.get(f"{directory}/{name}")
                if reader is not None:
                    pending += reader.local_actions()
        return found

    def sparse_checkouts(self) -> list[SparseCheckout]:
        """The sparse set of every checkout step of this repository, in the workflows' jobs and the actions' steps,
        read once."""
        if self._sparse_checkouts is None:
            readers = [*self.workflows.values(), *self.actions.values()]
            self._sparse_checkouts = [checkout for reader in readers for checkout in reader.sparse_checkouts()]
        return self._sparse_checkouts

    def path_globs(self) -> list[PathGlob]:
        """Every glob of the triggers and paths-filter outputs, filters files included, and every sparse set entry."""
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
        return globs + [entry.path_glob() for checkout in self.sparse_checkouts() for entry in checkout.entries]
