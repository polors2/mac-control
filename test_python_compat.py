"""Every non-test module must stay Python 3.9 compatible (the macOS Command Line Tools interpreter).

ast.parse(feature_version=(3, 9)) rejects most newer grammar, but not everything that
fails on 3.9, so a few checks below cover the rest of the repository's rules.
"""
import ast
import io
from pathlib import Path
import tokenize
import unittest

ROOT = Path(__file__).resolve().parent
DATACLASS_310_OPTIONS = {'kw_only', 'slots', 'match_args', 'weakref_slot'}


def modules():
    return sorted(path for path in ROOT.glob('*.py') if not path.name.startswith('test_'))


def has_bitor(node):
    return any(isinstance(child, ast.BinOp) and isinstance(child.op, ast.BitOr) for child in ast.walk(node))


def future_annotations(tree):
    return any(isinstance(node, ast.ImportFrom) and node.module == '__future__'
               and any(alias.name == 'annotations' for alias in node.names) for node in tree.body)


def runtime_annotations(tree):
    """Annotations evaluated at runtime: function signatures anywhere, and variable
    annotations at module or class level (not inside function bodies)."""
    found = []

    def visit(node, in_function):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arguments = node.args
            for argument in (*arguments.posonlyargs, *arguments.args, arguments.vararg,
                             *arguments.kwonlyargs, arguments.kwarg):
                if argument is not None and argument.annotation is not None:
                    found.append(argument.annotation)
            if node.returns is not None:
                found.append(node.returns)
            for decorator in node.decorator_list:
                visit(decorator, in_function)
            for default in (*arguments.defaults, *arguments.kw_defaults):
                if default is not None:
                    visit(default, in_function)
            for child in node.body:
                visit(child, True)
            return
        if isinstance(node, ast.ClassDef):
            for child in (*node.decorator_list, *node.bases, *node.keywords):
                visit(child, in_function)
            for child in node.body:
                visit(child, False)
            return
        if isinstance(node, ast.AnnAssign) and not in_function:
            found.append(node.annotation)
        for child in ast.iter_child_nodes(node):
            visit(child, in_function)

    visit(tree, False)
    return found


def union_annotations(tree):
    if future_annotations(tree):
        return []
    return [node.lineno for node in runtime_annotations(tree)
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)) and has_bitor(node)]


def call_name(node):
    function = node.func
    return function.id if isinstance(function, ast.Name) else function.attr if isinstance(function, ast.Attribute) else None


def newer_calls(tree):
    """zip(strict=), 3.10+ dataclass options, and isinstance/issubclass with X | Y."""
    problems = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = call_name(node)
        keywords = {keyword.arg for keyword in node.keywords}
        if name == 'zip' and 'strict' in keywords:
            problems.append((node.lineno, 'zip(strict=)'))
        if name in ('dataclass', 'field') and keywords & DATACLASS_310_OPTIONS:
            problems.append((node.lineno, f'{name}({", ".join(sorted(keywords & DATACLASS_310_OPTIONS))}=)'))
        if name in ('isinstance', 'issubclass') and len(node.args) == 2 and has_bitor(node.args[1]):
            problems.append((node.lineno, f'{name}() with X | Y'))
    return problems


def significant_tokens(source):
    skip = {tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT}
    return [token for token in tokenize.generate_tokens(io.StringIO(source).readline) if token.type not in skip]


def parenthesized_with(tree, source):
    """`with (a as b, c as d):`; Python 3.9 only accepts it by accident of its new parser."""
    tokens = significant_tokens(source)
    position = {token.start: index for index, token in enumerate(tokens)}
    problems = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.With, ast.AsyncWith)) or len(node.items) < 2:
            continue
        index = position[(node.lineno, node.col_offset)]
        if tokens[index].string == 'async':
            index += 1
        index += 1  # The token after `with`.
        if tokens[index].string != '(':
            continue
        depth = 0
        for closing in range(index, len(tokens)):
            if tokens[closing].type == tokenize.OP and tokens[closing].string in '([{':
                depth += 1
            elif tokens[closing].type == tokenize.OP and tokens[closing].string in ')]}':
                depth -= 1
                if depth == 0:
                    break
        if tokens[closing + 1].string == ':':
            problems.append(node.lineno)
    return problems


def quote_of(text):
    body = text.lstrip('rRbBuUfF')
    return body[:3] if body[:3] in ('"""', "'''") else body[:1]


def pep701_fstrings(source):
    """f-strings that only Python 3.12+ parses: a nested string with the enclosing quote,
    or a backslash or comment inside a replacement field. Before 3.12, ast.parse rejects them."""
    if not hasattr(tokenize, 'FSTRING_START'):
        return []
    problems = []
    enclosing = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type in (tokenize.STRING, tokenize.FSTRING_START) and enclosing:
            if quote_of(token.string) in enclosing or (quote_of(token.string)[:1] in enclosing):
                problems.append((token.start[0], 'nested quote'))
            if token.type == tokenize.STRING and '\\' in token.string:
                problems.append((token.start[0], 'backslash'))
        if token.type == tokenize.COMMENT and enclosing:
            problems.append((token.start[0], 'comment'))
        if token.type == tokenize.FSTRING_START:
            enclosing.append(quote_of(token.string))
        elif token.type == tokenize.FSTRING_END:
            enclosing.pop()
    return problems


class PythonCompatibilityTests(unittest.TestCase):
    def test_there_are_modules_to_check(self):
        names = {path.name for path in modules()}
        self.assertTrue({'server.py', 'webcore.py', 'dashboard_api.py', 'contract_check.py'} <= names)
        self.assertFalse(any(name.startswith('test_') for name in names))

    def test_modules_parse_with_python_3_9_grammar(self):
        for path in modules():
            with self.subTest(module=path.name):
                ast.parse(path.read_text(encoding='utf-8'), str(path), feature_version=(3, 9))

    def test_no_runtime_union_annotations_without_future_import(self):
        for path in modules():
            with self.subTest(module=path.name):
                self.assertEqual(union_annotations(ast.parse(path.read_text(encoding='utf-8'))), [])

    def test_no_other_constructs_that_need_python_3_10_or_newer(self):
        for path in modules():
            source = path.read_text(encoding='utf-8')
            tree = ast.parse(source)
            with self.subTest(module=path.name):
                self.assertEqual(newer_calls(tree), [])
                self.assertEqual(parenthesized_with(tree, source), [])
                self.assertEqual(pep701_fstrings(source), [])


class CheckerSelfTests(unittest.TestCase):
    """The checks above must actually catch what they look for."""

    def test_union_annotations(self):
        flagged = ['def f(x: int | None): pass\n', 'def f() -> list[int | str]: pass\n',
                   'x: int | None = None\n', 'class A:\n    y: "str" | None = None\n',
                   'def outer():\n    def inner(x: int | None): pass\n',
                   'async def f(*args: int | str, **kwargs: int | str): pass\n']
        for source in flagged:
            with self.subTest(source=source):
                self.assertTrue(union_annotations(ast.parse(source)))
        allowed = ['from __future__ import annotations\ndef f(x: int | None): pass\n',
                   'def f(x: "int | None"): pass\n', 'def f():\n    y: int | None = None\n',
                   'flags = 1 | 2\n', 'def f(x=1 | 2): pass\n', 'from typing import Optional\nx: Optional[int] = None\n']
        for source in allowed:
            with self.subTest(source=source):
                self.assertEqual(union_annotations(ast.parse(source)), [])

    def test_newer_calls(self):
        for source in ('zip(a, b, strict=True)\n', '@dataclass(slots=True)\nclass A: pass\n',
                       '@dataclasses.dataclass(kw_only=True)\nclass A: pass\n', 'x = field(kw_only=True)\n',
                       'isinstance(x, int | str)\n', 'issubclass(x, (int | str))\n'):
            with self.subTest(source=source):
                self.assertTrue(newer_calls(ast.parse(source)))
        for source in ('zip(a, b)\n', '@dataclass(frozen=True)\nclass A: pass\n', 'isinstance(x, (int, str))\n',
                       'os.open(p, os.O_CREAT | os.O_RDWR)\n'):
            with self.subTest(source=source):
                self.assertEqual(newer_calls(ast.parse(source)), [])

    def test_parenthesized_with(self):
        for source in ('with (open(a) as f, open(b) as g):\n    pass\n',
                       'with (\n    open(a) as f,\n    open(b) as g,\n):\n    pass\n',
                       'async def f():\n    async with (a as b, c as d):\n        pass\n',
                       'with (a, b):\n    pass\n'):  # Two context managers since Python 3.9, not a tuple.
            with self.subTest(source=source):
                self.assertTrue(parenthesized_with(ast.parse(source), source))
        for source in ('with open(a) as f, open(b) as g:\n    pass\n', 'with (a):\n    pass\n',
                       'with (open(a)) as f, open(b) as g:\n    pass\n',
                       'with a as f, \\\n        b as g:\n    pass\n', 'with (yield) as f, g:\n    pass\n'):
            with self.subTest(source=source):
                self.assertEqual(parenthesized_with(ast.parse(source), source), [])

    @unittest.skipUnless(hasattr(tokenize, 'FSTRING_START'), 'Python 3.12+ tokenizes f-strings')
    def test_pep701_fstrings(self):
        for source in ('f"{x["a"]}"\n', "f'{x['a']}'\n", 'f"{f"{x}"}"\n', 'f"{\'\\n\'.join(x)}"\n',
                       'f"""{x["a"]\n# comment\n}"""\n'):
            with self.subTest(source=source):
                self.assertTrue(pep701_fstrings(source))
        for source in ('f"{x[\'a\']}"\n', 'f"""{x["a"]}"""\n', "f'{x}\\n'\n", 'f"{x!r:>{width}}"\n',
                       '"plain \\n"\n'):
            with self.subTest(source=source):
                self.assertEqual(pep701_fstrings(source), [])


if __name__ == '__main__':
    unittest.main()
