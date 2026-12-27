"""Generate typed Python stubs from a grammar's emitted tree-node API."""

from __future__ import annotations

import ast
import keyword
import re
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from lark_parser_language_server.analysis.aliases import compute_document_aliases

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument
    from lark_parser_language_server.workspace import WorkspaceIndex

_VALID_STYLES = {"transformer", "v_args_inline", "ast_utils"}
_NON_IDENT_RE = re.compile(r"[^0-9A-Za-z_]+")


def _safe_identifier(name: str, fallback: str = "node") -> tuple[str, bool]:
    """Return a valid non-keyword Python identifier and whether it was sanitized."""
    cleaned = _NON_IDENT_RE.sub("_", name).strip("_")
    if not cleaned:
        cleaned = fallback
    if cleaned[0].isdigit():
        cleaned = f"_{cleaned}"
    sanitized = cleaned != name
    if keyword.iskeyword(cleaned):
        cleaned = f"{cleaned}_"
        sanitized = True
    return cleaned, sanitized


def _pascal_case(stem: str) -> str:
    parts = [p for p in _NON_IDENT_RE.split(stem) if p]
    if not parts:
        return "Grammar"
    joined = "".join(part[:1].upper() + part[1:] for part in parts)
    ident, _ = _safe_identifier(joined, fallback="Grammar")
    return ident


def _default_class_name(uri: str, style: str) -> str:
    parsed = urlparse(uri)
    stem = PurePosixPath(parsed.path).stem or "grammar"
    base = _pascal_case(stem)
    if style == "ast_utils":
        return f"{base}Visitor"
    return f"{base}Transformer"


def _resolve_class_name(uri: str, style: str, class_name: str | None) -> str:
    if class_name and class_name.strip():
        ident, _ = _safe_identifier(class_name.strip(), fallback="GrammarTransformer")
        return ident
    return _default_class_name(uri, style)


def _escape_docstring(text: str) -> str:
    safe = text.replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
    if safe.endswith('"'):
        safe = safe[:-1] + '\\"'
    return f'"""{safe}"""'


def _producer_docstring(node: dict[str, Any]) -> str:
    lines = [
        f"{p['ruleName']}: {p['expansionText']}" for p in node.get("producers", [])[:3]
    ]
    return "; ".join(lines) if lines else str(node["name"])


def _child_type_hint(ch: dict[str, Any]) -> str:
    kind = ch.get("symbolKind")
    base = "Token" if kind == "terminal" else "Any"
    if ch.get("optional") and not ch.get("repeated"):
        return f"{base} | None"
    return base


def _has_non_trailing_optional(children: list[dict[str, Any]]) -> bool:
    """Return True if an optional non-repeated child precedes a required child."""
    seen_optional = False
    for ch in children:
        is_opt = bool(ch.get("optional") and not ch.get("repeated"))
        if is_opt:
            seen_optional = True
        elif seen_optional:
            return True
    return False


def _consistent_children(node: dict[str, Any]) -> list[dict[str, Any]] | None:
    arity = node["arity"]
    if arity["isVariadic"]:
        return None
    producers = [p for p in node["producers"] if p.get("inlining") != "always"]
    if not producers:
        return None
    first = producers[0]["children"]
    if any(len(p["children"]) != len(first) for p in producers[1:]):
        return None
    if _has_non_trailing_optional(first):
        return None
    return first


def _build_inline_params(node: dict[str, Any]) -> tuple[str, bool]:
    """Return parameter list string (excluding ``self``) and whether variadic."""
    children = _consistent_children(node)
    if children is None:
        return "*items: Any", True
    if not children:
        return "", False

    counts: dict[str, int] = {}
    params: list[str] = []
    for idx, ch in enumerate(children, start=1):
        raw_name = (
            str(ch["name"]) if ch["symbolKind"] in {"rule", "terminal"} else "tok"
        )
        base, _ = _safe_identifier(raw_name.lower(), fallback=f"arg{idx}")
        seen = counts.get(base, 0) + 1
        counts[base] = seen
        param_name = f"{base}_{seen}" if seen > 1 else base
        hint = _child_type_hint(ch)
        if ch.get("optional") and not ch.get("repeated"):
            params.append(f"{param_name}: {hint} = None")
        else:
            params.append(f"{param_name}: {hint}")
    return ", ".join(params), False


def _render_method_block(
    node: dict[str, Any],
    *,
    style: str,
    include_docstrings: bool,
) -> list[str]:
    raw_name = str(node["name"])
    method_name, was_sanitized = _safe_identifier(raw_name)
    lines: list[str] = []
    if was_sanitized:
        lines.append(
            f"    # Grammar node {raw_name!r} conflicts with Python syntax; map via alias or dispatch."
        )
    if style == "v_args_inline":
        param_sig, is_var = _build_inline_params(node)
        sig = f"self, {param_sig}" if param_sig else "self"
        lines.append(
            f"    def {method_name}(self, {param_sig}) -> Any:"
            if param_sig
            else f"    def {method_name}({sig}) -> Any:"
        )
        if include_docstrings:
            lines.append(f"        {_escape_docstring(_producer_docstring(node))}")
        lines.append("        return items" if is_var else "        return None")
    else:
        lines.append(f"    def {method_name}(self, items: list[Any]) -> Any:")
        if include_docstrings:
            lines.append(f"        {_escape_docstring(_producer_docstring(node))}")
        lines.append("        return items")
    lines.append("")
    return lines


def _render_inlined_comment(
    inlined_names: list[str], include_docstrings: bool
) -> list[str]:
    if not include_docstrings or not inlined_names:
        return []
    return [f"# Always-inlined rules (omitted): {', '.join(inlined_names)}", ""]


def _render_transformer_code(
    emitted: list[dict[str, Any]],
    inlined_names: list[str],
    class_name: str,
    *,
    inline_args: bool,
    include_docstrings: bool,
) -> str:
    imports = (
        "from lark import Token, Transformer, v_args"
        if inline_args
        else "from lark import Token, Transformer"
    )
    lines = [
        "from __future__ import annotations",
        "",
        "from typing import Any",
        "",
        imports,
        "",
    ]
    lines.extend(_render_inlined_comment(inlined_names, include_docstrings))
    if inline_args:
        lines.append("@v_args(inline=True)")
    lines.append(f"class {class_name}(Transformer[Token, Any]):")
    if not emitted:
        lines.append("    pass")
    else:
        style = "v_args_inline" if inline_args else "transformer"
        for node in emitted:
            lines.extend(
                _render_method_block(
                    node, style=style, include_docstrings=include_docstrings
                )
            )
    return "\n".join(lines).rstrip() + "\n"


def _render_ast_dataclass(
    node: dict[str, Any], include_docstrings: bool
) -> tuple[str, list[str]]:
    raw_name = str(node["name"])
    cls_name = _pascal_case(raw_name)
    arity = node["arity"]
    children = _consistent_children(node)
    lines = ["@dataclass"]
    if arity["isVariadic"] or children is None:
        lines.append(f"class {cls_name}(ast_utils.Ast, ast_utils.AsList):")
        if include_docstrings:
            lines.append(f"    {_escape_docstring(_producer_docstring(node))}")
        lines.append("    items: list[Any]")
    elif not children:
        lines.append(f"class {cls_name}(ast_utils.Ast):")
        if include_docstrings:
            lines.append(f"    {_escape_docstring(_producer_docstring(node))}")
        lines.append("    pass")
    else:
        lines.append(f"class {cls_name}(ast_utils.Ast):")
        if include_docstrings:
            lines.append(f"    {_escape_docstring(_producer_docstring(node))}")
        counts: dict[str, int] = {}
        for idx, ch in enumerate(children, start=1):
            raw_field = (
                str(ch["name"]) if ch["symbolKind"] in {"rule", "terminal"} else "tok"
            )
            base, _ = _safe_identifier(raw_field.lower(), fallback=f"arg{idx}")
            seen = counts.get(base, 0) + 1
            counts[base] = seen
            fname = f"{base}_{seen}" if seen > 1 else base
            hint = _child_type_hint(ch)
            if ch.get("optional") and not ch.get("repeated"):
                lines.append(f"    {fname}: {hint} = None")
            else:
                lines.append(f"    {fname}: {hint}")
    lines.append("")
    return cls_name, lines


def _render_ast_visitor(
    emitted: list[dict[str, Any]],
    class_name: str,
    *,
    include_docstrings: bool,
) -> list[str]:
    lines = ["", f"class {class_name}(Visitor[Tree[Token]]):"]
    if not emitted:
        lines.append("    pass")
        return lines
    for node in emitted:
        method_name, was_sanitized = _safe_identifier(str(node["name"]))
        if was_sanitized:
            lines.append(
                f"    # Grammar node {node['name']!r} sanitized to {method_name!r}."
            )
        lines.append(f"    def {method_name}(self, tree: Tree[Token]) -> None:")
        if include_docstrings:
            lines.append(f"        {_escape_docstring(_producer_docstring(node))}")
        lines.append("        return None")
        lines.append("")
    return lines


def _render_ast_utils_code(
    emitted: list[dict[str, Any]],
    inlined_names: list[str],
    class_name: str,
    *,
    include_docstrings: bool,
) -> str:
    lines = [
        "from __future__ import annotations",
        "",
        "import sys",
        "from dataclasses import dataclass",
        "from typing import Any",
        "",
        "from lark import Token, Transformer, Tree, Visitor, ast_utils",
        "",
    ]
    lines.extend(_render_inlined_comment(inlined_names, include_docstrings))

    used_cls_names: set[str] = set()
    for node in emitted:
        cls_name, block = _render_ast_dataclass(node, include_docstrings)
        if cls_name in used_cls_names:
            suffix = 2
            while f"{cls_name}{suffix}" in used_cls_names:
                suffix += 1
            block[1] = block[1].replace(
                f"class {cls_name}(", f"class {cls_name}{suffix}(", 1
            )
            cls_name = f"{cls_name}{suffix}"
        used_cls_names.add(cls_name)
        lines.extend(block)

    lines.extend(
        _render_ast_visitor(emitted, class_name, include_docstrings=include_docstrings)
    )
    lines.extend(
        [
            "",
            "def build_transformer() -> Transformer[Token, Any]:",
            "    return ast_utils.create_transformer(sys.modules[__name__])",
        ]
    )
    return "\n".join(lines).rstrip() + "\n"


def _render_stub_source(
    style: str,
    emitted: list[dict[str, Any]],
    inlined_names: list[str],
    resolved_class: str,
    *,
    include_docstrings: bool,
) -> str:
    if style == "ast_utils":
        return _render_ast_utils_code(
            emitted,
            inlined_names,
            resolved_class,
            include_docstrings=include_docstrings,
        )
    return _render_transformer_code(
        emitted,
        inlined_names,
        resolved_class,
        inline_args=(style == "v_args_inline"),
        include_docstrings=include_docstrings,
    )


def generate_python_stubs(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    *,
    style: str = "transformer",
    class_name: str | None = None,
    include_imported: bool = True,
    keep_all_tokens: bool = False,
    include_docstrings: bool = True,
) -> dict[str, Any]:
    """Generate syntactically validated Python stubs for a grammar's emitted nodes."""
    effective_style = style if style in _VALID_STYLES else "transformer"
    resolved_class = _resolve_class_name(doc.uri, effective_style, class_name)
    nodes = compute_document_aliases(
        workspace_index,
        doc,
        include_imported=include_imported,
        keep_all_tokens=keep_all_tokens,
    )["nodes"]
    emitted = [n for n in nodes if n["isEmitted"]]
    inlined_names = [n["name"] for n in nodes if not n["isEmitted"]]
    code = _render_stub_source(
        effective_style,
        emitted,
        inlined_names,
        resolved_class,
        include_docstrings=include_docstrings,
    )
    try:
        ast.parse(code)
    except SyntaxError as exc:
        return {
            "uri": doc.uri,
            "ok": False,
            "error": str(exc),
            "style": effective_style,
            "className": resolved_class,
            "nodeCount": len(emitted),
            "code": None,
        }
    return {
        "uri": doc.uri,
        "ok": True,
        "error": None,
        "style": effective_style,
        "className": resolved_class,
        "nodeCount": len(emitted),
        "code": code,
    }
