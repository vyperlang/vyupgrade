from __future__ import annotations

import ast
import io
import re
import tokenize
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from .analysis import SourceFacts, indexed_value_type
from .models import Config, Fix
from .source import (
    TextEdit,
    apply_edits,
    code_mask,
    find_matching,
    find_matching_open as find_matching_open,
    line_number,
    line_offsets as line_offsets,
    line_starts_in_code,
    logical_statement_tokens,
    lone_cr_as_lf,
    span_is_code,
)
from .versions import MigrationContext, VyperVersion


def operator_operand(expr: str) -> str:
    """Preserve a call argument's grouping when moving it into an operator."""
    if expr.startswith("(") and find_matching(expr, 0) == len(expr) - 1:
        return expr
    try:
        node = ast.parse(expr, mode="eval").body
    except (SyntaxError, ValueError, RecursionError):
        return f"({expr})"
    if isinstance(node, (ast.Name, ast.Constant, ast.Call, ast.Attribute, ast.Subscript)):
        return expr
    return f"({expr})"


def line_match_starts_outside_string(source: str, mask: list[bool], start: int) -> bool:
    return line_starts_in_code(source, mask, start)


def pre_021_context(context: MigrationContext) -> bool:
    return context.source_floor is None or context.source_floor < VyperVersion("0.2.1")


def innermost_non_overlapping(
    edits: list[TextEdit], fixes: list[Fix]
) -> tuple[list[TextEdit], list[Fix]]:
    selected: list[tuple[TextEdit, Fix]] = []
    for edit, fix in sorted(
        zip(edits, fixes, strict=True),
        key=lambda item: (item[0].end - item[0].start, item[0].start),
    ):
        if any(edit.start < kept.end and kept.start < edit.end for kept, _fix in selected):
            continue
        selected.append((edit, fix))
    selected.sort(key=lambda item: item[0].start)
    return [edit for edit, _fix in selected], [fix for _edit, fix in selected]


def strip_arg_comments(raw_args: str) -> str:
    lines: list[str] = []
    for raw_line in raw_args.splitlines():
        line = raw_line
        mask = code_mask(line)
        comment_start = next(
            (
                index
                for index, char in enumerate(line)
                if char == "#" and (index == 0 or mask[index - 1])
            ),
            None,
        )
        if comment_start is not None:
            line = line[:comment_start]
        if line.strip():
            lines.append(line)
    return "\n".join(lines)


def has_line_comment(text: str) -> bool:
    for line in text.splitlines():
        mask = code_mask(line)
        if any(char == "#" and (index == 0 or mask[index - 1]) for index, char in enumerate(line)):
            return True
    return False


def function_start_at_line(facts: SourceFacts, line_no: int) -> int | None:
    for start, end in sorted(facts.function_ends.items()):
        if start <= line_no <= end:
            return start
    return None


def function_body_span(
    source: str,
    line_offsets: list[int],
    facts: SourceFacts,
    function_line: int,
) -> tuple[int, int]:
    start = line_offsets[function_line] if function_line < len(line_offsets) else len(source)
    end_line = facts.function_ends.get(function_line, len(line_offsets))
    end = line_offsets[end_line] if end_line < len(line_offsets) else len(source)
    return start, end


def is_attribute_name(source: str, start: int) -> bool:
    i = start - 1
    while i >= 0 and source[i].isspace() and source[i] != "\n":
        i -= 1
    return i >= 0 and source[i] == "."


def is_keyword_argument_name(source: str, start: int, end: int) -> bool:
    i = end
    while i < len(source) and source[i].isspace() and source[i] != "\n":
        i += 1
    if i >= len(source) or source[i] != "=":
        return False
    j = start - 1
    while j >= 0 and source[j].isspace():
        j -= 1
    return j >= 0 and source[j] in "(,{"


def implemented_interface_names(source: str) -> set[str]:
    mask = code_mask(source)
    names: set[str] = set()
    for match in re.finditer(r"^[ \t]*implements[ \t]*:[ \t]*(.+?)[ \t]*(?:#.*)?$", source, re.MULTILINE):
        if not span_is_code(mask, match.start(1), match.end(1)):
            continue
        names.update(re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", match.group(1)))
    return names


def insert_import(source: str, line: str) -> str:
    lines = source.splitlines(keepends=True)
    insert_at = _import_prelude_end(source, lines)
    while insert_at < len(lines) and lines[insert_at].startswith("import "):
        insert_at += 1
    while insert_at < len(lines) and lines[insert_at].startswith("from "):
        insert_at += 1
    lines.insert(insert_at, line)
    return "".join(lines)


def _import_prelude_end(source: str, lines: list[str]) -> int:
    offsets: list[int] = []
    offset = 0
    for current in lines:
        offsets.append(offset)
        offset += len(current)

    insert_at = 0
    while insert_at < len(lines):
        stripped = lines[insert_at].strip()
        if stripped and not stripped.startswith("#"):
            break
        insert_at += 1

    if insert_at < len(lines):
        line = lines[insert_at]
        leading = len(line) - len(line.lstrip())
        start = offsets[insert_at] + leading
        if source.startswith(('"""', "'''"), start):
            mask = code_mask(source)
            end = start + 3
            while end < len(source) and not mask[end]:
                end += 1
            while insert_at < len(lines) and offsets[insert_at] <= end:
                insert_at += 1
            while insert_at < len(lines) and not lines[insert_at].strip():
                insert_at += 1

    return insert_at


@dataclass(frozen=True)
class Decorator:
    text: str
    start: int
    line: int
    last_line: int
    indent: str

    @classmethod
    def from_statement(
        cls, source: str, offsets: list[int], tokens: list[tokenize.TokenInfo],
    ) -> Decorator | None:
        first = tokens[0]
        if first.string != "@":
            return None
        row, column = first.start
        end_row, end_column = tokens[-1].end
        start = offsets[row - 1] + column
        end = offsets[end_row - 1] + end_column
        return cls(source[start:end], start, row, end_row, first.line[:column])

    @cached_property
    def expression(self) -> ast.expr | None:
        try:
            statements = ast.parse(f"{self.text}\ndef _(): pass").body
        except (SyntaxError, ValueError):
            return None
        match statements:
            case [ast.FunctionDef(decorator_list=[expression])]:
                return expression
        return None

    @property
    def name(self) -> str | None:
        match self.expression:
            case ast.Name(id=name) | ast.Call(func=ast.Name(id=name)):
                return f"@{name}"
        return None

    def comments(self) -> Iterator[str]:
        if "#" not in self.text:
            return
        offsets = line_offsets(self.text)
        tokens = tokenize.generate_tokens(io.StringIO(lone_cr_as_lf(self.text)).readline)
        for token in tokens:
            if token.type == tokenize.COMMENT:
                row, column = token.start
                yield self.text[offsets[row - 1] + column:offsets[row]]


def remove_constructor_decorators(
    source: str,
    decorators_to_remove: set[str],
    rule: str,
    message: str,
    add_deploy: bool = False,
) -> tuple[str, list[Fix], list[Fix]]:
    edits: list[TextEdit] = []
    fixes: list[Fix] = []
    insertions: list[Fix] = []
    if "__init__" not in source:
        return source, fixes, insertions

    offsets = line_offsets(source)
    decorators: list[Decorator] = []
    for tokens in logical_statement_tokens(source):
        decorator = Decorator.from_statement(source, offsets, tokens)
        if decorator is not None:
            decorators.append(decorator)
            continue
        if [token.string for token in tokens[:3]] != ["def", "__init__", "("]:
            decorators.clear()
            continue

        row, column = tokens[0].start
        if add_deploy and all(decorator.name != "@deploy" for decorator in decorators):
            first_row = decorators[0].line if decorators else row
            start = offsets[first_row - 1]
            deploy = tokens[0].line[:column] + "@deploy"
            edits.append(TextEdit(start, start, deploy + "\n"))
            insertions.append(Fix(rule, row, "added @deploy to constructor", "", deploy))
        for decorator in reversed(decorators):
            if decorator.name not in decorators_to_remove:
                continue
            start = offsets[decorator.line - 1]
            end = offsets[decorator.last_line]
            before = source[start:end].rstrip("\n")
            comments = list(decorator.comments())
            trailing = source[decorator.start + len(decorator.text):end].lstrip()
            if trailing.startswith("#"):
                comments.append(trailing)
            after = "".join(decorator.indent + comment for comment in comments)
            edits.append(TextEdit(start, end, after))
            fixes.append(Fix(rule, decorator.line, message, before, after))
        decorators.clear()
    return apply_edits(source, edits), fixes, insertions


def nested_under_config_path(path: Path, config: Config) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    for root in config.paths:
        try:
            resolved.relative_to(root.resolve())
        except (OSError, ValueError):
            continue
        return resolved.parent != root.resolve()
    return path.parent != Path(".")


def replace_identifier_expr(
    source: str,
    before: str,
    after: str,
    rule: str,
    message: str,
) -> tuple[str, list[Fix]]:
    fixes: list[Fix] = []
    edits: list[TextEdit] = []
    mask = code_mask(source)
    for match in re.finditer(rf"(?<![\w.]){re.escape(before)}(?![\w.])", source):
        if not span_is_code(mask, match.start(), match.end()):
            continue
        edits.append(TextEdit(match.start(), match.end(), after))
        fixes.append(Fix(rule, line_number(source, match.start()), message, before, after))
    return apply_edits(source, edits), fixes


def literal_integer(value: str) -> bool:
    return bool(re.fullmatch(r"\s*(?:\d|_)+\s*", value))


def lhs_declared_type(line: str) -> str | None:
    match = re.match(r"\s*[A-Za-z_][A-Za-z0-9_]*\s*:\s*([^=]+)=", line)
    return match.group(1).strip() if match else None


def lhs_assigned_type(line: str, vars_for_line: dict[str, str]) -> str | None:
    match = re.match(
        r"\s*(?:self\.)?([A-Za-z_][A-Za-z0-9_]*)(\s*\[[^=]+\])?\s*(?://=|[-+*/%]?=)", line
    )
    if not match:
        return None
    type_name = vars_for_line.get(match.group(1))
    if match.group(2):
        return indexed_value_type(type_name)
    return type_name
