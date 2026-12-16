"""Reads a GitHub Actions job output, such as `${{ steps.filter.outputs.a == 'true' || ... }}`, as the paths-filter
outputs that make it `'true'`.

A job that starts on another job's output starts on whatever that expression reads. A coverage check that counts the
filter outputs behind it must not count one the expression can ignore, so the reader takes only shapes it can show
start the job, and refuses any other part that reads a step output.
"""

import re
from dataclasses import dataclass

STEP_OUTPUT = re.compile(r"steps\.(?P<step>[A-Za-z_][\w-]*)\.outputs\.(?P<output>[A-Za-z_][\w-]*)")
NAMES_A_STEP = re.compile(r"\bsteps\s*[.\[]")
LITERAL = re.compile(r"'(?:[^']|'')*'")
BOOLEAN_CALL = re.compile(r"(?:contains|startsWith|endsWith)\(.*\)", re.IGNORECASE | re.DOTALL)
TRUE = "'true'"


class ExpressionError(Exception):
    """Why an output expression cannot be read as filter outputs that start it."""


@dataclass(frozen=True)
class StepOutput:
    """`steps.<step>.outputs.<output>`, as an expression reads it."""

    step: str
    output: str


class OutputExpression:
    """One job output value, `${{ <expression> }}`, and the step outputs that each make it `'true'`.

    The expression must be a disjunction (`||`), where each term is one of:

    - `steps.<id>.outputs.<name> == 'true'`, or `(steps.<id>.outputs.<name> || '<default>') == 'true'`;
    - `<condition> && 'true'`, which is `'true'` or false, so the terms of `<condition>` count when it is a
      disjunction of the above, and a condition that reads no step output, such as a label check, adds nothing;
    - another comparison or a `contains`, `startsWith` or `endsWith` call that reads no step output, which is a boolean
      and adds nothing;
    - `steps.<id>.outputs.<name>` itself, or a literal such as `'false'`, which ends the disjunction with its own value
      unless it is empty, so no term after it may read a step output.

    Anything else that reads a step output is refused, such as `&&` between outputs, a negation or `!=`, since reading
    it as a disjunction would count an output that does not start the job. So is a term that reads no step output but
    could end the disjunction with a value other than `'true'`, such as `inputs.force`.
    """

    def __init__(self, text: str) -> None:
        self.text = text

    @staticmethod
    def _split(expression: str, operator: str) -> list[str]:
        """The parts of `expression` between `operator`s outside parentheses, brackets and string literals."""
        parts: list[str] = []
        depth = 0
        start = 0
        index = 0
        while index < len(expression):
            character = expression[index]
            if character == "'":
                literal = LITERAL.match(expression, index)
                if literal is None:
                    raise ExpressionError(f"has an unclosed string in {expression!r}")
                index = literal.end()
                continue
            if character in "([":
                depth += 1
            elif character in ")]":
                depth -= 1
                if depth < 0:
                    raise ExpressionError(f"has unbalanced parentheses in {expression!r}")
            elif depth == 0 and expression.startswith(operator, index) and _stands_alone(expression, index, operator):
                parts.append(expression[start:index].strip())
                index += len(operator)
                start = index
                continue
            index += 1
        if depth != 0:
            raise ExpressionError(f"has unbalanced parentheses in {expression!r}")
        parts.append(expression[start:].strip())
        return parts

    def _unwrap(self, expression: str) -> str:
        """`expression` without parentheses that hold all of it."""
        expression = expression.strip()
        while expression.startswith("(") and expression.endswith(")") and self._closes_at_end(expression):
            expression = expression[1:-1].strip()
        return expression

    @staticmethod
    def _closes_at_end(expression: str) -> bool:
        """Whether the `(` that opens `expression` closes at its last character, as in `(a) || (b)` it does not."""
        depth = 0
        index = 0
        while index < len(expression):
            character = expression[index]
            if character == "'":
                literal = LITERAL.match(expression, index)
                if literal is None:
                    return False
                index = literal.end()
                continue
            if character == "(":
                depth += 1
            elif character == ")":
                depth -= 1
                if depth == 0:
                    return index == len(expression) - 1
            index += 1
        return False

    @staticmethod
    def _reads_a_step(expression: str) -> bool:
        return NAMES_A_STEP.search(LITERAL.sub("''", expression)) is not None

    @staticmethod
    def _reference(expression: str) -> StepOutput | None:
        match = STEP_OUTPUT.fullmatch(expression.strip())
        return None if match is None else StepOutput(match["step"], match["output"])

    def _compared_to_true(self, term: str) -> StepOutput | None:
        """The step output of `<output> == 'true'` or `(<output> || '<default>') == 'true'`, either side first."""
        sides = self._split(term, "==")
        if len(sides) != 2 or TRUE not in (sides[0].lower(), sides[1].lower()):
            return None
        other = self._unwrap(sides[1] if sides[0].lower() == TRUE else sides[0])
        reference = self._reference(other)
        if reference is not None:
            return reference
        operands = self._split(other, "||")
        if len(operands) == 2 and LITERAL.fullmatch(operands[1]):
            return self._reference(operands[0])
        return None

    def _refuse(self, term: str, why: str) -> ExpressionError:
        return ExpressionError(f"has {term!r}, which {why}")

    def _when_truthy(self, expression: str) -> list[StepOutput]:
        """The step outputs whose `'true'` makes `expression` truthy. A part that reads no step output adds nothing:
        it can only make the expression truthy more often."""
        found: list[StepOutput] = []
        for term in self._split(self._unwrap(expression), "||"):
            term = self._unwrap(term)
            if len(self._split(term, "||")) > 1:
                found += self._when_truthy(term)
                continue
            conjunction = self._split(term, "&&")
            if len(conjunction) == 2 and conjunction[1].lower() == TRUE:
                found += self._when_truthy(conjunction[0])
                continue
            reference = self._reference(term) or self._compared_to_true(term)
            if reference is not None:
                found.append(reference)
            elif self._reads_a_step(term):
                raise self._refuse(term, "reads a step output in a shape that need not be true when the output is")
        return found

    def _term(self, term: str, last: bool) -> list[StepOutput]:
        """The step outputs whose `'true'` makes the term end the disjunction as `'true'`. The term is neither a step
        output alone nor a literal, which `_disjunction` reads."""
        if len(self._split(term, "||")) > 1:
            return self._disjunction(term, last)
        conjunction = self._split(term, "&&")
        if len(conjunction) > 1:
            if conjunction[-1].lower() != TRUE:
                raise self._refuse(term, "is a conjunction that can end the expression with a value other than 'true'")
            if len(conjunction) > 2 and self._reads_a_step(term):
                raise self._refuse(term, "needs several outputs at once, so no one of them starts the job")
            return self._when_truthy(conjunction[0]) if len(conjunction) == 2 else []
        reference = self._compared_to_true(term)
        if reference is not None:
            return [reference]
        if self._reads_a_step(term):
            raise self._refuse(term, "reads a step output in a shape that need not be true when the output is")
        if term.startswith("!") or BOOLEAN_CALL.fullmatch(term):
            return []
        if len(self._split(term, "==")) == 2 or len(self._split(term, "!=")) == 2:
            return []
        raise self._refuse(term, "is no comparison, so its value need not be 'true' when it is truthy")

    def _disjunction(self, expression: str, last: bool) -> list[StepOutput]:
        """The step outputs of each term. `last` says whether the expression ends the whole value, so that a term
        ending it with its own value, such as `'false'`, ends nothing a later term would start."""
        terms = [self._unwrap(term) for term in self._split(expression, "||")]
        found: list[StepOutput] = []
        for index, term in enumerate(terms):
            reference = self._reference(term)
            if reference is None and not (LITERAL.fullmatch(term) and term != "''"):
                found += self._term(term, last and index == len(terms) - 1)
                continue
            # A step output or a non-empty literal ends the disjunction with its own value, so the terms after it are
            # read only when it is empty, and no output there is sure to start the job.
            if term.lower() == TRUE:
                raise self._refuse(term, "is always true, so no output decides the job")
            if not last:
                raise self._refuse(term, "can end the expression with a value other than 'true'")
            later = [rest for rest in terms[index + 1 :] if self._reads_a_step(rest)]
            if later:
                raise self._refuse(later[0], f"is read only when {term!r} is empty, so it need not start the job")
            return found + ([] if reference is None else [reference])
        return found

    def step_outputs(self) -> tuple[StepOutput, ...]:
        """Each step output that makes the value `'true'`, once, in the order the expression reads them."""
        text = self.text.strip()
        if not (text.startswith("${{") and text.endswith("}}")) or text.count("${{") != 1:
            raise ExpressionError(f"{text!r} is not one `${{{{ }}}}` expression")
        expression = text.removeprefix("${{").removesuffix("}}").strip()
        found = self._disjunction(expression, last=True)
        if not found:
            raise ExpressionError(f"{text!r} reads no step output")
        return tuple(dict.fromkeys(found))


def _stands_alone(expression: str, index: int, operator: str) -> bool:
    """Whether the operator at `index` is that operator, and not part of a longer one such as `!=` or `<=`."""
    if operator not in ("==", "!="):
        return True
    before = expression[index - 1] if index > 0 else ""
    after = expression[index + len(operator)] if index + len(operator) < len(expression) else ""
    return before not in "!<>=" and after != "="
