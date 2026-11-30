#!/usr/bin/env python3
"""Cache dependency graph and invalidation audit (wb PERF-CACHE). Docs: docs/be-cache.md#the-ci-graph.

For every function decorated ``@cached(...)`` under ``app/`` this builds, from the source alone (stdlib
``ast``; nothing is imported or executed):

- the **call graph** from the cached root, transitively and across modules, over the supported subset
  (below), with a visited set so recursion and cycles terminate (cycles are reported, not fatal);
- the **data reads** on every reachable path: ORM model references (``session.query(Model)``,
  ``select(Model)``, ``Model.column``), and table names in constant ``text("...")`` SQL;
- the **writers** of every table those roots read, anywhere in ``app/``, ``scripts/`` and ``bize_mcp/``:
  ``Model(...)`` inserts, ``update()/delete()/insert()``, ``query(...).update()/.delete()``, attribute
  assignment on a value loaded as a model, ``session.delete``, bulk mappings, raw SQL;
- the **invalidation** of each table: covered when a migration installed the generation triggers on it
  (``CACHE_GENERATION_TABLES_ADDED`` in ``app/core/db/migrations/versions/*.py``), which fire for every
  writer, Python or not;
- **uncertainty**: calls it cannot resolve, reflection, dynamic SQL, external I/O, clock and config reads
  and nested caches. Each must be declared and reviewed in ``app/core/cache/graph_lock.json``; nothing
  unresolved is ever silently treated as dependency-free.

It then fails (exit 1) when:

  1. code reads a table the root does not declare in ``depends_on``  -> "Missing declared dependency"
  2. a declared or inferred table has no generation triggers         -> "Uncovered writer" for each writer
  3. an unresolved boundary on a root's paths is not reviewed        -> "Unresolved"
     or its call sites differ from the ones the review lists         -> "Reviewed call sites changed"
     (a review names each call it covers; ``--write`` never edits reviews, so a new site stays red)
  4. a cached root reaches another cached root                       -> "Nested cache"
  5. the root's transitive code changed but graph_lock.json did not  -> "Fingerprint drift"
     (``--write`` refreshes it. The fingerprint is in every cache key, so changed code gets new keys on the
     next deploy; bump ``version`` too when only data meaning changed. A graph shows structural drift; it
     cannot prove semantics unchanged, so review the listed changed functions.)

``--base <git ref>`` also analyses the merge target and reports, per root, new and removed reads, changed
call chains, new writers and new unresolved paths. Those are informational: a covered change needs no
approval.

Supported subset: module functions, methods, ``self.x`` / ``cls.x``, ``self.attr = Class(...)``
attributes, local variables bound to app classes (constructor) or to builtins (literals, annotated
returns), ``from``/plain/relative imports (also inside functions), properties read on ``self``, method
calls on values of unknown type when every app method of that name is itself data-free. Blind spots
(documented in docs/be-cache.md): ORM relationship lazy loads, ``__getattr__``, decorators that change
behaviour, values passed in from callers, SQL built at runtime, and any app method sharing a name with
a library method on an unknown receiver (reported as unresolved). The runtime check
(``app/core/cache/observe.py``) covers the paths tests execute.

    python3 scripts/cache_graph.py                     # check; human report on stdout
    python3 scripts/cache_graph.py --base origin/main --json g.json --report g.md --dot g.dot
    python3 scripts/cache_graph.py --write             # refresh fingerprints in graph_lock.json
"""

from __future__ import annotations

import argparse
import ast
import builtins
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from collections import Counter, deque
from dataclasses import dataclass, field
from pathlib import Path

LOCK_REL = Path("app/core/cache/graph_lock.json")
MIGRATIONS_REL = Path("app/core/db/migrations/versions")
CACHED_DECORATORS = {"app.core.cache.cached", "app.core.cache.readthrough.cached"}
SCAN_DIRS = ("app", "scripts", "bize_mcp")

# SQLAlchemy builder / result methods: calls on query chains, never app code.
QUERY_METHODS = {
    "query",
    "filter",
    "filter_by",
    "where",
    "join",
    "outerjoin",
    "select_from",
    "with_entities",
    "add_columns",
    "order_by",
    "group_by",
    "having",
    "limit",
    "offset",
    "distinct",
    "options",
    "yield_per",
    "execution_options",
    "all",
    "first",
    "one",
    "one_or_none",
    "scalar",
    "scalars",
    "scalar_one",
    "scalar_one_or_none",
    "count",
    "subquery",
    "scalar_subquery",
    "cte",
    "alias",
    "label",
    "desc",
    "asc",
    "nulls_last",
    "nulls_first",
    "in_",
    "notin_",
    "is_",
    "isnot",
    "is_not",
    "like",
    "ilike",
    "contains",
    "startswith",
    "endswith",
    "between",
    "astext",
    "cast",
    "correlate",
    "union",
    "union_all",
    "exists",
    "fetchall",
    "fetchone",
    "fetchmany",
    "mappings",
    "bindparams",
    "columns",
    "returning",
    "values",
    "on_conflict_do_update",
    "on_conflict_do_nothing",
    "params",
    "execute",
    "unique",
    "partitions",
    "tuples",
    "op",
    "any",
    "has",
    "of_type",
    "coalesce",
}
DATA_ACCESS_ATTRS = {"query", "execute", "scalar", "scalars", "get"}
REFLECTION = {"getattr", "setattr", "delattr", "eval", "exec", "__import__", "globals", "locals", "vars"}
EXTERNAL_MODULES = ("requests", "httpx", "urllib", "socket", "redis", "boto3", "smtplib", "xero_python", "subprocess")
CLOCK_CALLS = {("date", "today"), ("datetime", "now"), ("datetime", "utcnow"), ("time", "time"), ("time", "monotonic")}
CLOCK_FUNCS = {"utc_now"}
CONFIG_NAMES = {"config"}
CONFIG_ATTRS = {"get", "getboolean", "getint", "getfloat"}
BUILTIN_TYPES = {
    "dict",
    "list",
    "set",
    "tuple",
    "str",
    "int",
    "float",
    "bool",
    "bytes",
    "Decimal",
    "date",
    "datetime",
    "frozenset",
    "None",
}
SQL_READ = re.compile(r"\b(?:FROM|JOIN)\s+(?:ONLY\s+)?\"?([a-z_][a-z0-9_]*)\"?", re.I)
SQL_WRITE = re.compile(
    r"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM|TRUNCATE(?:\s+TABLE)?)\s+(?:ONLY\s+)?\"?([a-z_][a-z0-9_]*)\"?", re.I
)
SQL_NOT_TABLES = {"select", "lateral", "unnest", "generate_series", "jsonb_array_elements", "jsonb_each", "set", "only"}


# ------------------------------------------------------------------------------------------------
# indexing
# ------------------------------------------------------------------------------------------------
@dataclass
class Func:
    qual: str  # module:Class.method or module:function
    module: str
    cls: str | None
    node: ast.AST
    path: str
    decorators: list = field(default_factory=list)


@dataclass
class Klass:
    qual: str
    module: str
    name: str
    node: ast.ClassDef
    methods: dict
    bases: list
    attrs: dict  # self.attr -> class qual
    table: str | None
    properties: set


@dataclass
class Module:
    name: str
    path: str
    tree: ast.Module
    imports: dict  # local name -> dotted target (module or module.symbol)
    funcs: dict
    classes: dict


class Index:
    def __init__(self, root: Path):
        self.root = root
        self.modules: dict[str, Module] = {}
        self.funcs: dict[str, Func] = {}
        self.classes: dict[str, Klass] = {}
        self.models: dict[str, str] = {}  # class qual -> table
        self.method_names: dict[str, list[str]] = {}  # method name -> [func qual]
        for d in SCAN_DIRS:
            base = root / d
            if base.is_dir():
                for path in sorted(base.rglob("*.py")):
                    if "migrations" in path.parts or "__pycache__" in path.parts:
                        continue
                    self._load(path)
        for k in self.classes.values():
            self._class_attrs(k)

    def _modname(self, path: Path) -> str:
        rel = path.relative_to(self.root).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        return ".".join(parts)

    def _load(self, path: Path) -> None:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError):
            return
        name = self._modname(path)
        rel = str(path.relative_to(self.root))
        mod = Module(name, rel, tree, {}, {}, {})
        is_pkg = path.name == "__init__.py"
        for node in tree.body:
            self._imports(mod, node, is_pkg, into=mod.imports)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                f = Func(f"{name}:{node.name}", name, None, node, rel, node.decorator_list)
                mod.funcs[node.name] = f
                self.funcs[f.qual] = f
            elif isinstance(node, ast.ClassDef):
                self._class(mod, node, rel)
        self.modules[name] = mod

    def _imports(self, mod: Module, node, is_pkg: bool, into: dict) -> None:
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    into[a.asname] = a.name
                else:
                    into[a.name.split(".")[0]] = a.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                pkg = mod.name.split(".") if is_pkg else mod.name.split(".")[:-1]
                pkg = pkg[: len(pkg) - (node.level - 1)] if node.level > 1 else pkg
                base = ".".join(pkg + ([node.module] if node.module else []))
            for a in node.names:
                into[a.asname or a.name] = f"{base}.{a.name}" if base else a.name

    def _class(self, mod: Module, node: ast.ClassDef, rel: str) -> None:
        qual = f"{mod.name}:{node.name}"
        methods, props, table = {}, set(), None
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                f = Func(f"{qual}.{item.name}", mod.name, node.name, item, rel, item.decorator_list)
                methods[item.name] = f
                self.funcs[f.qual] = f
                self.method_names.setdefault(item.name, []).append(f.qual)
                if any(
                    isinstance(d, ast.Name) and d.id in {"property", "cached_property"} for d in item.decorator_list
                ):
                    props.add(item.name)
            elif isinstance(item, ast.Assign):
                for t in item.targets:
                    if isinstance(t, ast.Name) and t.id == "__tablename__" and isinstance(item.value, ast.Constant):
                        table = str(item.value.value)
        k = Klass(qual, mod.name, node.name, node, methods, list(node.bases), {}, table, props)
        mod.classes[node.name] = k
        self.classes[qual] = k
        if table:
            self.models[qual] = table

    def _class_attrs(self, k: Klass) -> None:
        for f in k.methods.values():
            for n in ast.walk(f.node):
                if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call):
                    for t in n.targets:
                        if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                            target = self.resolve_expr(k.module, n.value.func, {})
                            if target in self.classes:
                                k.attrs[t.attr] = target

    # -- symbol resolution ---------------------------------------------------------------------------
    def resolve_dotted(self, dotted: str, depth: int = 0):
        """'a.b.c' -> 'mod:sym' / module name / None."""
        if depth > 8:
            return None
        if dotted in self.modules:
            return dotted
        parts = dotted.split(".")
        for i in range(len(parts) - 1, 0, -1):
            mod_name, rest = ".".join(parts[:i]), parts[i:]
            mod = self.modules.get(mod_name)
            if not mod:
                continue
            head = rest[0]
            if head in mod.funcs and len(rest) == 1:
                return mod.funcs[head].qual
            if head in mod.classes:
                k = mod.classes[head]
                if len(rest) == 1:
                    return k.qual
                if len(rest) == 2:
                    m = self.method(k.qual, rest[1])
                    return m
                return None
            if head in mod.imports:
                return self.resolve_dotted(".".join([mod.imports[head], *rest[1:]]), depth + 1)
            return None
        return None

    def resolve_name(self, module: str, name: str, local_imports: dict):
        if name in local_imports:
            return self.resolve_dotted(local_imports[name]) or ("ext:" + local_imports[name])
        mod = self.modules.get(module)
        if not mod:
            return None
        if name in mod.funcs:
            return mod.funcs[name].qual
        if name in mod.classes:
            return mod.classes[name].qual
        if name in mod.imports:
            return self.resolve_dotted(mod.imports[name]) or ("ext:" + mod.imports[name])
        return None

    def resolve_expr(self, module: str, expr, local_imports: dict):
        if isinstance(expr, ast.Name):
            return self.resolve_name(module, expr.id, local_imports)
        if isinstance(expr, ast.Attribute):
            base = self.resolve_expr(module, expr.value, local_imports)
            if base is None:
                return None
            if base.startswith("ext:"):
                return base + "." + expr.attr
            if base in self.modules:
                return self.resolve_dotted(f"{base}.{expr.attr}")
            if base in self.classes:
                return self.method(base, expr.attr)
        return None

    def method(self, class_qual: str, name: str, seen=None):
        k = self.classes.get(class_qual)
        if not k:
            return None
        if name in k.methods:
            return k.methods[name].qual
        seen = seen or set()
        seen.add(class_qual)
        for b in k.bases:
            bq = self.resolve_expr(k.module, b, {})
            if bq in self.classes and bq not in seen:
                found = self.method(bq, name, seen)
                if found:
                    return found
        return None


# ------------------------------------------------------------------------------------------------
# per-function facts
# ------------------------------------------------------------------------------------------------
@dataclass
class Facts:
    calls: list = field(default_factory=list)  # (callee qual, line)
    reads: list = field(default_factory=list)  # (table, line, how)
    writes: list = field(default_factory=list)  # (table, line, op)
    unresolved: list = field(default_factory=list)  # (kind, detail, line, call source text)
    cached_calls: list = field(default_factory=list)
    dispatch: list = field(default_factory=list)  # (method name, candidate quals, line, call source text)


class FunctionAnalyzer(ast.NodeVisitor):
    def __init__(self, index: Index, func: Func):
        self.ix, self.f, self.facts = index, func, Facts()
        self.local_imports: dict = {}
        self.types: dict[str, str] = {}  # local -> class qual or "builtin:<t>"
        self.model_vars: dict[str, str] = {}  # local -> model qual
        self._call_stack: list = []
        self.nested_defs = {
            n.name
            for n in ast.walk(func.node)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
            and n is not func.node
            and hasattr(n, "name")
        }
        self.params = (
            {a.arg for a in ast.walk(func.node.args) if isinstance(a, ast.arg)} if hasattr(func.node, "args") else set()
        )
        mod = index.modules[func.module]
        for n in ast.walk(func.node):
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                index._imports(mod, n, mod.path.endswith("__init__.py"), into=self.local_imports)
        self._infer_types()

    # -- types -----------------------------------------------------------------------------------
    def _value_type(self, v):
        if isinstance(v, ast.Attribute):
            return self._attribute_type(v)
        if isinstance(v, (ast.Dict, ast.DictComp)):
            return "builtin:dict"
        if isinstance(v, (ast.List, ast.ListComp)):
            return "builtin:list"
        if isinstance(v, (ast.Set, ast.SetComp)):
            return "builtin:set"
        if isinstance(v, (ast.Tuple,)):
            return "builtin:tuple"
        if isinstance(v, ast.Constant):
            return "builtin:" + type(v.value).__name__
        if isinstance(v, (ast.JoinedStr, ast.BinOp)):
            return "builtin:value"
        if isinstance(v, ast.BoolOp):
            for x in v.values:
                t = self._value_type(x)
                if t:
                    return t
        if isinstance(v, ast.Subscript):  # x[...] of a builtin-typed container: treat as a value
            return None
        if isinstance(v, ast.Call):
            target = self._call_target(v.func)
            if target in self.ix.classes:
                return target
            if target and target.startswith("ext:"):
                tail = target.rsplit(".", 1)[-1]
                if tail in BUILTIN_TYPES:
                    return "builtin:" + tail
            if isinstance(v.func, ast.Name) and v.func.id in BUILTIN_TYPES | {
                "sorted",
                "len",
                "sum",
                "min",
                "max",
                "round",
                "abs",
            }:
                return "builtin:" + v.func.id
            if target in self.ix.funcs:
                ann = getattr(self.ix.funcs[target].node, "returns", None)
                name = None
                if isinstance(ann, ast.Name):
                    name = ann.id
                elif isinstance(ann, ast.Subscript) and isinstance(ann.value, ast.Name):
                    name = ann.value.id
                elif isinstance(ann, ast.Constant) and isinstance(ann.value, str):
                    name = ann.value.split("[")[0].split("|")[0].strip()
                if name in BUILTIN_TYPES:
                    return "builtin:" + name
                if name:
                    q = self.ix.resolve_name(self.f.module, name, self.local_imports)
                    if q in self.ix.classes:
                        return q
            # query(Model)...first()/one() -> a model instance
            model = self._query_model(v)
            if (
                model
                and isinstance(v.func, ast.Attribute)
                and v.func.attr in {"first", "one", "one_or_none", "get", "scalar_one", "scalar_one_or_none"}
            ):
                return "model:" + model
            if (
                model
                and isinstance(v.func, ast.Attribute)
                and v.func.attr
                in QUERY_METHODS - {"all", "count", "scalar", "scalars", "fetchall", "fetchone", "mappings"}
            ):
                return "query:" + model
        return None

    def _infer_types(self):
        if self.f.cls:
            self.types["self"] = f"{self.f.module}:{self.f.cls}"
            self.types["cls"] = f"{self.f.module}:{self.f.cls}"
        for n in ast.walk(self.f.node):
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Tuple):
                for name, t in zip(n.targets[0].elts, self._tuple_return_types(n.value)):
                    if isinstance(name, ast.Name) and t:
                        self.types.setdefault(name.id, t)
                continue
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                t = self._value_type(n.value)
                if t:
                    self.types.setdefault(n.targets[0].id, t)
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                if isinstance(n.annotation, (ast.Name, ast.Subscript)):
                    head = (
                        n.annotation.id
                        if isinstance(n.annotation, ast.Name)
                        else getattr(n.annotation.value, "id", None)
                    )
                    if head in BUILTIN_TYPES:
                        self.types.setdefault(n.target.id, "builtin:" + head)
            elif isinstance(n, ast.For) and isinstance(n.target, ast.Name):
                model = self._query_model(n.iter) if isinstance(n.iter, ast.Call) else None
                if model:
                    self.types.setdefault(n.target.id, "model:" + model)

    def _tuple_return_types(self, v) -> list:
        """Element types of ``a, b = f(...)`` when f is annotated ``-> tuple[A, B]`` (builtins only)."""
        if not isinstance(v, ast.Call):
            return []
        target = self._call_target(v.func)
        ann = getattr(self.ix.funcs[target].node, "returns", None) if target in self.ix.funcs else None
        if not (isinstance(ann, ast.Subscript) and getattr(ann.value, "id", None) == "tuple"):
            return []
        elts = ann.slice.elts if isinstance(ann.slice, ast.Tuple) else [ann.slice]
        out = []
        for e in elts:
            head = e.id if isinstance(e, ast.Name) else getattr(getattr(e, "value", None), "id", None)
            out.append("builtin:" + head if head in BUILTIN_TYPES else None)
        return out

    def _call_target(self, func):
        if isinstance(func, ast.Name):
            return self.ix.resolve_name(self.f.module, func.id, self.local_imports)
        if isinstance(func, ast.Attribute):
            recv = func.value
            rt = self._receiver_type(recv)
            if rt and rt in self.ix.classes:
                return self.ix.method(rt, func.attr)
            return self.ix.resolve_expr(self.f.module, func, self.local_imports)
        return None

    def _module_constant_type(self, name: str):
        """A module-level ``NAME = {..}`` / ``[..]`` / ``frozenset(..)`` constant is a builtin container."""
        mod = self.ix.modules.get(self.f.module)
        for node in mod.tree.body if mod else []:
            targets = (
                node.targets
                if isinstance(node, ast.Assign)
                else [node.target]
                if isinstance(node, ast.AnnAssign)
                else []
            )
            if any(isinstance(t, ast.Name) and t.id == name for t in targets) and node.value is not None:
                return self._value_type(node.value)
        return None

    def _attribute_type(self, node: ast.Attribute):
        """``self.repo`` / ``service.repo``: the class an attribute was assigned in its owner's methods."""
        if not isinstance(node.value, ast.Name):
            return None
        owner = self.types.get(node.value.id)
        if node.value.id == "self" and self.f.cls:
            owner = f"{self.f.module}:{self.f.cls}"
        k = self.ix.classes.get(owner) if owner else None
        return k.attrs.get(node.attr) if k else None

    def _receiver_type(self, recv):
        if isinstance(recv, ast.Name):
            if recv.id in self.types:
                return self.types[recv.id]
            constant = self._module_constant_type(recv.id)
            if constant and constant.startswith("builtin:"):
                return constant
            q = self.ix.resolve_name(self.f.module, recv.id, self.local_imports)
            if q in self.ix.classes:
                return q
            return None
        if isinstance(recv, ast.Attribute):
            return self._attribute_type(recv)
        if isinstance(
            recv, (ast.Call, ast.BoolOp, ast.Dict, ast.DictComp, ast.List, ast.ListComp, ast.Constant, ast.JoinedStr)
        ):
            return self._value_type(recv)  # e.g. ``(ev.payload or {}).get(...)``
        return None

    def _model_ref(self, expr):
        """Model class qual if ``expr`` names one (Model or Model.col...)."""
        while isinstance(expr, ast.Attribute):
            expr = expr.value
        if isinstance(expr, ast.Name):
            q = self.ix.resolve_name(self.f.module, expr.id, self.local_imports)
            if q in self.ix.models:
                return q
        return None

    def _query_model(self, call):
        """The first model named in the innermost query(...)/select(...) of a call chain."""
        node = call
        while isinstance(node, ast.Call):
            f = node.func
            if (
                isinstance(f, ast.Attribute)
                and f.attr in {"query", "select"}
                or (isinstance(f, ast.Name) and f.id in {"select", "update", "delete", "insert"})
            ):
                for a in node.args:
                    m = self._model_ref(a)
                    if m:
                        return m
            if isinstance(f, ast.Attribute):
                node = f.value
            else:
                break
        return None

    # -- visiting --------------------------------------------------------------------------------
    def run(self) -> Facts:
        body = self.f.node.body if hasattr(self.f.node, "body") else []
        for stmt in body:
            self.visit(stmt)
        return self.facts

    def visit_FunctionDef(self, node):  # nested defs are part of this function
        for stmt in node.body:
            self.visit(stmt)

    def visit_AsyncFunctionDef(self, node):
        self.visit_FunctionDef(node)

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Load):
            q = self.ix.resolve_name(self.f.module, node.id, self.local_imports)
            if q in self.ix.models:
                self.facts.reads.append((self.ix.models[q], node.lineno, f"ORM {q.split(':')[1]}"))
            if node.id in CONFIG_NAMES and q and str(q).endswith("config_loader.config"):
                pass

    def visit_Attribute(self, node):
        # A property read on self is a call.
        if (
            isinstance(node.value, ast.Name)
            and node.value.id == "self"
            and self.f.cls
            and isinstance(node.ctx, ast.Load)
        ):
            k = self.ix.classes.get(f"{self.f.module}:{self.f.cls}")
            if k and node.attr in k.properties:
                self.facts.calls.append((k.methods[node.attr].qual, node.lineno))
        self.generic_visit(node)

    def visit_Assign(self, node):
        for t in node.targets:
            if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name):
                vt = self.types.get(t.value.id, "")
                if vt.startswith("model:"):
                    self.facts.writes.append((self.ix.models[vt[6:]], node.lineno, "UPDATE (attribute)"))
                elif vt in self.ix.models:
                    pass
        self.generic_visit(node)

    # -- call sites ----------------------------------------------------------------------------------
    # Every unresolved boundary carries the source text of the call it came from, so a review can be
    # pinned to the exact call sites it covers (review M1 of MR !782): a later call of the same kind in
    # the same function is a new site, not one the review already excused.
    def _site(self) -> str:
        node = self._call_stack[-1] if self._call_stack else None
        return " ".join(ast.unparse(node).split()) if node is not None else ""

    def _unresolved(self, item: tuple) -> None:
        self.facts.unresolved.append((*item, self._site()))

    def _dispatch(self, item: tuple) -> None:
        self.facts.dispatch.append((*item, self._site()))

    def visit_Call(self, node):
        self._call_stack.append(node)
        try:
            self._visit_call(node)
        finally:
            self._call_stack.pop()

    def _visit_call(self, node):
        f = node.func
        line = node.lineno
        # --- builtins & reflection
        if isinstance(f, ast.Name) and f.id in REFLECTION and f.id not in self.local_imports:
            if f.id == "setattr" and node.args and isinstance(node.args[0], ast.Name):
                vt = self.types.get(node.args[0].id, "")
                if vt.startswith("model:"):
                    self.facts.writes.append((self.ix.models[vt[6:]], line, "UPDATE (setattr)"))
                    self.generic_visit(node)
                    return
            if f.id in {"getattr"} and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                self.generic_visit(node)  # getattr(x, "const", default): an attribute read
                return
            self._unresolved(("reflection", f"{f.id}(...)", line))
            self.generic_visit(node)
            return
        # --- another cached function's helpers: .uncached() is its plain body (traverse it);
        #     .for_request() reads through its cache (a nested cache, like calling it directly)
        if isinstance(f, ast.Attribute) and f.attr in {"uncached", "for_request"}:
            inner = self.ix.resolve_expr(self.f.module, f.value, self.local_imports)
            if inner in self.ix.funcs and _is_cached(self.ix, self.ix.funcs[inner]):
                self.facts.calls.append((inner, line))
                if f.attr == "for_request":
                    self.facts.cached_calls.append((inner, line))
                self.generic_visit(node)
                return
        target = self._call_target(f)
        # --- SQL text
        if (
            target
            and target.startswith("ext:")
            and target.endswith(".text")
            or (isinstance(f, ast.Name) and f.id == "text" and target and "sqlalchemy" in target)
        ):
            arg = node.args[0] if node.args else None
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                self._sql(arg.value, line)
            elif isinstance(arg, ast.JoinedStr):
                consts = "".join(v.value for v in arg.values if isinstance(v, ast.Constant))
                self._sql(consts, line)
                self._unresolved(("dynamic-sql", 'text(f"...") with interpolated parts', line))
            else:
                self._unresolved(("dynamic-sql", "text(<expression>)", line))
            self.generic_visit(node)
            return
        # --- core update/delete/insert(Model)
        if (
            isinstance(f, ast.Name)
            and f.id in {"update", "delete", "insert"}
            and target
            and target.startswith("ext:sqlalchemy")
        ):
            for a in node.args:
                m = self._model_ref(a)
                if m:
                    self.facts.writes.append((self.ix.models[m], line, f.id.upper()))
        if isinstance(f, ast.Attribute):
            # query(Model)...update()/delete()
            if f.attr in {"update", "delete"} and isinstance(f.value, ast.Call):
                m = self._query_model(f.value)
                if m:
                    self.facts.writes.append((self.ix.models[m], line, f"{f.attr.upper()} (query)"))
            if f.attr in {"update", "delete"} and isinstance(f.value, ast.Name):
                vt = self.types.get(f.value.id, "")
                if vt.startswith("query:"):
                    self.facts.writes.append((self.ix.models[vt[6:]], line, f"{f.attr.upper()} (query)"))
            if f.attr == "delete" and node.args and isinstance(node.args[0], ast.Name):
                vt = self.types.get(node.args[0].id, "")
                if vt.startswith("model:"):
                    self.facts.writes.append((self.ix.models[vt[6:]], line, "DELETE (session)"))
            if f.attr in {"bulk_insert_mappings", "bulk_update_mappings"} and node.args:
                m = self._model_ref(node.args[0])
                if m:
                    self.facts.writes.append((self.ix.models[m], line, f.attr))
        # --- constructor of a model = INSERT
        if target in self.ix.models:
            self.facts.writes.append((self.ix.models[target], line, "INSERT (constructor)"))
            for a in node.args:
                self.visit(a)
            for kw in node.keywords:
                self.visit(kw.value)
            return
        # --- clock / config / external
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and (f.value.id, f.attr) in CLOCK_CALLS:
            self._unresolved(("clock", f"{f.value.id}.{f.attr}()", line))
        elif isinstance(f, ast.Name) and f.id in CLOCK_FUNCS:
            self._unresolved(("clock", f"{f.id}()", line))
        if (
            isinstance(f, ast.Attribute)
            and isinstance(f.value, ast.Name)
            and f.value.id in CONFIG_NAMES
            and f.attr in CONFIG_ATTRS
        ):
            self._unresolved(("config", f"config.{f.attr}(...)", line))
        if target and target.startswith("ext:") and target[4:].split(".")[0] in EXTERNAL_MODULES:
            self._unresolved(("external", target[4:], line))
        # --- app calls
        if target in self.ix.funcs:
            self.facts.calls.append((target, line))
            fn = self.ix.funcs[target]
            if _is_cached(self.ix, fn):
                self.facts.cached_calls.append((target, line))
        elif target in self.ix.classes:
            init = self.ix.method(target, "__init__")
            if init:
                self.facts.calls.append((init, line))
        elif target is None or not target.startswith("ext:"):
            self._unknown_call(node, f, line)
        self.generic_visit(node)

    def _unknown_call(self, node, f, line):
        if isinstance(f, ast.Name):
            if f.id in self.nested_defs or hasattr(builtins, f.id):
                return
            if f.id in self.params or f.id in self.types or True:
                self._unresolved(("dynamic-call", f"{f.id}(...) (a value, not a known function)", line))
            return
        if isinstance(f, ast.Attribute):
            name = f.attr
            rt = self._receiver_type(f.value)
            if rt and (rt.startswith("builtin:") or rt.startswith("model:") or rt.startswith("query:")):
                return  # a method on a dict/list/str/model instance or a query
            if name in QUERY_METHODS:
                return  # SQLAlchemy chain; its models are already counted as reads
            candidates = self.ix.method_names.get(name, [])
            if not candidates:
                return  # a library method (no app class defines it)
            self._dispatch((name, tuple(sorted(candidates)), line))
            return
        if isinstance(f, (ast.Call, ast.Subscript, ast.Lambda)):
            self._unresolved(("dynamic-call", "a call on a computed value", line))

    def _sql(self, sql: str, line: int):
        for m in SQL_WRITE.finditer(sql):
            op = m.group(1).split()[0].upper()
            table = m.group(2).lower()
            if table not in SQL_NOT_TABLES:
                self.facts.writes.append((table, line, f"{op} (raw SQL)"))
        for m in SQL_READ.finditer(sql):
            table = m.group(1).lower()
            if table not in SQL_NOT_TABLES:
                self.facts.reads.append((table, line, "raw SQL"))


def _decorator_target(ix: Index, fn: Func, dec):
    expr = dec.func if isinstance(dec, ast.Call) else dec
    q = ix.resolve_expr(fn.module, expr, {})
    if q and q.startswith("ext:"):
        return q[4:]
    if q and ":" in q:
        mod, sym = q.split(":", 1)
        return f"{mod}.{sym}"
    return q


def _is_cached(ix: Index, fn: Func) -> bool:
    return any(_decorator_target(ix, fn, d) in CACHED_DECORATORS for d in fn.decorators)


def _cached_args(fn: Func):
    for dec in fn.decorators:
        if isinstance(dec, ast.Call):
            name = dec.args[0].value if dec.args and isinstance(dec.args[0], ast.Constant) else None
            deps, version = [], 1
            for kw in dec.keywords:
                if kw.arg == "depends_on" and isinstance(kw.value, (ast.Tuple, ast.List)):
                    deps = [e.value for e in kw.value.elts if isinstance(e, ast.Constant)]
                if kw.arg == "version" and isinstance(kw.value, ast.Constant):
                    version = kw.value.value
            if name:
                return name, sorted(deps), version
    return None, [], 1


# ------------------------------------------------------------------------------------------------
# graph
# ------------------------------------------------------------------------------------------------
def _short(qual: str) -> str:
    return qual.split(":", 1)[1] if ":" in qual else qual


def _func_hash(fn: Func) -> str:
    node = fn.node
    body = node.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(getattr(body[0], "value", None), ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    dumped = ast.dump(ast.Module(body=body, type_ignores=[]), annotate_fields=False, include_attributes=False)
    head = ast.dump(node.args, annotate_fields=False, include_attributes=False) if hasattr(node, "args") else ""
    return hashlib.sha256((fn.qual + head + dumped).encode()).hexdigest()


GENERATIONS_REL = Path("app/core/cache/generations.py")


def sequence_tables(root: Path) -> set[str]:
    """``SEQUENCE_TOKEN_TABLES`` in app/core/cache/generations.py: covered by their own sequence (inserts only)."""
    path = root / GENERATIONS_REL
    if not path.exists():
        return set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "SEQUENCE_TOKEN_TABLES" for t in node.targets
        ):
            if isinstance(node.value, (ast.Tuple, ast.List)):
                return {e.value for e in node.value.elts if isinstance(e, ast.Constant)}
    return set()


def sequence_inserters(root: Path) -> dict[str, set[str]]:
    """``SEQUENCE_TOKEN_INSERTERS`` in app/core/cache/generations.py: table -> {"path:function", ...}."""
    path = root / GENERATIONS_REL
    if not path.exists():
        return {}
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "SEQUENCE_TOKEN_INSERTERS" for t in node.targets)
            and isinstance(node.value, ast.Dict)
        ):
            out = {}
            for k, v in zip(node.value.keys, node.value.values):
                if isinstance(k, ast.Constant) and isinstance(v, (ast.Tuple, ast.List)):
                    out[k.value] = {e.value for e in v.elts if isinstance(e, ast.Constant)}
            return out
    return {}


def migration_tables(
    root: Path, names=("CACHE_GENERATION_TABLES_ADDED", "CACHE_GENERATION_TABLES_REMOVED")
) -> set[str]:
    added, removed = set(), set()
    d = root / MIGRATIONS_REL
    for path in sorted(d.glob("*.py")) if d.is_dir() else []:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                name = node.targets[0].id
                if name in names and isinstance(node.value, (ast.Tuple, ast.List)):
                    vals = {e.value for e in node.value.elts if isinstance(e, ast.Constant)}
                    (added if name.endswith("ADDED") else removed).update(vals)
    return added - removed


def analyse(root: Path, probes: tuple[str, ...] = ()) -> dict:
    ix = Index(root)
    facts: dict[str, Facts] = {}

    def get_facts(q):
        if q not in facts:
            facts[q] = FunctionAnalyzer(ix, ix.funcs[q]).run()
        return facts[q]

    pure_memo: dict[str, bool] = {}

    def pure(q, stack=()):
        """True when q and everything it reaches touches no data and has nothing unresolved."""
        if q in pure_memo:
            return pure_memo[q]
        if q in stack:
            return True  # a cycle adds nothing new; the rest of the cycle decides
        fx = get_facts(q)
        ok = not fx.reads and not fx.writes and not fx.unresolved and not fx.cached_calls
        if ok:
            for callee, _ in fx.calls:
                if callee in ix.funcs and not pure(callee, stack + (q,)):
                    ok = False
                    break
        if ok:
            for _name, cands, _line, _call in fx.dispatch:
                if not all(pure(c, stack + (q,)) for c in cands if c in ix.funcs):
                    ok = False
                    break
        pure_memo[q] = ok
        return ok

    def resolved_facts(q):
        fx = get_facts(q)
        if not getattr(fx, "_dispatch_done", False):
            for name, cands, line, call in fx.dispatch:
                if all(pure(c) for c in cands if c in ix.funcs):
                    fx.calls.extend((c, line) for c in cands if c in ix.funcs)  # every candidate is data-free
                else:
                    fx.unresolved.append(
                        (
                            "dispatch",
                            f".{name}(...) on an unknown receiver; app candidates that touch data: "
                            + ", ".join(_short(c) for c in cands if c in ix.funcs and not pure(c)),
                            line,
                            call,
                        )
                    )
            fx._dispatch_done = True
        return fx

    triggered = migration_tables(root)
    sequenced = sequence_tables(root)
    inserters = sequence_inserters(root)
    update_triggered = migration_tables(
        root, ("CACHE_GENERATION_UPDATE_DELETE_TABLES_ADDED", "CACHE_GENERATION_UPDATE_DELETE_TABLES_REMOVED")
    )
    covered = triggered | sequenced
    lock = {}
    lock_path = root / LOCK_REL
    if lock_path.exists():
        lock = json.loads(lock_path.read_text(encoding="utf-8")).get("caches", {})

    # Writers anywhere (direct writes only).
    writers: dict[str, list] = {}
    callers: dict[str, set] = {}
    for q in sorted(ix.funcs):
        fx = get_facts(q)
        for table, line, op in fx.writes:
            writers.setdefault(table, []).append(
                {"function": _short(q), "path": ix.funcs[q].path, "line": line, "op": op}
            )
        for callee, _ in fx.calls:
            callers.setdefault(callee, set()).add(q)
    for t in writers:
        writers[t] = sorted({json.dumps(w, sort_keys=True) for w in writers[t]})
        writers[t] = [json.loads(w) for w in writers[t]]

    roots = sorted(q for q, fn in ix.funcs.items() if _is_cached(ix, fn) and fn.path.startswith("app/"))
    # --probe: analyse a function that is not (yet) cached, as if it were: "what would caching it depend on?"
    unknown = [p for p in probes if p not in ix.funcs]
    if unknown:
        raise SystemExit(f"--probe: no such function: {', '.join(unknown)} (use module.path:Class.method)")
    roots = sorted(set(roots) | set(probes))
    out_roots = {}
    for rq in roots:
        fn = ix.funcs[rq]
        name, declared, version = _cached_args(fn)
        if rq in probes and not name:
            name = "probe:" + _short(rq)
        reviewed = (lock.get(name) or {}).get("reviewed", {})
        review_problems = []

        def review_targets(q):
            """Functions a reviewed boundary in ``q`` reaches: traversed like calls, so their reads count and
            their code is in the fingerprint (review M4 of MR !779: a reviewed call must not hide code)."""
            out = []
            for kind, detail, _line, _call in resolved_facts(q).unresolved:
                entry = reviewed.get(f"{kind}: {detail} @ {_short(q)}")
                if not isinstance(entry, dict):
                    continue
                for target in entry.get("targets", []):
                    if target in ix.funcs:
                        out.append(target)
                    else:
                        review_problems.append(target)
            return out

        # BFS: shortest chain to every reachable function.
        parent = {rq: None}
        order = []
        queue = deque([rq])
        cycles = set()
        while queue:
            q = queue.popleft()
            order.append(q)
            edges = {callee for callee, _line in resolved_facts(q).calls} | set(review_targets(q))
            for callee in sorted(edges):
                if callee not in ix.funcs:
                    continue
                if callee in parent:
                    # a back edge to an ancestor is a cycle
                    a = q
                    while a is not None:
                        if a == callee:
                            cycles.add(f"{_short(callee)} -> ... -> {_short(q)} -> {_short(callee)}")
                            break
                        a = parent[a]
                    continue
                parent[callee] = q
                queue.append(callee)

        def chain(q):
            out = []
            while q is not None:
                out.append(_short(q))
                q = parent[q]
            return list(reversed(out))

        reads: dict[str, dict] = {}
        unresolved = []
        site_calls: dict[str, list] = {}  # boundary id -> the source text of every call site behind it
        nested = []
        for q in order:
            fx = resolved_facts(q)
            path = ix.funcs[q].path
            for table, line, how in fx.reads:
                reads.setdefault(table, {"chains": set(), "sites": set()})
                reads[table]["chains"].add(" -> ".join([*chain(q), table]))
                reads[table]["sites"].add(f"{path}:{line} ({how})")
            for kind, detail, line, call in fx.unresolved:
                bid = f"{kind}: {detail} @ {_short(q)}"
                site_calls.setdefault(bid, []).append(call)
                unresolved.append({"id": bid, "kind": kind, "site": f"{path}:{line}", "chain": " -> ".join(chain(q))})
            # A call that reads through another cache (``inner(...)`` or ``inner.for_request(...)``); reaching
            # its body through ``inner.uncached(...)`` is ordinary traversal, not nesting.
            for cq, line in fx.cached_calls:
                nested.append({"cache": _short(cq), "site": f"{path}:{line}", "chain": " -> ".join(chain(q))})
        unresolved = sorted({json.dumps(u, sort_keys=True) for u in unresolved})
        unresolved = [json.loads(u) for u in unresolved]
        fingerprint = hashlib.sha256(
            json.dumps(
                {"funcs": sorted(_func_hash(ix.funcs[q]) for q in order), "deps": declared, "version": version},
                sort_keys=True,
            ).encode()
        ).hexdigest()
        problems = []
        for bid, entry in sorted(reviewed.items()):
            if not (
                isinstance(entry, dict)
                and isinstance(entry.get("reason"), str)
                and isinstance(entry.get("targets"), list)
            ):
                problems.append(
                    {
                        "kind": "review-format",
                        "message": f"Reviewed entry needs a reason and its targets: {bid}",
                        "action": 'write {"reason": "...", "targets": ["module:Class.method", ...]} ([] only when '
                        "every receiver is a library object); the targets are traversed and fingerprinted",
                    }
                )
        for bid, entry in sorted(reviewed.items()):
            # A review covers the call sites it names, not the boundary id: the id has no receiver or line,
            # so without this a new ``.get(...)`` on a data-reading receiver in the same function would be
            # excused by an old review, and ``--write`` (which never edits reviews) would turn it green.
            if not isinstance(entry, dict) or bid not in site_calls:
                continue
            current = sorted(site_calls[bid])
            if not isinstance(entry.get("calls"), list):
                problems.append(
                    {
                        "kind": "review-format",
                        "message": f"Reviewed entry does not name its call sites: {bid}",
                        "calls": current,
                        "action": 'review each call and add "calls": ' + json.dumps(current),
                    }
                )
            elif sorted(entry["calls"]) != current:
                added = list((Counter(current) - Counter(entry["calls"])).elements())
                gone = list((Counter(entry["calls"]) - Counter(current)).elements())
                problems.append(
                    {
                        "kind": "review-sites-changed",
                        "message": f"Reviewed call sites changed: {bid}"
                        + (f"; new: {', '.join(added)}" if added else "")
                        + (f"; gone: {', '.join(gone)}" if gone else ""),
                        "calls": current,
                        "action": 'review the new call(s), then set its "calls" to '
                        + json.dumps(current)
                        + " (--write never edits a review)",
                    }
                )
        for target in sorted(set(review_problems)):
            problems.append(
                {
                    "kind": "review-format",
                    "message": f"Reviewed target does not exist: {target}",
                    "action": "name it as module.path:Class.method",
                }
            )
        inferred = sorted(reads)
        for table in inferred:
            if table not in declared:
                problems.append(
                    {
                        "kind": "missing-dependency",
                        "message": f"Missing declared dependency: {table}",
                        "chains": sorted(reads[table]["chains"]),
                        "sites": sorted(reads[table]["sites"]),
                        "action": f"add {table!r} to depends_on and install generation triggers on it in a migration",
                    }
                )
        for table in sorted(set(inferred) | set(declared)):
            if table in sequenced and table not in triggered:
                # The token is the newest row's seq: an UPDATE or DELETE moves nothing.
                for w in writers.get(table, []):
                    if w["op"].startswith("INSERT"):
                        # The token is the newest (seq, id): only an insert that takes seq from the per-org
                        # allocator moves it. Any other inserter must be listed (review L4 of MR !782).
                        if f"{w['path']}:{w['function']}" not in inserters.get(table, set()):
                            problems.append(
                                {
                                    "kind": "uncovered-writer",
                                    "message": f"Unlisted inserter: {w['function']} -> {w['op']} {table} (its sequence token is right only if seq comes from the per-org allocator)",
                                    "sites": [f"{w['path']}:{w['line']}"],
                                    "action": f"insert through the allocator, or (after checking it can't leave the token stale) add "
                                    f'"{w["path"]}:{w["function"]}" to SEQUENCE_TOKEN_INSERTERS[{table!r}] in {GENERATIONS_REL}',
                                }
                            )
                        continue
                    if table not in update_triggered:
                        problems.append(
                            {
                                "kind": "uncovered-writer",
                                "message": f"Uncovered writer: {w['function']} -> {w['op']} {table} (its sequence token covers inserts only)",
                                "sites": [f"{w['path']}:{w['line']}"],
                                "action": f"make {table} append-only here, or install generation triggers on it",
                            }
                        )
                continue
            if table not in covered:
                for w in writers.get(table, []) or [
                    {"function": "(no writer found statically)", "path": "", "line": 0, "op": "?"}
                ]:
                    problems.append(
                        {
                            "kind": "uncovered-writer",
                            "message": f"Uncovered writer: {w['function']} -> {w['op']} {table}",
                            "sites": [f"{w['path']}:{w['line']}"] if w["path"] else [],
                            "action": f"install the generation triggers on {table} (CACHE_GENERATION_TABLES_ADDED in a migration)",
                        }
                    )
        for u in unresolved:
            if u["id"] not in reviewed:
                problems.append(
                    {
                        "kind": "unresolved",
                        "message": f"Unresolved: {u['id']}",
                        "chains": [u["chain"]],
                        "sites": [u["site"]],
                        "action": "make it resolvable, or review it and record why it reads no undeclared data in "
                        f"{LOCK_REL} under caches.{name}.reviewed",
                    }
                )
        stale_reviews = sorted(set(reviewed) - {u["id"] for u in unresolved})
        for n in nested:
            problems.append(
                {
                    "kind": "nested-cache",
                    "message": f"Nested cache: {name} reaches {n['cache']}",
                    "chains": [n["chain"]],
                    "sites": [n["site"]],
                    "action": "call the inner function's .uncached() or merge the two caches",
                }
            )
        locked_fp = (lock.get(name) or {}).get("fingerprint")
        if locked_fp != fingerprint:
            problems.append(
                {
                    "kind": "fingerprint-drift",
                    "message": f"Fingerprint drift: {name}'s transitive code changed ({(locked_fp or 'none')[:12]} -> {fingerprint[:12]})",
                    "action": "review the changed functions, then python3 scripts/cache_graph.py --write (bump version= too if only data meaning changed)",
                }
            )
        out_roots[name or _short(rq)] = {
            "root": _short(rq),
            "path": fn.path,
            "version": version,
            "declared": declared,
            "inferred_reads": {
                t: {"chains": sorted(v["chains"]), "sites": sorted(v["sites"])} for t, v in sorted(reads.items())
            },
            "functions": [_short(q) for q in sorted(order)],
            "function_hashes": {_short(q): _func_hash(ix.funcs[q])[:16] for q in sorted(order)},
            "cycles": sorted(cycles),
            "unresolved": unresolved,
            "reviewed_unused": stale_reviews,
            "writers": {t: writers.get(t, []) for t in sorted(set(inferred) | set(declared))},
            "invalidation": {
                t: (
                    "generation triggers"
                    if t in triggered
                    else "sequence token + update/delete triggers"
                    if t in sequenced and t in update_triggered
                    else "sequence token (inserts only)"
                    if t in sequenced
                    else "NONE"
                )
                for t in sorted(set(inferred) | set(declared))
            },
            "fingerprint": fingerprint,
            "problems": problems,
        }
    return {"format": 1, "covered_tables": sorted(covered), "caches": out_roots}


# ------------------------------------------------------------------------------------------------
# comparison, output
# ------------------------------------------------------------------------------------------------
def compare(head: dict, base: dict) -> dict:
    changes = {}
    for name, h in head["caches"].items():
        b = base.get("caches", {}).get(name)
        if not b:
            changes[name] = {"new_cache": True}
            continue
        hc = {c for v in h["inferred_reads"].values() for c in v["chains"]}
        bc = {c for v in b["inferred_reads"].values() for c in v["chains"]}
        hw = {f"{t}: {w['function']} {w['op']}" for t, ws in h["writers"].items() for w in ws}
        bw = {f"{t}: {w['function']} {w['op']}" for t, ws in b["writers"].items() for w in ws}
        changed_funcs = sorted(
            f for f, hh in h["function_hashes"].items() if b.get("function_hashes", {}).get(f) not in (None, hh)
        )
        changes[name] = {
            "new_reads": sorted(set(h["inferred_reads"]) - set(b["inferred_reads"])),
            "removed_reads": sorted(set(b["inferred_reads"]) - set(h["inferred_reads"])),
            "new_chains": sorted(hc - bc),
            "removed_chains": sorted(bc - hc),
            "new_writers": sorted(hw - bw),
            "new_unresolved": sorted({u["id"] for u in h["unresolved"]} - {u["id"] for u in b["unresolved"]}),
            "changed_functions": changed_funcs,
            "new_functions": sorted(set(h["functions"]) - set(b["functions"])),
        }
    for name in base.get("caches", {}):
        if name not in head["caches"]:
            changes[name] = {"removed_cache": True}
    return changes


def report(result: dict) -> str:
    lines = ["# Cache dependency graph", ""]
    lines.append(f"Tables with generation triggers: {', '.join(result['covered_tables']) or '(none)'}")
    lines.append("")
    for name, c in result["caches"].items():
        status = "FAIL" if c["problems"] else "ok"
        lines += [
            f"## {name} ({status})",
            "",
            f"Root `{c['root']}` ({c['path']}), version {c['version']}, fingerprint {c['fingerprint'][:12]}",
            "",
        ]
        lines.append(f"Declared: {', '.join(c['declared'])}")
        lines.append(
            f"Inferred: {', '.join(c['inferred_reads']) or '(none)'}  ({len(c['functions'])} functions reached)"
        )
        lines.append("")
        for t, v in c["inferred_reads"].items():
            lines.append(
                f"- read `{t}`: {v['chains'][0]}"
                + (f" (+{len(v['chains']) - 1} more chains)" if len(v["chains"]) > 1 else "")
            )
            for s in v["sites"][:3]:
                lines.append(f"  - {s}")
        lines.append("")
        lines.append("Writers and invalidation:")
        for t, ws in c["writers"].items():
            lines.append(f"- `{t}` ({c['invalidation'][t]}): {len(ws)} writer(s)")
            for w in ws:
                lines.append(f"  - {w['function']} -> {w['op']} ({w['path']}:{w['line']})")
        if c["cycles"]:
            lines += ["", "Cycles (handled):"] + [f"- {x}" for x in c["cycles"]]
        if c["unresolved"]:
            lines += ["", "Unresolved boundaries:"]
            for u in c["unresolved"]:
                lines.append(f"- {u['id']} ({u['site']})")
        if c["reviewed_unused"]:
            lines += ["", "Reviewed entries no longer reached (remove them):"] + [
                f"- {x}" for x in c["reviewed_unused"]
            ]
        if c["problems"]:
            lines += ["", "Problems:"]
            for p in c["problems"]:
                lines.append(f"- {p['message']}")
                for ch in p.get("chains", [])[:3]:
                    lines.append(f"  - chain: {ch}")
                for s in p.get("sites", [])[:3]:
                    lines.append(f"  - at: {s}")
                lines.append(f"  - action: {p['action']}")
        lines.append("")
    if "changes" in result:
        lines += [f"## Changes vs {result.get('base_ref')}", ""]
        for name, ch in result["changes"].items():
            lines.append(f"### {name}")
            for k, v in ch.items():
                if v:
                    lines.append(f"- {k}: " + (", ".join(v) if isinstance(v, list) else str(v)))
            lines.append("")
    return "\n".join(lines) + "\n"


def dot(result: dict) -> str:
    out = ["digraph cache_graph {", "  rankdir=LR; node [shape=box, fontsize=10];"]
    for name, c in result["caches"].items():
        out.append(f'  "{name}" [shape=doubleoctagon];')
        edges = set()
        for t, v in c["inferred_reads"].items():
            for ch in v["chains"]:
                parts = ch.split(" -> ")
                parts[0] = name if parts[0] == c["root"] else parts[0]
                for a, b in zip(parts, parts[1:]):
                    edges.add((a, b))
            out.append(f'  "{t}" [shape=cylinder, color={"black" if t in c["declared"] else "red"}];')
        for a, b in sorted(edges):
            out.append(f'  "{a}" -> "{b}";')
    out.append("}")
    return "\n".join(out) + "\n"


def _base_tree(ref: str, repo: Path) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="cache-graph-base-"))
    paths = [
        d
        for d in SCAN_DIRS
        if subprocess.run(["git", "-C", str(repo), "cat-file", "-e", f"{ref}:{d}"], capture_output=True).returncode == 0
    ]
    archive = subprocess.run(["git", "-C", str(repo), "archive", ref, *paths], capture_output=True, check=True)
    subprocess.run(["tar", "-x", "-C", str(tmp)], input=archive.stdout, check=True)
    return tmp


def write_lock(root: Path, result: dict) -> None:
    path = root / LOCK_REL
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    caches = data.setdefault("caches", {})
    for name, c in result["caches"].items():
        if name.startswith("probe:"):
            continue
        entry = caches.setdefault(name, {})
        entry["fingerprint"] = c["fingerprint"]
        entry.setdefault("reviewed", {})
    for name in list(caches):
        if name not in result["caches"]:
            del caches[name]
    data["_doc"] = (
        "Written by scripts/cache_graph.py --write (fingerprints) and by reviewers (reviewed: why each unresolved "
        "boundary reads no undeclared data). The fingerprint is part of every cache key. docs/be-cache.md."
    )
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Cache dependency graph and invalidation audit.")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    ap.add_argument("--base", help="git ref of the merge target to compare against")
    ap.add_argument("--json", help="write the deterministic JSON here")
    ap.add_argument("--report", help="write the Markdown report here")
    ap.add_argument("--dot", help="write a Graphviz graph here")
    ap.add_argument("--write", action="store_true", help="refresh fingerprints in graph_lock.json")
    ap.add_argument(
        "--probe",
        action="append",
        default=[],
        help="also analyse module:func as if it were cached (audit only; never fails the run)",
    )
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    result = analyse(root, tuple(args.probe))
    if args.write:
        write_lock(root, result)
        result = analyse(root)
    if args.base:
        try:
            base_root = _base_tree(args.base, root)
            result["base_ref"] = args.base
            result["changes"] = compare(result, analyse(base_root))
        except subprocess.CalledProcessError as exc:
            print(f"warning: could not read {args.base}: {exc}", file=sys.stderr)
    text_report = report(result)
    if args.json:
        Path(args.json).write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.report:
        Path(args.report).write_text(text_report, encoding="utf-8")
    if args.dot:
        Path(args.dot).write_text(dot(result), encoding="utf-8")
    print(text_report)
    failed = [n for n, c in result["caches"].items() if c["problems"] and not n.startswith("probe:")]
    if failed:
        print(f"cache_graph: FAIL ({', '.join(failed)})", file=sys.stderr)
        return 1
    print(f"cache_graph: ok ({len(result['caches'])} cached root(s))", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
