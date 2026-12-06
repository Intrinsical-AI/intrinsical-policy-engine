# SPDX-License-Identifier: MPL-2.0
# Copyright 2024-2026 Pablo P.C.
"""Compile template syntax and static references from captured pack bytes."""

from collections.abc import Iterable, Iterator
from pathlib import PurePosixPath
from typing import Any

from jinja2 import Environment, TemplateError, meta, nodes
from jinja2.compiler import Frame
from jinja2.idtracking import VAR_LOAD_UNDEFINED

from intrinsical_policy_engine.app.config.template_context import KNOWN_CONTEXT_KEYS
from intrinsical_policy_engine.app.rendering.templating import SnapshotTemplateLoader
from intrinsical_policy_engine.common.jinja_env import create_jinja_env
from intrinsical_policy_engine.domain.services.contract_validation import Problem


def _static_names(expression: nodes.Expr) -> list[str] | None:
    if isinstance(expression, nodes.Const) and isinstance(expression.value, str):
        return [expression.value]
    if isinstance(expression, (nodes.List, nodes.Tuple)):
        names = [_static_names(item) for item in expression.items]
        if all(name is not None for name in names):
            return [item for name in names if name is not None for item in name]
    return None


def _assigned_names(statement: nodes.Node) -> Iterable[str]:
    if isinstance(statement, (nodes.Assign, nodes.AssignBlock)):
        target = statement.target
        if isinstance(target, nodes.Name):
            yield target.name
        else:
            yield from (name.name for name in target.find_all(nodes.Name))
    elif isinstance(statement, nodes.Macro):
        yield statement.name
    elif isinstance(statement, nodes.Import):
        yield statement.target
    elif isinstance(statement, nodes.FromImport):
        yield from (name if isinstance(name, str) else name[1] for name in statement.names)


class _ContextAnalysis(meta.TrackingCodeGenerator):
    """Use Jinja's own lexical frames for includes, imports, and inheritance."""

    def __init__(self, environment: Environment):
        super().__init__(environment)
        self.references: list[tuple[list[str], bool, set[str] | None]] = []
        self.bound: set[str] = set()

    def blockvisit(self, body: Iterable[nodes.Node], frame: Frame) -> None:
        outer = self.bound
        bound = outer.copy()

        def in_order() -> Iterator[nodes.Node]:
            for statement in body:
                # A macro's closure can use outer assignments made before it is called.
                self.bound = (
                    bound.union(frame.symbols.dump_stores().values())
                    if isinstance(statement, nodes.Macro)
                    else bound
                )
                yield statement
                bound.update(frame.symbols.ref(name) for name in _assigned_names(statement))

        try:
            super().blockvisit(in_order(), frame)
        finally:
            self.bound = outer

    def _passed_locals(
        self, node: nodes.Include | nodes.Extends | nodes.Import | nodes.FromImport, frame: Frame
    ) -> set[str] | None:
        stores = frame.symbols.dump_stores()
        if isinstance(node, nodes.Extends):
            return set(stores)  # Jinja renders the parent after the child's top-level assignments.
        if not node.with_context:
            return None
        return {
            name
            for name, ref in stores.items()
            if ref in self.bound or frame.symbols.find_load(ref) != (VAR_LOAD_UNDEFINED, None)
        }

    def visit(self, node: nodes.Node, *args: Any, **kwargs: Any) -> Any:
        if isinstance(node, (nodes.Include, nodes.Extends, nodes.Import, nodes.FromImport)):
            names = _static_names(node.template)
            if names is not None:
                local = self._passed_locals(node, args[0])
                optional = isinstance(node, nodes.Include) and node.ignore_missing
                self.references.append((names, optional, local))
        return super().visit(node, *args, **kwargs)


def _available_contexts(
    calls: dict[str, list[tuple[str, set[str] | None]]], entries: set[str], known: set[str]
) -> dict[str, set[str]]:
    called = {child for edges in calls.values() for child, _ in edges}
    pending = (entries & calls.keys()) | (calls.keys() - called)
    available = {name: known for name in pending}
    while pending or len(available) < len(calls):
        if not pending:
            # A disconnected cycle has no render entry. Still lint its templates.
            entry = min(calls.keys() - available.keys())
            available[entry] = known
            pending.add(entry)
        name = pending.pop()
        for child, local in calls[name]:
            if child not in calls:
                continue  # The referenced source already has a syntax diagnostic.
            passed = set() if local is None else available[name] | local
            previous = available.get(child)
            shared = passed if previous is None else previous & passed
            if shared != previous:
                available[child] = shared
                pending.add(child)
    return available


def validate_pack_templates(
    source_bytes: dict[str, bytes],
    prefix: str,
    context_keys: set[str],
    template_names: set[str],
) -> list[Problem]:
    problems: list[Problem] = []
    marker = prefix + "/"
    sources = {
        name.removeprefix(marker): data
        for name, data in source_bytes.items()
        if name.startswith(marker)
    }
    pending = set(template_names) | {
        name for name in sources if PurePosixPath(name).suffix == ".j2"
    }
    seen: set[str] = set()
    loader = SnapshotTemplateLoader(sources)
    env = create_jinja_env(loader)
    env.globals["fill"] = lambda *_args: ""
    roots: dict[str, set[str]] = {}
    calls: dict[str, list[tuple[str, set[str] | None]]] = {}
    while pending:
        name = min(pending)
        pending.remove(name)
        if name in seen:
            continue
        seen.add(name)
        source = marker + name
        try:
            content, _, _ = loader.get_source(env, name)
            ast = env.parse(content, name=name)
            analysis = _ContextAnalysis(env)
            analysis.visit(ast)
        except (UnicodeDecodeError, TemplateError) as exc:
            problems.append(Problem("TPL_SYNTAX", "error", source, str(exc)))
            continue
        roots[name] = analysis.undeclared_identifiers
        calls[name] = []
        for names, optional, local in analysis.references:
            existing = [candidate for candidate in names if candidate in sources]
            if existing:
                # Jinja selects the first available alternative in a fallback list.
                calls[name].append((existing[0], local))
                pending.update(existing)
            elif not optional:
                problems.append(
                    Problem(
                        "TPL_REFERENCE",
                        "error",
                        source,
                        f"Referenced template does not exist in the pack: {', '.join(names)}",
                        field_path="template_reference",
                    )
                )
    entries = template_names | {"artifacts/core/README.md.j2", "artifacts/core/LEGAL_NOTICE.md.j2"}
    available = _available_contexts(calls, entries, KNOWN_CONTEXT_KEYS | context_keys)
    for name in sorted(roots):
        for root in sorted(roots[name] - available[name]):
            problems.append(
                Problem(
                    "TPL_UNDEFINED_ROOT",
                    "warning",
                    marker + name,
                    f"Template root is not supplied by the pack: {root}",
                )
            )
    return problems
