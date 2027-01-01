#!/usr/bin/env python3
"""Check Python source against the Python adaptation of Holzmann's Power of Ten.

Usage:  python3 p10py.py PATH [PATH ...]      (files, or directories to search)

The rules were written for C. references/python.md says what each one means here.

Each finding is one line:  file:line: R<rule> VIOLATION|REVIEW  message
  VIOLATION  the code breaks the adapted rule
  REVIEW     the tool cannot decide; a person or Claude must read the code

Exit code: 0 no violations, 1 violations found, 2 bad usage or code not parsed.

This reads the syntax tree and never runs the code. It does not infer types, so
an empty report is not proof of compliance. Rule 10 (zero warnings) needs ruff
and mypy; only comments and calls that silence warnings are reported here.

Python 3.9+, standard library only.
"""

import ast
import io
import re
import sys
import tokenize
from collections import Counter
from pathlib import Path

MAX_LINES = 60        # Rule 4
MIN_ASSERTS = 2.0     # Rule 5, average per function
MAX_CONDITIONALS = 2  # Rule 8, platform, version and optional-import branches
MAX_CHAIN = 2         # Rule 9, levels of attribute or index access

SKIP_DIRS = {".git", ".venv", "venv", "env", ".tox", ".nox", "node_modules", "__pycache__",
             "site-packages", "build", "dist", ".eggs", ".mypy_cache", ".ruff_cache"}
FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
SCOPE = FUNCTION + (ast.Lambda, ast.ClassDef)
LOOPS = (ast.For, ast.AsyncFor, ast.While)
MATCH = getattr(ast, "Match", ())                    # Python 3.10+
TRY = (ast.Try, getattr(ast, "TryStar", ast.Try))    # Python 3.11+

CONSTANT = re.compile(r"_{0,2}[A-Z][A-Z0-9_]*\Z")
CHECK_CALL = re.compile(r"_?(?:assert\w*|check|ensure|require|invariant|verify)_?\Z")
SILENCER = re.compile(r"#\s*(type:\s*ignore|pyright:\s*ignore|"
                      r"(?:(?:ruff|flake8):\s*)?(?i:noqa)|ruff:\s*(?:disable|ignore|file-ignore)\b|"
                      r"pylint:\s*disable|nosec)")
MYPY = re.compile(r"#\s*[m]ypy:(.*)")    # the brackets keep the search in tests.yml from finding this line
MYPY_SETTING = re.compile(r"(?<![\w-])(no[-_])?(?:ignore[-_]errors|disable[-_]error[-_]code)"
                          r"(\s*=\s*\"?(?:false|no|off|0)(?![\w-]))?", re.I)
HTTP_VERBS = {"get", "post", "put", "patch", "delete", "head", "options", "request"}
SUBPROCESS = {"subprocess.run", "subprocess.call", "subprocess.check_call", "subprocess.check_output"}
GROWERS = {"append", "add", "extend", "insert", "update", "setdefault", "appendleft"}
RESIZERS = GROWERS | {"remove", "pop", "popitem", "clear", "discard", "popleft"}
WRAPPERS = {"enumerate", "reversed", "sorted", "list", "tuple", "set", "frozenset", "iter"}
IN_MEMORY_METHODS = {"items", "keys", "values", "split", "rsplit", "splitlines", "copy"}
PURE = {"len", "isinstance", "issubclass", "all", "any", "min", "max", "abs", "sum", "type", "set",
        "sorted", "str", "int", "float", "bool", "hasattr", "callable", "isfinite", "isnan",
        "startswith", "endswith", "isdigit", "isalnum", "is_file", "is_dir", "exists", "get",
        "keys", "values", "items", "strip", "lower", "upper", "range", "tuple", "list", "frozenset"}


class Report:
    def __init__(self):
        self.items = set()
        self.notes = []
        self.counted_loops = 0      # for loops over a named collection
        self.unresolved_calls = 0   # calls through a value

    def add(self, rule, level, mod, line, message):
        self.items.add((str(mod.path), line, rule, level, message))

    def violation(self, rule, mod, line, message):
        self.add(rule, "VIOLATION", mod, line, message)

    def review(self, rule, mod, line, message):
        self.add(rule, "REVIEW", mod, line, message)


class Func:
    """A function, or the top-level code of a module (node is the Module)."""

    def __init__(self, mod, node, name, cls=None, parent=None):
        self.mod, self.node, self.name, self.cls, self.parent = mod, node, name, cls, parent
        self.is_module = isinstance(node, ast.Module)
        self.line = 1 if self.is_module else node.lineno
        self.inner = {}
        self.nodes = list(own_nodes(node))
        self.is_async = isinstance(node, ast.AsyncFunctionDef)
        self.is_generator = any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in self.nodes)
        self.returns_value = any(
            isinstance(n, ast.Return) and n.value is not None
            and not (isinstance(n.value, ast.Constant) and n.value.value is None)
            for n in self.nodes) and not is_literal(getattr(node, "returns", None), None)
        self.params = [] if self.is_module else parameter_names(node)
        self.imports, self.stored = {}, set(self.params)    # names that hide module-level ones
        for n in [] if self.is_module else self.nodes:
            if isinstance(n, ast.ImportFrom):
                base = mod.import_base(n)
                self.imports.update({a.asname or a.name: (base, a.name) for a in n.names})
            elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                self.stored.add(n.id)


class Module:
    def __init__(self, path, root):
        self.path = path
        source = path.read_bytes()
        self.tree = ast.parse(source, str(path))
        self.is_test = path.name.startswith("test_") or path.name == "conftest.py" or "tests" in path.parts
        parts = list(path.relative_to(root).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        self.name = ".".join(parts)
        self.comments = {}
        for tok in tokenize.tokenize(io.BytesIO(source).readline):
            if tok.type == tokenize.COMMENT:
                self.comments[tok.start[0]] = tok.string
        self.code_lines = code_lines(source, self.tree)
        self.functions, self.classes, self.top = [], {}, {}
        self.imported_modules, self.imported_names = {}, {}
        self._imports()
        self.body = Func(self, self.tree, "<module>")
        self._collect(self.tree, None, None)

    def import_base(self, node):
        """Module name of a from-import, with leading dots resolved."""
        base = node.module or ""
        if node.level:
            here = self.name.split(".")
            keep = len(here) - node.level + (self.path.name == "__init__.py")
            base = ".".join(here[:max(keep, 0)] + ([base] if base else []))
        return base

    def _imports(self):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    self.imported_modules[a.asname or a.name.split(".")[0]] = (
                        a.name if a.asname else a.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                base = self.import_base(node)
                for a in node.names:
                    self.imported_names[a.asname or a.name] = (base, a.name)

    def _collect(self, node, cls, parent):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, FUNCTION):
                name = f"{cls}.{child.name}" if cls else child.name
                f = Func(self, child, name, cls, parent)
                self.functions.append(f)
                if cls and not parent:
                    self.classes[cls]["methods"][child.name] = f
                elif parent:
                    parent.inner[child.name] = f
                else:
                    self.top[child.name] = f
                self._collect(child, None, f)
            elif isinstance(child, ast.ClassDef):
                bases = [b.id for b in child.bases if isinstance(b, ast.Name)]
                if not parent:
                    self.classes[child.name] = {"methods": {}, "bases": bases}
                    self._collect(child, child.name, None)
                else:
                    self._collect(child, None, parent)
            else:
                self._collect(child, cls, parent)


# ---------------------------------------------------------------- helpers

def own_nodes(root):
    """Nodes of a function without the bodies of nested functions and classes."""
    todo = list(ast.iter_child_nodes(root))
    while todo:
        node = todo.pop()
        yield node
        if isinstance(node, FUNCTION):
            todo += node.decorator_list + node.args.defaults + [d for d in node.args.kw_defaults if d]
        elif isinstance(node, ast.ClassDef):
            todo += node.decorator_list + node.bases
        else:
            todo += ast.iter_child_nodes(node)


def code_lines(source, tree):
    """Line numbers that hold code: no blank lines, comments or docstrings."""
    skip = {tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT,
            tokenize.ENCODING, tokenize.ENDMARKER}
    lines = set()
    for tok in tokenize.tokenize(io.BytesIO(source).readline):
        if tok.type not in skip:
            lines.update(range(tok.start[0], tok.end[0] + 1))
    for node in ast.walk(tree):
        if isinstance(node, FUNCTION + (ast.ClassDef, ast.Module)) and ast.get_docstring(node, False):
            lines -= set(range(node.body[0].lineno, node.body[0].end_lineno + 1))
    return lines


def parameter_names(node):
    """Parameters whose value could be wrong: no self, _unused, *args or bool ones."""
    args = node.args
    names = []
    for a in args.posonlyargs + args.args + args.kwonlyargs:
        is_bool = isinstance(a.annotation, ast.Name) and a.annotation.id == "bool"
        if a.arg not in ("self", "cls") and not a.arg.startswith("_") and not is_bool:
            names.append(a.arg)
    return names


def dotted(node):
    """'a.b.c' for a chain of plain names, else ''."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id] + parts[::-1]) if isinstance(node, ast.Name) else ""


def call_name(mod, call):
    """Dotted name of the called function with import aliases undone."""
    name = dotted(call.func)
    head, _, rest = name.partition(".")
    if head in mod.imported_names:
        base, original = mod.imported_names[head]
        head = f"{base}.{original}" if base else original
    elif head in mod.imported_modules:
        head = mod.imported_modules[head]
    return f"{head}.{rest}" if rest else head


def keyword(call, name):
    return next((k.value for k in call.keywords if k.arg == name), None)


def is_literal(node, value):
    return isinstance(node, ast.Constant) and node.value is value


def is_constant(node):
    """Number, UPPER_CASE name, arithmetic on those, or min() with such a limit."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (int, float))
    if isinstance(node, ast.Name):
        return bool(CONSTANT.match(node.id))
    if isinstance(node, ast.Attribute):
        return bool(CONSTANT.match(node.attr))
    if isinstance(node, ast.BinOp):
        return is_constant(node.left) and is_constant(node.right)
    if isinstance(node, ast.UnaryOp):
        return is_constant(node.operand)
    if isinstance(node, ast.Call) and dotted(node.func) in ("min", "len", "int"):
        test = any if dotted(node.func) == "min" else all
        return bool(node.args) and test(is_constant(a) for a in node.args)
    return False


def names_in(node):
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def has_comment(mod, first, last):
    return any(n in mod.comments for n in range(first, last + 1))


# ---------------------------------------------------------------- rule 1

def resolve(mods, f, call):
    """The Func a call goes to, when that is certain from names alone."""
    func, mod = call.func, f.mod
    if isinstance(func, ast.Name):
        scope = f
        while scope:
            if func.id in scope.inner:
                return scope.inner[func.id]
            if func.id in scope.imports:
                base, original = scope.imports[func.id]
                return mods[base].top.get(original) if base in mods else None
            if func.id in scope.stored:
                return None
            scope = scope.parent
        if func.id in mod.top:
            return mod.top[func.id]
        if func.id in mod.classes:
            return find_method(mod, func.id, "__init__")
        base, original = mod.imported_names.get(func.id, ("", ""))
        return mods[base].top.get(original) if base in mods else None
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        owner = func.value.id
        cls = f.cls or (f.parent.cls if f.parent else None)
        if owner in ("self", "cls") and cls:
            return find_method(mod, cls, func.attr)
        if owner in mod.classes:
            return find_method(mod, owner, func.attr)
        base, original = mod.imported_names.get(owner, ("", ""))
        for name in (mod.imported_modules.get(owner), f"{base}.{original}".strip(".")):
            if name in mods:
                return mods[name].top.get(func.attr)
    return None


def find_method(mod, cls, name):
    seen, todo = set(), [cls]
    while todo:
        current = todo.pop(0)
        if current in seen or current not in mod.classes:
            continue
        seen.add(current)
        if name in mod.classes[current]["methods"]:
            return mod.classes[current]["methods"][name]
        todo += mod.classes[current]["bases"]
    return None


def check_recursion(mods, funcs, report):
    """Report every cycle in the call graph (strongly connected components, iterative)."""
    number = {id(f): k for k, f in enumerate(funcs)}
    graph = []
    for f in funcs:
        targets = (resolve(mods, f, n) for n in f.nodes if isinstance(n, ast.Call))
        graph.append(sorted({number[id(t)] for t in targets if t and id(t) in number}))
    index, low, on_stack, stack = {}, {}, set(), []
    for root in range(len(funcs)):
        work = [] if root in index else [(root, 0)]
        while work:
            node, k = work.pop()
            if k == 0:
                index[node] = low[node] = len(index)
                stack.append(node)
                on_stack.add(node)
            else:
                low[node] = min(low[node], low[graph[node][k - 1]])
            while k < len(graph[node]) and graph[node][k] in index:
                if graph[node][k] in on_stack:
                    low[node] = min(low[node], index[graph[node][k]])
                k += 1
            if k < len(graph[node]):
                work += [(node, k + 1), (graph[node][k], 0)]
            elif low[node] == index[node]:
                group = []
                while not group or group[-1] != node:
                    group.append(stack.pop())
                    on_stack.discard(group[-1])
                if len(group) > 1 or node in graph[node]:
                    group = [funcs[g] for g in sorted(group)]
                    kind = "indirect recursion between" if len(group) > 1 else "direct recursion in"
                    report.violation(1, group[0].mod, group[0].line,
                                     f"{kind} {', '.join(g.name for g in group)}")


def check_jumps(f, report):
    for node in f.nodes:
        if isinstance(node, TRY):
            caught = {n for h in node.handlers if h.type for n in names_in(h.type)}
            inner = [n for s in node.body for n in [s, *own_nodes(s)]]
            for n in inner:
                if isinstance(n, ast.Raise) and n.exc is not None and names_in(n.exc) & caught:
                    report.review(1, f.mod, n.lineno, "raise caught in the same function: works as a goto")
        elif isinstance(node, ast.Call):
            name = call_name(f.mod, node)
            if name == "sys.setrecursionlimit":
                report.violation(1, f.mod, node.lineno, "sys.setrecursionlimit()")
            elif name == "os._exit":
                report.violation(1, f.mod, node.lineno, "os._exit() skips all cleanup")
            elif name in ("sys.exit", "exit", "quit") and not f.is_module and f.name != "main":
                report.review(1, f.mod, node.lineno, f"{name}() outside main: return an error instead")


# ---------------------------------------------------------------- rule 2

def leaves_loop(loop):
    """True if code in the loop body can end the loop."""
    todo = [(s, False) for s in loop.body]
    while todo:
        node, nested = todo.pop()
        if isinstance(node, (ast.Return, ast.Raise)) or (isinstance(node, ast.Break) and not nested):
            return True
        if not isinstance(node, SCOPE):
            nested = nested or isinstance(node, LOOPS)
            todo += [(c, nested) for c in ast.iter_child_nodes(node)]
    return False


def advances(name, statements):
    """True if a top-level statement of the body assigns `name`."""
    for s in statements:
        targets = s.targets if isinstance(s, ast.Assign) else [s.target] if isinstance(
            s, (ast.AugAssign, ast.AnnAssign)) else []
        if any(ast.unparse(t) == name for t in targets):
            return True
    return False


def check_while(f, loop, report):
    line = loop.lineno
    if isinstance(loop.test, ast.Constant) and loop.test.value:
        if leaves_loop(loop):
            report.violation(2, f.mod, line, "endless loop with an exit: no upper bound")
        else:
            report.review(2, f.mod, line, "endless loop: allowed only if meant never to end (service)")
        return
    parts = loop.test.values if isinstance(loop.test, ast.BoolOp) and isinstance(
        loop.test.op, ast.And) else [loop.test]
    reason = "no comparison with a constant upper bound in the condition"
    skips = any(isinstance(n, ast.Continue) for s in loop.body for n in [s, *own_nodes(s)])
    for part in parts:
        if not (isinstance(part, ast.Compare) and len(part.ops) == 1):
            continue
        left, right, up = part.left, part.comparators[0], isinstance(part.ops[0], (ast.Lt, ast.LtE))
        if isinstance(part.ops[0], (ast.Gt, ast.GtE)) and is_constant(left):
            left, right, up = right, left, True
        if not is_constant(right):
            continue
        if not up:
            reason = "counts down, so the start value is the bound: confirm it is limited"
        elif skips or not advances(ast.unparse(left), loop.body):
            reason = f"cannot see '{ast.unparse(left)}' advance on every iteration"
        else:
            return
    report.review(2, f.mod, line, f"bound not shown: {reason}")


def source_kind(f, node):
    """'fixed', 'collection', 'endless' or 'unknown' for the thing a for loop runs over."""
    if isinstance(node, (ast.List, ast.Tuple, ast.Set, ast.Dict, ast.Constant)):
        return "fixed"
    if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript, ast.ListComp, ast.SetComp,
                         ast.DictComp, ast.BinOp, ast.BoolOp)):
        return "collection"
    if isinstance(node, ast.Starred):
        return source_kind(f, node.value)
    if not isinstance(node, ast.Call):
        return "unknown"
    name = call_name(f.mod, node)
    if name == "range":
        if all(is_constant(a) for a in node.args):
            return "fixed"
        sized = all(is_constant(a) or (isinstance(a, ast.Call) and dotted(a.func) == "len")
                    for a in node.args)
        return "collection" if sized else "range"
    if name in ("itertools.count", "itertools.cycle") or (
            name == "itertools.repeat" and len(node.args) < 2):
        return "endless"
    if name == "itertools.islice":
        return "fixed" if len(node.args) > 1 and is_constant(node.args[-1]) else "unknown"
    if name == "iter" and len(node.args) == 2:
        return "unknown"
    if name in WRAPPERS and node.args:
        return source_kind(f, node.args[0])
    if name in ("zip", "map", "filter") and node.args:
        kinds = [source_kind(f, a) for a in (node.args if name == "zip" else node.args[1:])]
        return next((k for k in ("fixed", "collection", "range", "endless") if k in kinds), "unknown")
    if isinstance(node.func, ast.Attribute) and node.func.attr in IN_MEMORY_METHODS:
        return "collection"
    return "unknown"


def check_for(f, loop, report):
    line, mod = loop.lineno, f.mod
    if isinstance(loop, ast.AsyncFor):
        report.review(2, mod, line, "async for: confirm the stream has an end and a limit")
        return
    kind = source_kind(f, loop.iter)
    if kind == "endless":
        level = report.violation if leaves_loop(loop) else report.review
        level(2, mod, line, f"{ast.unparse(loop.iter)} never ends: no upper bound")
    elif kind == "range":
        report.review(2, mod, line, f"{ast.unparse(loop.iter)}: the limit is not a visible constant")
    elif kind == "unknown":
        report.review(2, mod, line, f"loops over {ast.unparse(loop.iter)[:60]}: confirm it is finite and limited")
    elif kind == "collection":
        report.counted_loops += 1
    target = loop.iter
    while isinstance(target, ast.Call) and target.args and dotted(target.func) in ("enumerate", "iter"):
        target = target.args[0]
    if isinstance(target, ast.Call) and isinstance(target.func, ast.Attribute) and not target.args:
        target = target.func.value          # d.items()
    if not isinstance(target, (ast.Name, ast.Attribute)):
        return
    text = ast.unparse(target)
    for n in (n for s in loop.body for n in [s, *own_nodes(s)]):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr in RESIZERS and ast.unparse(n.func.value) == text):
            report.violation(2, mod, n.lineno, f"changes '{text}' while looping over it")


def check_waits(f, report):
    """A call that can block for ever is an unbounded loop in someone else's code."""
    for node in f.nodes:
        if not isinstance(node, ast.Call):
            continue
        name = call_name(f.mod, node)
        head, _, verb = name.rpartition(".")
        blocking = (name in SUBPROCESS or name == "urllib.request.urlopen"
                    or (head == "requests" and verb in HTTP_VERBS))
        session = "session" in head.lower() and verb in HTTP_VERBS
        if not (blocking or session):
            continue
        timeout = keyword(node, "timeout")
        if any(k.arg is None for k in node.keywords) and timeout is None:
            report.review(2, f.mod, node.lineno, f"{name}(**...): confirm a timeout is passed")
        elif timeout is None or is_literal(timeout, None):
            if name == "urllib.request.urlopen" and len(node.args) > 2:
                continue
            level = report.violation if blocking else report.review
            level(2, f.mod, node.lineno, f"{name}() without a timeout can wait for ever")


# ---------------------------------------------------------------- rules 3 to 6

def check_memory(f, report):
    mod = f.mod
    for node in f.nodes:
        if isinstance(node, FUNCTION):
            for d in node.decorator_list:
                target = d.func if isinstance(d, ast.Call) else d
                name = call_name(mod, ast.Call(func=target, args=[], keywords=[]))
                limit = (keyword(d, "maxsize") or (d.args[0] if d.args else None)) if isinstance(
                    d, ast.Call) else ast.Constant(128)
                if name == "functools.cache" or (name == "functools.lru_cache" and is_literal(limit, None)):
                    report.violation(3, mod, d.lineno, f"cache on {node.name} has no size limit")
        if not isinstance(node, ast.Call):
            continue
        name = call_name(mod, node)
        if name in ("queue.Queue", "queue.LifoQueue", "queue.PriorityQueue", "asyncio.Queue",
                    "multiprocessing.Queue", "queue.SimpleQueue"):
            if not node.args and keyword(node, "maxsize") is None:
                report.review(3, mod, node.lineno, f"{name}() has no size limit")
        elif name == "collections.deque" and len(node.args) < 2 and keyword(node, "maxlen") is None:
            report.review(3, mod, node.lineno, "deque without maxlen has no size limit")
        elif (isinstance(node.func, ast.Attribute) and not node.args and not node.keywords
              and node.func.attr in ("read", "readlines", "read_text", "read_bytes")):
            report.review(3, mod, node.lineno,
                          f".{node.func.attr}() loads everything: confirm a size limit")


def module_variables(mod):
    """Plain module-level names: {name: (line, is_container)}."""
    found = {}
    for s in mod.tree.body:
        targets = s.targets if isinstance(s, ast.Assign) else [s.target] if isinstance(
            s, ast.AnnAssign) and s.value else []
        for t in targets:
            value = s.value
            if isinstance(value, ast.Call) and dotted(value.func).split(".")[-1] in (
                    "TypeVar", "ParamSpec", "NewType", "TypeVarTuple"):
                continue
            if isinstance(t, ast.Name) and not (t.id.startswith("__") and t.id.endswith("__")):
                box = isinstance(value, (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp)) or (
                    isinstance(value, ast.Call) and dotted(value.func).split(".")[-1] in
                    ("list", "dict", "set", "deque", "defaultdict", "OrderedDict", "Counter"))
                found[t.id] = (s.lineno, box)
    return found


def check_module_state(mod, report):
    variables = module_variables(mod)
    users = {name: set() for name in variables}
    for f in mod.functions:
        for n in f.nodes:
            if isinstance(n, ast.Name) and n.id in users:
                users[n.id].add(f.name)
            box, line = None, getattr(n, "lineno", 0)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in GROWERS:
                box = n.func.value
            elif isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Store):
                box = n.value
            if (isinstance(box, ast.Name) and variables.get(box.id, (0, False))[1]
                    and box.id not in f.params):
                report.review(3, mod, line,
                              f"module-level '{box.id}' can grow in {f.name}: confirm a limit")
    outside = {n.id for n in mod.body.nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
    for name, (line, _) in variables.items():
        if CONSTANT.match(name) or name in outside or len(users[name]) != 1:
            continue        # constants at the top of the file are normal Python
        level = report.violation if name.startswith("_") else report.review
        level(6, mod, line, f"'{name}' has module scope but only {next(iter(users[name]))} uses it")


def check_scope(f, report):
    for node in f.nodes:
        if isinstance(node, ast.Global):
            report.violation(6, f.mod, node.lineno, f"global {', '.join(node.names)}")
        elif isinstance(node, ast.Nonlocal):
            report.review(6, f.mod, node.lineno, f"nonlocal {', '.join(node.names)}: pass and return it instead")
    if f.is_module:
        return
    for d in f.node.args.defaults + [d for d in f.node.args.kw_defaults if d]:
        if isinstance(d, (ast.List, ast.Dict, ast.Set)) or (
                isinstance(d, ast.Call) and dotted(d.func) in ("list", "dict", "set")):
            report.violation(6, f.mod, d.lineno, f"{f.name}: default value is shared between calls")


def check_length(f, report):
    if f.is_module and f.mod.functions:
        # Next to functions, top-level code is mostly tables and types, so only statements count.
        size = sum(isinstance(n, ast.stmt) and not isinstance(n, FUNCTION + (
            ast.ClassDef, ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign)) for n in f.nodes)
    elif f.is_module:
        size = len(f.mod.code_lines)
    else:
        rows = set(range(f.node.lineno, f.node.end_lineno + 1))
        size = max(len(rows & f.mod.code_lines), sum(isinstance(n, ast.stmt) for n in f.nodes))
    if size > MAX_LINES:
        what = "top-level code" if f.is_module else f.name
        report.violation(4, f.mod, f.line, f"{what} is {size} lines (limit {MAX_LINES})")


def fixed_outcome(node, test):
    """True for assert True, assert (x, "text") and check(1); not for assertEqual(2, x)."""
    if not test:
        return False
    if isinstance(node, ast.Call) and "assert" in dotted(node.func).lower() and len(test) > 1:
        return all(isinstance(t, ast.Constant) for t in test)
    return isinstance(test[0], ast.Constant) or (isinstance(test[0], ast.Tuple) and bool(test[0].elts))


def check_assertions(f, report):
    """Return the number of checks that count: guards that raise, assert, check(...)."""
    count = 0
    for node in f.nodes:
        if isinstance(node, ast.If) and isinstance(node.body[-1], ast.Raise):
            if isinstance(node.test, ast.Constant):
                report.violation(5, f.mod, node.lineno, "check can never change outcome")
            else:
                count += 1
            continue
        if isinstance(node, ast.Assert):
            test = [node.test]
        elif isinstance(node, ast.Call) and CHECK_CALL.match(dotted(node.func).split(".")[-1]):
            test = node.args
        else:
            continue
        line = node.lineno
        if fixed_outcome(node, test):
            report.violation(5, f.mod, line, "assertion can never change outcome")
            continue
        count += 1
        parts = [n for t in test for n in ast.walk(t)]
        if any(isinstance(n, (ast.NamedExpr, ast.Await, ast.Yield)) for n in parts):
            report.violation(5, f.mod, line, "side effect inside an assertion")
        elif any(isinstance(n, ast.Call) and not (
                set([getattr(n.func, "id", getattr(n.func, "attr", ""))]) & PURE) for n in parts):
            report.review(5, f.mod, line, "function call inside an assertion: confirm no side effect")
        if isinstance(node, ast.Assert) and not f.mod.is_test:
            report.review(5, f.mod, line, "assert is removed by python -O: use a guard that raises")
    return count


# ---------------------------------------------------------------- rule 7

def check_handlers(f, report):
    for node in f.nodes:
        if isinstance(node, ast.With):
            for item in node.items:
                if (isinstance(item.context_expr, ast.Call)
                        and call_name(f.mod, item.context_expr) == "contextlib.suppress"
                        and not has_comment(f.mod, node.lineno - 1, node.lineno)):
                    report.review(7, f.mod, node.lineno, "suppress(): add a comment saying why it is safe")
        if not isinstance(node, ast.ExceptHandler):
            continue
        inner = [n for s in node.body for n in [s, *own_nodes(s)]]
        reraises = any(isinstance(n, ast.Raise) for n in inner)
        silent = all(isinstance(s, (ast.Pass, ast.Continue)) or (
            isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)) for s in node.body)
        broad = node.type is None or names_in(node.type) & {"Exception", "BaseException"}
        if node.type is None and not reraises:
            report.violation(7, f.mod, node.lineno, "bare except: hides every error, even Ctrl+C")
        elif silent:
            commented = has_comment(f.mod, node.lineno, node.end_lineno)
            level = report.review if commented and not broad else report.violation
            level(7, f.mod, node.lineno, "error is caught and ignored")
        elif broad and not reraises:
            report.review(7, f.mod, node.lineno, "catches every exception: confirm the caller learns of it")


def check_returns(mods, f, report):
    texts = {n.attr for n in f.nodes if isinstance(n, ast.Attribute)}
    awaited = {id(n.value) for n in f.nodes if isinstance(n, ast.Await)}
    for node in f.nodes:
        if isinstance(node, ast.Call):
            name = call_name(f.mod, node)
            head, _, verb = name.rpartition(".")
            if (head == "requests" and verb in HTTP_VERBS
                    and not texts & {"raise_for_status", "status_code", "ok"}):
                report.review(7, f.mod, node.lineno, f"{name}(): HTTP status not checked in {f.name}")
            if name == "subprocess.run" and not is_literal(keyword(node, "check"), True) and not (
                    texts & {"returncode", "check_returncode"}):
                report.violation(7, f.mod, node.lineno, "subprocess.run(): exit code not checked (check=True)")
        if not isinstance(node, ast.Expr):
            continue
        value = node.value.value if isinstance(node.value, ast.Await) else node.value
        if not isinstance(value, ast.Call):
            continue
        name, target = call_name(f.mod, value), resolve(mods, f, value)
        if name in ("os.system", "subprocess.call"):
            report.violation(7, f.mod, node.lineno, f"exit code of {name}() ignored")
        elif target and target.name.endswith("__init__"):
            continue
        elif target and target.is_async and id(value) not in awaited:
            report.violation(7, f.mod, node.lineno, f"{target.name}() is async and never awaited: it does not run")
        elif target and target.is_generator:
            report.violation(7, f.mod, node.lineno, f"{target.name}() is a generator: calling it alone does nothing")
        elif target and target.returns_value and not CHECK_CALL.match(target.name.split(".")[-1]):
            report.violation(7, f.mod, node.lineno, f"return value of {target.name}() ignored")


def check_params(f, report):
    tested = set()
    for n in f.nodes:
        if isinstance(n, (ast.If, ast.While, ast.IfExp, ast.Assert)):
            tested |= names_in(n.test)
        elif isinstance(n, (ast.Compare, ast.BoolOp)):
            tested |= names_in(n)
        elif isinstance(n, MATCH):
            tested |= names_in(n.subject)
        elif isinstance(n, ast.Call) and CHECK_CALL.match(dotted(n.func).split(".")[-1]):
            tested |= names_in(n)
    missing = [p for p in f.params if p not in tested]
    if missing and not f.mod.is_test and not CHECK_CALL.match(f.name):
        report.review(7, f.mod, f.line, f"{f.name}: parameter never tested: {', '.join(missing)}")


# ---------------------------------------------------------------- rules 8 to 10

def check_dynamic(f, report):
    """Return the number of platform, version and optional-import branches."""
    mod, branches = f.mod, 0
    for node in f.nodes:
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names):
            report.violation(8, mod, line, f"from {node.module} import *")
        elif isinstance(node, ast.ClassDef) and any(k.arg == "metaclass" for k in node.keywords):
            if "ABCMeta" not in names_in(node):
                report.review(8, mod, line, f"class {node.name} uses a metaclass")
        elif isinstance(node, ast.Call):
            name = call_name(mod, node)
            if name in ("eval", "exec", "__import__"):
                report.violation(8, mod, line, f"{name}()")
            elif name == "importlib.import_module" and not (
                    node.args and isinstance(node.args[0], ast.Constant)):
                report.review(8, mod, line, "imports a module chosen at run time")
            elif name in ("getattr", "setattr", "delattr") and len(node.args) > 1 and not isinstance(
                    node.args[1], ast.Constant):
                report.review(8, mod, line, f"{name}() with a name chosen at run time")
            elif name in ("globals", "locals"):
                report.review(8, mod, line, f"{name}()")
            elif name in ("warnings.filterwarnings", "warnings.simplefilter") and node.args and (
                    is_literal(node.args[0], "ignore") or getattr(node.args[0], "value", "") == "ignore"):
                report.violation(10, mod, line, f"{name}('ignore') silences warnings: fix the cause")
        elif isinstance(node, (ast.Assign, ast.AugAssign)):
            for t in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if (isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name)
                        and t.value.id in mod.imported_modules):
                    report.violation(8, mod, line, f"replaces {ast.unparse(t)} at run time")
        if isinstance(node, (ast.If, ast.IfExp)):
            used = {dotted(n) for n in ast.walk(node.test) if isinstance(n, ast.Attribute)}
            if used & {"sys.platform", "sys.version_info", "os.name", "platform.system"}:
                branches += 1
                report.review(8, mod, line, "platform or version branch: justify it in a comment")
        elif isinstance(node, TRY) and any(
                h.type and names_in(h.type) & {"ImportError", "ModuleNotFoundError"} for h in node.handlers):
            branches += 1
            report.review(8, mod, line, "optional import: each one doubles the versions to test")
    return branches


def check_indirection(f, report):
    parents = {id(c): n for n in f.nodes for c in ast.iter_child_nodes(n)}
    imported = set(f.mod.imported_modules) | set(f.mod.imported_names) | set(f.mod.classes)
    for node in f.nodes:
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Subscript):
                report.unresolved_calls += 1
                report.violation(9, f.mod, node.lineno, f"calls {ast.unparse(func)[:50]}: target chosen at run time")
            elif isinstance(func, ast.Call) and dotted(func.func) == "getattr":
                report.unresolved_calls += 1
                report.violation(9, f.mod, node.lineno, "calls getattr(...): target chosen at run time")
            elif isinstance(func, ast.Name) and func.id in f.params:
                report.unresolved_calls += 1
                report.review(9, f.mod, node.lineno, f"calls '{func.id}', a function passed in")
        if not isinstance(node, (ast.Attribute, ast.Subscript)):
            continue
        parent = parents.get(id(node))
        if isinstance(parent, (ast.Attribute, ast.Subscript)) and parent.value is node:
            continue                                # only the outermost link
        depth, inner = 0, node
        if isinstance(parent, ast.Call) and parent.func is node and isinstance(node, ast.Attribute):
            inner = node.value                      # a method name is not a level
        while isinstance(inner, (ast.Attribute, ast.Subscript)):
            depth += 1
            inner = inner.value
        if isinstance(inner, ast.Name):
            if inner.id in imported:
                continue
            depth -= inner.id in ("self", "cls")
        if depth > MAX_CHAIN:
            report.review(9, f.mod, node.lineno, f"{ast.unparse(node)[:60]}: {depth} levels deep, check each one")


def silencer(comment):
    """Return the part of a comment that hides a warning, or ""."""
    m = SILENCER.search(comment)
    if m:
        return m[1]
    settings = MYPY.search(comment)
    for m in MYPY_SETTING.finditer(settings[1] if settings else ""):
        if bool(m[1]) == bool(m[2]):    # "ignore-errors" and "no-ignore-errors=false" both hide errors
            return f"mypy: {m[0]}"
    return ""


def check_silencers(mod, report):
    for line, text in mod.comments.items():
        found = silencer(text)
        if found:
            report.violation(10, mod, line, f"'{found}' silences a warning: fix the cause instead")


# ---------------------------------------------------------------- main

def collect(args):
    paths, skipped = [], set()
    for arg in args:
        path = Path(arg)
        if path.is_file():
            paths.append((path, path.parent))
        elif path.is_dir():
            for p in sorted(path.rglob("*.py")):
                hit = SKIP_DIRS & set(p.relative_to(path).parts[:-1])
                skipped |= hit
                if not hit and p.is_file():
                    paths.append((p, path))
        else:
            sys.exit(usage_error(f"no such file or directory: {arg}"))
    return list(dict(paths).items()), skipped


def usage_error(message):
    print(f"p10py: {message}", file=sys.stderr)
    return 2


def main(args):
    if not args or args[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0 if args else 2
    paths, skipped = collect(args)
    if not paths:
        return usage_error("no .py files found")
    report, mods, failed = Report(), {}, 0
    loaded = []
    for path, root in paths:
        try:
            mod = Module(path, root)
        except (SyntaxError, ValueError, tokenize.TokenError) as error:
            report.notes.append(f"{path}: not parsed ({error}); not checked")
            failed += 1
            continue
        loaded.append(mod)
        mods.setdefault(mod.name, mod)
        mods.setdefault(f"{root.resolve().name}.{mod.name}", mod)   # scan started inside the package

    funcs = [f for m in loaded for f in m.functions]
    asserts = branches = 0
    for f in funcs + [m.body for m in loaded]:
        check_jumps(f, report)
        for node in f.nodes:
            if isinstance(node, ast.While):
                check_while(f, node, report)
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                check_for(f, node, report)
        check_waits(f, report)
        check_memory(f, report)
        check_length(f, report)
        asserts += check_assertions(f, report)
        check_scope(f, report)
        check_handlers(f, report)
        check_returns(mods, f, report)
        check_params(f, report)
        branches += check_dynamic(f, report)
        check_indirection(f, report)
    check_recursion(mods, funcs, report)
    for mod in loaded:
        check_module_state(mod, report)
        check_silencers(mod, report)

    # A file without functions is one function: its top-level code.
    units = len(funcs) + sum(not m.functions and bool(m.tree.body) for m in loaded)
    return summary(report, len(loaded), units, asserts, branches, failed, skipped)


def summary(report, files, units, asserts, branches, failed, skipped):
    density = asserts / units if units else 0.0
    totals = Counter((rule, level) for _, _, rule, level, _ in report.items)
    if units and density < MIN_ASSERTS:
        totals[5, "VIOLATION"] += 1
    if branches > MAX_CONDITIONALS:
        totals[8, "VIOLATION"] += 1
    for path, line, rule, level, message in sorted(report.items):
        print(f"{path}:{line}: R{rule} {level}  {message}")
    print(f"\nFiles {files}, functions {units}, assertions and guards {asserts}")
    if units:
        verdict = "ok" if density >= MIN_ASSERTS else "VIOLATION"
        print(f"R5 assertion density {density:.2f} per function (minimum {MIN_ASSERTS}): {verdict}")
    verdict = "ok" if branches <= MAX_CONDITIONALS else "VIOLATION"
    print(f"R8 platform, version and optional-import branches {branches} (maximum {MAX_CONDITIONALS}): {verdict}")
    for rule in range(1, 11):
        v, r = totals[rule, "VIOLATION"], totals[rule, "REVIEW"]
        if v or r:
            print(f"R{rule}: {v} violation(s), {r} to review")
    if report.counted_loops:
        print(f"R2: {report.counted_loops} for loop(s) over a named collection accepted without proof; "
              "they are bounded only if the collection is (Rule 3)")
    print("Not checked here: R10 ruff and mypy warnings, types, values that arrive at run time.")
    if report.unresolved_calls:
        print(f"NOTE {report.unresolved_calls} call(s) through a value: absence of recursion is not shown (Rule 1)")
    if skipped:
        print(f"NOTE skipped folders: {', '.join(sorted(skipped))}")
    for note in report.notes:
        print(f"NOTE {note}")
    if failed:
        return 2
    return 1 if any(level == "VIOLATION" and n for (_, level), n in totals.items()) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
