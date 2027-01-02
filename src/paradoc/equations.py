from __future__ import annotations

import ast
import textwrap
from dataclasses import dataclass, field
from typing import Callable, List

from .common import MarkDownFile

_HINT = "pass custom_eq_str_compiler=... to add_equation to write the formulas yourself"


def _is_no_formula(stmt: ast.stmt) -> bool:
    """A docstring, or another statement that no result depends on: it is left out."""
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
        return isinstance(stmt.value.value, str) or stmt.value.value is ...
    return isinstance(stmt, (ast.Return, ast.Import, ast.ImportFrom, ast.Assert, ast.Pass))


def _check_supported_expr(stmt: ast.AST) -> None:
    for node in ast.walk(stmt):
        if isinstance(node, ast.Call) and node.keywords:
            raise ValueError("keyword arguments cannot be printed")
        if isinstance(node, ast.ListComp) and (len(node.generators) != 1 or node.generators[0].ifs):
            raise ValueError("comprehension conditions cannot be printed")


def _assignment_source(stmt: ast.stmt, source: str) -> str:
    """The text of an assignment that is printed as a formula; a ValueError says why another statement is not."""
    if isinstance(stmt, ast.Assign):
        if len(stmt.targets) != 1:
            raise ValueError("chained assignment cannot be printed")
        target, text = stmt.targets[0], ast.get_source_segment(source, stmt)
    elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        target = stmt.target
        lhs, rhs = ast.get_source_segment(source, target), ast.get_source_segment(source, stmt.value)
        text = f"{lhs} = (\n{rhs}\n)" if "\n" in rhs else f"{lhs} = {rhs}"
    else:
        what = "call" if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call) else type(stmt).__name__
        raise ValueError(f"{what} statement cannot be printed")
    if isinstance(target, (ast.Tuple, ast.List)):
        raise ValueError("assignment to several names cannot be printed")
    _check_supported_expr(stmt)
    return text


@dataclass
class Equation:
    name: str
    func: Callable
    custom_eq_str_compiler: Callable = None
    add_link: bool = True
    include_python_code: bool = False
    md_instances: List[MarkDownFile] = field(default_factory=list)
    docx_instances: List[object] = field(default_factory=list)

    def to_latex(self, print_latex: bool = False, print_formula: bool = False, flags=None) -> str:
        if self.custom_eq_str_compiler is not None:
            return self.custom_eq_str_compiler(self.func)

        import inspect

        import pytexit

        func_name = getattr(self.func, "__name__", None) or repr(self.func)
        try:
            source_lines, start_line = inspect.getsourcelines(self.func)
            where = f"{func_name} in {inspect.getsourcefile(self.func)}"
        except (OSError, TypeError) as exc:
            raise ValueError(f"{func_name}: source code cannot be read ({exc}); {_HINT}") from exc

        # A method is indented, and what a docstring or comment in it holds can be less so.
        indented = source_lines[0][:1].isspace()
        source = "".join(source_lines)
        parsed = f"if True:\n{source}" if indented else source
        first_line = start_line - 1 if indented else start_line
        try:
            body = ast.parse(parsed).body
        except SyntaxError as exc:
            line = first_line + (exc.lineno or 1) - 1
            raise ValueError(f"{where}, line {line}: cannot be parsed ({exc.msg}); {_HINT}") from exc
        if indented:
            body = body[0].body
        if func_name == "<lambda>" or len(body) != 1 or not isinstance(body[0], ast.FunctionDef):
            raise ValueError(f"{where}, line {start_line}: only a def function can be printed; {_HINT}")

        func_def = body[0]
        formulas: list[str] = []
        problems: list[str] = []
        for stmt in func_def.body:
            if _is_no_formula(stmt):
                continue
            try:
                expr_src = _assignment_source(stmt, parsed)
                try:
                    latex = pytexit.py2tex(expr_src, print_latex=print_latex, print_formula=print_formula)
                except Exception as exc:
                    raise ValueError("the expression cannot be printed") from exc
            except ValueError as exc:
                problems.append(f"line {first_line + stmt.lineno - 1}: {exc}")
            else:
                formulas.append(f"{latex}\n")

        if not formulas and not problems:
            line = first_line + func_def.lineno - 1
            problems.append(f"line {line}: no assignment to print, and a return is left out")
        if problems:
            raise ValueError(f"{where}, {'; '.join(problems)}; {_HINT}")

        eq_str = "".join(formulas)
        if self.add_link:
            eq_str += f"{{#eq:{self.name}}}"

        if self.include_python_code:
            eq_str = f"\n\n```python\n{textwrap.dedent(source)}\n```\n\n" + eq_str
        return eq_str
