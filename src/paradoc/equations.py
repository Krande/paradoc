from __future__ import annotations

import ast
import textwrap
from dataclasses import dataclass, field
from typing import Callable, List

from .common import MarkDownFile


def _is_docstring(stmt: ast.stmt) -> bool:
    return isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)


def _check_supported_expr(stmt: ast.AST, func_name: str, line: int) -> None:
    for node in ast.walk(stmt):
        if isinstance(node, ast.Call) and node.keywords:
            raise ValueError(f"{func_name}, line {line}: keyword arguments cannot be printed as an equation")
        if isinstance(node, ast.ListComp) and (len(node.generators) != 1 or node.generators[0].ifs):
            raise ValueError(f"{func_name}, line {line}: comprehension conditions cannot be printed as an equation")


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

        from inspect import getsourcelines

        import pytexit

        func_name = getattr(self.func, "__name__", None) or repr(self.func)
        try:
            source_lines, start_line = getsourcelines(self.func)
        except (OSError, TypeError) as exc:
            raise ValueError(f"{func_name}: source code cannot be read ({exc})") from exc

        source = textwrap.dedent("".join(source_lines))
        try:
            tree = ast.parse(source)
        except SyntaxError as exc:
            line = start_line + (exc.lineno or 1) - 1
            raise ValueError(f"{func_name}, line {line}: cannot parse function ({exc.msg})") from exc

        if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
            raise ValueError(f"{func_name}, line {start_line}: equation must be a def function")

        func_def = tree.body[0]
        func_name = func_def.name
        body = func_def.body
        if body and _is_docstring(body[0]):
            body = body[1:]

        formulas: list[str] = []
        for stmt in body:
            line = start_line + stmt.lineno - 1
            if isinstance(stmt, ast.Return):
                continue
            if isinstance(stmt, ast.Assign):
                if len(stmt.targets) != 1:
                    raise ValueError(f"{func_name}, line {line}: chained assignment cannot be printed as an equation")
                target, value = stmt.targets[0], stmt.value
                expr_src = ast.get_source_segment(source, stmt)
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                target, value = stmt.target, stmt.value
                lhs = ast.get_source_segment(source, target)
                rhs = ast.get_source_segment(source, value)
                if lhs is None or rhs is None:
                    expr_src = None
                else:
                    expr_src = f"{lhs} = (\n{rhs}\n)" if "\n" in rhs else f"{lhs} = {rhs}"
            else:
                raise ValueError(
                    f"{func_name}, line {line}: {type(stmt).__name__} statement cannot be printed as an equation"
                )

            if not expr_src:
                raise ValueError(f"{func_name}, line {line}: assignment cannot be read from source")
            _check_supported_expr(target, func_name, line)
            _check_supported_expr(value, func_name, line)
            try:
                latex = pytexit.py2tex(expr_src, print_latex=print_latex, print_formula=print_formula)
            except Exception as exc:
                raise ValueError(f"{func_name}, line {line}: cannot print {expr_src.strip()!r} as an equation") from exc
            formulas.append(f"{latex}\n")

        if not formulas:
            line = start_line + func_def.lineno - 1
            raise ValueError(f"{func_name}, line {line}: function has no assignment to print as an equation")

        eq_str = "".join(formulas)
        if self.add_link:
            eq_str += f"{{#eq:{self.name}}}"

        if self.include_python_code:
            eq_str = f"\n\n```python\n{source}\n```\n\n" + eq_str
        return eq_str
