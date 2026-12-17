"""Every path gate of a repo's CI files: the workflows, the composite actions, and the filters files their
paths-filter steps name. Also the sparse sets of their checkout steps, which name paths by hand as a gate does.

A filters file that several steps name is read once, so a finding in it is reported once, at the file.
"""

from collections.abc import Mapping

from postmono.pathgates.gates import FilterOutput, LocatedGate, PathGlob
from postmono.pathgates.sparse import CheckoutReader, SparseCheckout
from postmono.pathgates.workflows import ActionReader, FilterFile, FilterStep, GateSyntax, WorkflowReader


class GateSources:
    """The parsed workflows and composite actions of a repo, by repo path, read with the repo's `GateSyntax`."""

    def __init__(self, workflows: Mapping[str, object], actions: Mapping[str, object], syntax: GateSyntax) -> None:
        self.workflows = {path: WorkflowReader(path, data, syntax) for path, data in workflows.items()}
        self.actions = {path: ActionReader(path, data, syntax) for path, data in actions.items()}
        self.syntax = syntax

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

    def sparse_checkouts(self) -> list[SparseCheckout]:
        """The sparse set of every checkout step of this repository, in the workflows' jobs and the actions' steps."""
        found: list[SparseCheckout] = []
        for path, reader in self.workflows.items():
            checkouts = CheckoutReader(path, self.syntax)
            found += [
                checkout for name, job in reader.jobs().items() for checkout in checkouts.read(job.get("steps"), name)
            ]
        for path, action in self.actions.items():
            found += CheckoutReader(path, self.syntax).read(action.raw_steps, None)
        return found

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
