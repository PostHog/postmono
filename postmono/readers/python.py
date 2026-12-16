"""Reads a literal value out of Python source without importing it, so a reader never runs repo code."""

import ast
from typing import Any

from postmono.readers.checkout import ReaderError

# What literal_assignment returns for a source with no assignment to the name. A literal `None` is a value.
NOT_ASSIGNED = object()


def literal_assignment(text: str, name: str, where: str) -> Any:
    """The literal value of the first module-level `<name> = ...` in `text`, or NOT_ASSIGNED. `where` names the source
    in errors."""
    try:
        tree = ast.parse(text)
    except SyntaxError as error:
        raise ReaderError(f"cannot parse {where}: {error}") from error
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(target, ast.Name) and target.id == name for target in node.targets):
            continue
        try:
            return ast.literal_eval(node.value)
        except ValueError as error:
            raise ReaderError(f"{where} {name} is not a literal") from error
    return NOT_ASSIGNED
