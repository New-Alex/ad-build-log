"""Small, deterministic changes to changed lines for test sensitivity checks."""
import ast
from dataclasses import dataclass
from difflib import SequenceMatcher
import io
from pathlib import Path
import re
import tokenize


@dataclass(frozen=True)
class Change:
    path: str
    line: int
    original: str
    replacement: str
    contents: bytes | None


SOURCE = {".py", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".rs"}
OPERATORS = {"<": "<=", "<=": "<", ">": ">=", ">=": ">", "==": "!=",
             "!=": "==", "===": "!==", "!==": "===", "and": "or", "or": "and",
             "&&": "||", "||": "&&", "True": "False", "False": "True",
             "true": "false", "false": "true"}
OTHER_TOKEN = re.compile(
    r"""//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`|"""
    r"===|!==|<=|>=|==|!=|&&|\|\||=>|<<|>>|<|>|\b(?:true|false|return)\b|\b\d+\b|\w+"
)
PY_ASSERTS = re.compile(r"(?:^assert$|^assert[A-Z])")
NATIVE_ASSERTS = re.compile(r"\b(?:expect|assert\w*(?:\.\w+)?|require\.[A-Z]\w*|Errorf?|Fatalf?)\s*[!(]")
NATIVE_SKIP = re.compile(r"\.(?:skip|only)\s*\(|\b\w+\.Skip(?:f|Now)?\s*\(|#\[ignore(?:\s|=|\])")


def opcodes(before, after):
    left = (before or b"").splitlines(keepends=True)
    right = (after or b"").splitlines(keepends=True)
    matches = SequenceMatcher(None, left, right, autojunk=False)
    return left, right, [parts for parts in matches.get_opcodes() if parts[0] != "equal"]


def rollbacks(path, before, after):
    if before is None or after is None:
        yield Change(path, 1, "new file" if before is None else "deleted file", "restore base", before)
        return
    left, right, sections = opcodes(before, after)
    for _, start, end, first, last in sections:
        contents = b"".join(right[:first] + left[start:end] + right[last:])
        yield Change(path, first + 1, f"lines {first + 1}–{max(first + 1, last)}", "restore base", contents)


def replacement(value, python):
    if value == "return" and python:
        return None  # Replaced as an AST node, including the original expression.
    if value.isdecimal() and len(value) < 16:
        return str(int(value) + 1)
    return OPERATORS.get(value)


def python_spans(source):
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)

    def column(line, position):
        return len(lines[line - 1].encode("utf-8")[:position].decode("utf-8"))

    for item in ast.walk(tree):
        if isinstance(item, ast.Return) and item.value is not None and item.end_lineno == item.lineno:
            start = column(item.lineno, item.col_offset)
            end = column(item.lineno, item.end_col_offset)
            yield item.lineno, start, end, "return None"
    tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    for index, token in enumerate(tokens):
        if token.string == "is" and tokens[index + 1].string != "not":
            yield token.start[0], token.start[1], token.end[1], "is not"
        if token.type in {tokenize.OP, tokenize.NAME, tokenize.NUMBER} and (new := replacement(token.string, True)):
            yield token.start[0], token.start[1], token.end[1], new


def native_spans(source):
    offsets = [0]
    for line in source.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(line))
    import bisect
    for token in OTHER_TOKEN.finditer(source):
        new = replacement(token[0], False)
        end = token.end()
        if token[0] == "return":
            expression = re.match(r"[ \t]+[^;\r\n}]+", source[end:])
            if expression:
                end += expression.end()
                new = "return"
        if new:
            line = bisect.bisect_right(offsets, token.start())
            offset = offsets[line - 1]
            yield line, token.start() - offset, end - offset, new


def mutations(path, before, after):
    if after is None:
        return
    _, _, sections = opcodes(before, after)
    modified = {line + 1 for _, _, _, first, last in sections for line in range(first, last)}
    python = path.endswith(".py")
    try:
        source = after.decode("utf-8")
        lines = source.splitlines(keepends=True)
        for line, start, end, substituted in (python_spans(source) if python else native_spans(source)):
            if line not in modified:
                continue
            original = lines[line - 1]
            text = "".join(lines[:line - 1]) + original[:start] + substituted + original[end:] + "".join(lines[line:])
            if python:
                try:
                    compile(text, path, "exec", dont_inherit=True)
                except SyntaxError:
                    continue
            yield Change(path, line, original[start:end], substituted, text.encode("utf-8"))
    except (SyntaxError, UnicodeError, tokenize.TokenError):
        return


def python_warnings(contents):
    text = (contents or b"").decode("utf-8", errors="replace")
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {}, {}
    suspicious, assertions = {}, {}
    for item in ast.walk(tree):
        name = None
        if isinstance(item, ast.Call):
            expression = ast.unparse(item.func)
            name = expression.rsplit(".", 1)[-1]
            if name in {"skip", "skipIf", "skipUnless", "skipTest", "xfail"} or (
                ".mark.skip" in expression or ".mark.xfail" in expression
            ):
                suspicious[item.lineno] = "Added a skip or expected failure"
            elif PY_ASSERTS.match(name):
                assertions[item.lineno] = name
        elif isinstance(item, ast.Attribute) and re.search(r"\.mark\.(?:skip\w*|xfail)$", ast.unparse(item)):
            suspicious[item.lineno] = "Added a skip or expected failure"
        elif isinstance(item, ast.Assert):
            assertions[item.lineno] = "assert"
            if isinstance(item.test, ast.Constant) and item.test.value is True:
                suspicious[item.lineno] = "Assertion is always true"
        elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test"):
            body = item.body[1:] if ast.get_docstring(item) is not None else item.body
            if body and all(isinstance(child, ast.Pass) for child in body):
                suspicious[body[0].lineno] = "Test body only contains pass"
    return suspicious, assertions


def python_test_lines(path, contents, test):
    selector = test.partition("[")[0]
    module = path.removesuffix(".py").replace("/", ".")
    if "::" in selector:
        filename, *parts = selector.split("::")
        if path != filename and not path.endswith("/" + filename):
            return set()
        name = ".".join(parts)
    else:
        name = selector
    try:
        tree = ast.parse(contents or b"")
    except (SyntaxError, ValueError):
        return set()

    def span(node):
        start = min((item.lineno for item in node.decorator_list), default=node.lineno)
        return range(start, node.end_lineno + 1)

    def collect(body, classes=()):
        for item in body:
            if isinstance(item, ast.ClassDef):
                nested = set(collect(item.body, (*classes, item.name)))
                if nested:
                    yield from nested
                    for decorator in item.decorator_list:
                        yield from range(decorator.lineno, decorator.end_lineno + 1)
            elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualified = ".".join((*classes, item.name))
                if name in {item.name, qualified, f"{module}.{qualified}"}:
                    yield from span(item)
                elif name.endswith("." + qualified):
                    selected_module = name.removesuffix("." + qualified)
                    if module.endswith("." + selected_module):
                        yield from span(item)

    return set(collect(tree.body))


NATIVE_TEST = re.compile(
    r"""\b(?:it|test)(?:\.(?:skip|only))?\s*\(\s*(['"])([^\n]+?)\1|"""
    r"(?m:^[ \t]*(?:#\[[^\n]*\][ \t]*\n[ \t]*)*(?:func|fn)\s+(?P<function>\w+)[^\n{]*\{)"
)
DELIMITER = re.compile(r"""//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[(){}]""")


def native_test_lines(path, contents, test):
    text = (contents or b"").decode("utf-8", errors="replace")
    qualifier, sep, name = test.partition("::")
    if not sep:
        name = qualifier
    elif Path(qualifier).suffix in SOURCE and (
        path != qualifier and not path.endswith("/" + qualifier)
    ):
        return set()
    lines = set()
    for match in NATIVE_TEST.finditer(text):
        title = match[2] or match["function"]
        if match[2]:
            matches = name == title or name.endswith(" " + title)
            opening, closing = "(", ")"
            start = text.index("(", match.start())
        else:
            matches = name.split("/", 1)[0].rsplit("::", 1)[-1] == title
            opening, closing = "{", "}"
            start = match.end() - 1
        if not matches:
            continue
        depth = 0
        for token in DELIMITER.finditer(text, start):
            if token[0] == opening:
                depth += 1
            elif token[0] == closing:
                depth -= 1
                if not depth:
                    first = text.count("\n", 0, match.start()) + 1
                    last = text.count("\n", 0, token.end()) + 1
                    lines.update(range(first, last + 1))
                    break
    return lines


def weakened(path, before, after, test=None):
    old, new, sections = opcodes(before, after)
    old_lines = [line.decode("utf-8", errors="replace").strip() for line in old]
    new_lines = [line.decode("utf-8", errors="replace").strip() for line in new]
    python = path.endswith(".py")
    flags, previous, current = {}, {}, {}
    if python:
        _, previous = python_warnings(before)
        flags, current = python_warnings(after)
    else:
        flags = {i: "Added a skip or selected only one test" for i, line in enumerate(new_lines, 1)
                 if NATIVE_SKIP.search(line)}
        previous = {i: "assert" for i, line in enumerate(old_lines, 1) if NATIVE_ASSERTS.search(line)}
        current = {i: "assert" for i, line in enumerate(new_lines, 1) if NATIVE_ASSERTS.search(line)}
    if test is not None:
        scope = python_test_lines if python else native_test_lines
        old_scope = scope(path, before, test)
        new_scope = scope(path, after, test)
        previous = {line: kind for line, kind in previous.items() if line in old_scope}
        current = {line: kind for line, kind in current.items() if line in new_scope}
        flags = {line: reason for line, reason in flags.items() if line in new_scope}
    for _, first, last, start, end in sections:
        for line in range(start + 1, end + 1):
            if line in flags:
                yield {"path": path, "line": line, "quote": new_lines[line - 1], "reason": flags[line]}
        removed = [line for line in previous if first < line <= last]
        added = [line for line in current if start < line <= end]
        if removed and any(previous[line] not in {current[other] for other in added} for line in removed):
            reason = "Removed or replaced an assertion"
        elif len(removed) > len(added):
            reason = "Removed an assertion"
        else:
            continue
        line = added[0] if added else min(start + 1, max(1, len(new_lines)))
        yield {"path": path, "line": line, "quote": old_lines[removed[0] - 1], "reason": reason}
