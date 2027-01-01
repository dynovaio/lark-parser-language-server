"""Generate typed Python stubs from a grammar's emitted tree-node API."""

from __future__ import annotations

import ast
import keyword
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from lark import ast_utils

from lark_parser_language_server.analysis.aliases import compute_document_aliases

if TYPE_CHECKING:
    from lark_parser_language_server.document import LarkDocument
    from lark_parser_language_server.workspace import WorkspaceIndex

_CANONICAL_STYLES = (
    "transformer",
    "v_args_inline",
    "visitor",
    "interpreter",
    "ast",
)
_VALID_STYLES = frozenset((*_CANONICAL_STYLES, "ast_utils"))
_AST_STYLES = frozenset(("ast", "ast_utils"))
_SUPPORTED_STYLES_LABEL = ", ".join((*_CANONICAL_STYLES, "ast_utils"))
_DEFAULT_SUFFIX_BY_STYLE: dict[str, str] = {
    "transformer": "Transformer",
    "v_args_inline": "Transformer",
    "visitor": "Visitor",
    "interpreter": "Interpreter",
    "ast": "AstTransformer",
    "ast_utils": "AstTransformer",
}
_NON_IDENT_RE = re.compile(r"[^0-9A-Za-z_]+")
_PASCAL_SPLIT_RE = re.compile(r"[^0-9A-Za-z]+")


@dataclass(frozen=True)
class _StubRenderOptions:
    style: str
    class_name: str
    include_docstrings: bool = True
    with_meta: bool = False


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
    parts = [p for p in _PASCAL_SPLIT_RE.split(stem) if p]
    if not parts:
        return "Grammar"
    joined = "".join(part[:1].upper() + part[1:] for part in parts)
    ident, _ = _safe_identifier(joined, fallback="Grammar")
    return ident


def _default_class_name(uri: str, style: str) -> str:
    parsed = urlparse(uri)
    stem = PurePosixPath(parsed.path).stem or "grammar"
    base = _pascal_case(stem)
    suffix = _DEFAULT_SUFFIX_BY_STYLE.get(style, "Transformer")
    return f"{base}{suffix}"


def _resolve_class_name(uri: str, style: str, class_name: str | None) -> str:
    fallback = _default_class_name(uri, style)
    if class_name and class_name.strip():
        ident, _ = _safe_identifier(class_name.strip(), fallback=fallback)
        return ident
    return fallback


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


def _render_method_block(node: dict[str, Any], opts: _StubRenderOptions) -> list[str]:
    raw_name = str(node["name"])
    method_name, was_sanitized = _safe_identifier(raw_name)
    lines: list[str] = []
    if was_sanitized:
        lines.append(f"    # Grammar node {raw_name!r} sanitized to {method_name!r}.")
    if opts.style == "v_args_inline":
        param_sig, is_var = _build_inline_params(node)
        params = ["self"]
        if opts.with_meta:
            params.append("meta: Meta")
        if param_sig:
            params.append(param_sig)
        lines.append(f"    def {method_name}({', '.join(params)}) -> Any:")
        if opts.include_docstrings:
            lines.append(f"        {_escape_docstring(_producer_docstring(node))}")
        lines.append("        return items" if is_var else "        return None")
    else:
        meta_part = "meta: Meta, " if opts.with_meta else ""
        lines.append(
            f"    def {method_name}(self, {meta_part}items: list[Any]) -> Any:"
        )
        if opts.include_docstrings:
            lines.append(f"        {_escape_docstring(_producer_docstring(node))}")
        lines.append("        return items")
    lines.append("")
    return lines


def _render_inlined_comment(
    inlined_names: list[str], include_docstrings: bool
) -> list[str]:
    if not include_docstrings or not inlined_names:
        return [""]
    return [f"# Always-inlined rules (omitted): {', '.join(inlined_names)}", ""]


def _render_transformer_code(
    emitted: list[dict[str, Any]],
    inlined_names: list[str],
    opts: _StubRenderOptions,
) -> str:
    inline_args = opts.style == "v_args_inline"
    needs_v_args = inline_args or opts.with_meta
    imports = (
        "from lark import Token, Transformer, v_args"
        if needs_v_args
        else "from lark import Token, Transformer"
    )
    lines = [
        "from __future__ import annotations",
        "",
        "from typing import Any",
        "",
        imports,
    ]
    if opts.with_meta and emitted:
        lines.append("from lark.tree import Meta")
    lines.append("")
    lines.extend(_render_inlined_comment(inlined_names, opts.include_docstrings))
    if inline_args and opts.with_meta:
        lines.append("@v_args(inline=True, meta=True)")
    elif inline_args:
        lines.append("@v_args(inline=True)")
    elif opts.with_meta:
        lines.append("@v_args(meta=True)")
    lines.append(f"class {opts.class_name}(Transformer[Token, Any]):")
    if not emitted:
        lines.append("    pass")
    else:
        for node in emitted:
            lines.extend(_render_method_block(node, opts))
    return "\n".join(lines).rstrip() + "\n"


def _render_tree_walk_methods(
    emitted: list[dict[str, Any]],
    opts: _StubRenderOptions,
    *,
    return_type: str,
    body: str,
) -> list[str]:
    if not emitted:
        return ["    pass"]
    lines: list[str] = []
    for node in emitted:
        raw_name = str(node["name"])
        method_name, was_sanitized = _safe_identifier(raw_name)
        if was_sanitized:
            lines.append(
                f"    # Grammar node {raw_name!r} sanitized to {method_name!r}."
            )
        lines.append(
            f"    def {method_name}(self, tree: Tree[Token]) -> {return_type}:"
        )
        if opts.include_docstrings:
            lines.append(f"        {_escape_docstring(_producer_docstring(node))}")
        lines.append(f"        {body}")
        lines.append("")
    return lines


def _render_visitor_code(
    emitted: list[dict[str, Any]],
    inlined_names: list[str],
    opts: _StubRenderOptions,
) -> str:
    lark_import = (
        "from lark import Token, Tree, Visitor"
        if emitted
        else "from lark import Token, Visitor"
    )
    lines = ["from __future__ import annotations", "", lark_import, ""]
    lines.extend(_render_inlined_comment(inlined_names, opts.include_docstrings))
    lines.append(f"class {opts.class_name}(Visitor[Token]):")
    lines.extend(
        _render_tree_walk_methods(emitted, opts, return_type="None", body="return None")
    )
    return "\n".join(lines).rstrip() + "\n"


def _render_interpreter_code(
    emitted: list[dict[str, Any]],
    inlined_names: list[str],
    opts: _StubRenderOptions,
) -> str:
    lark_import = (
        "from lark import Token, Tree" if emitted else "from lark import Token"
    )
    lines = [
        "from __future__ import annotations",
        "",
        "from typing import Any",
        "",
        lark_import,
        "from lark.visitors import Interpreter",
        "",
    ]
    lines.extend(_render_inlined_comment(inlined_names, opts.include_docstrings))
    lines.append(f"class {opts.class_name}(Interpreter[Token, Any]):")
    lines.extend(
        _render_tree_walk_methods(
            emitted,
            opts,
            return_type="Any",
            body="return self.visit_children(tree)",
        )
    )
    return "\n".join(lines).rstrip() + "\n"


def _render_ast_fields(children: list[dict[str, Any]]) -> list[str]:
    counts: dict[str, int] = {}
    lines: list[str] = []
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
    return lines


def _render_ast_dataclass(
    node: dict[str, Any], opts: _StubRenderOptions
) -> tuple[str, bool, list[str]]:
    raw_name = str(node["name"])
    cls_name = _pascal_case(raw_name)
    arity = node["arity"]
    children = _consistent_children(node)
    is_as_list = bool(arity["isVariadic"] or children is None)
    bases = ["ast_utils.Ast"]
    if is_as_list:
        bases.append("ast_utils.AsList")
    if opts.with_meta:
        bases.append("ast_utils.WithMeta")

    lines = ["@dataclass", f"class {cls_name}({', '.join(bases)}):"]
    if opts.include_docstrings:
        lines.append(f"    {_escape_docstring(_producer_docstring(node))}")
    if opts.with_meta:
        lines.append("    meta: Meta")

    if is_as_list:
        lines.append("    items: list[Any]")
    elif children:
        lines.extend(_render_ast_fields(children))
    elif not opts.with_meta and not opts.include_docstrings:
        lines.append("    pass")

    lines.append("")
    return cls_name, is_as_list, lines


def _unique_class_name(cls_name: str, used_cls_names: set[str]) -> str:
    if cls_name not in used_cls_names:
        return cls_name
    suffix = 2
    while f"{cls_name}{suffix}" in used_cls_names:
        suffix += 1
    return f"{cls_name}{suffix}"


def _render_ast_companion(
    opts: _StubRenderOptions,
    explicit_bindings: list[tuple[str, str, bool]],
) -> list[str]:
    lines = ["", f"class {opts.class_name}(Transformer[Token, Any]):"]
    if opts.include_docstrings:
        lines.append(
            '    """Custom terminal conversions and rule overrides for AST construction."""'
        )
    else:
        lines.append("    pass")
    lines.extend(["", "", "def build_transformer() -> Transformer[Token, Any]:"])
    if not explicit_bindings:
        lines.extend(
            [
                "    return ast_utils.create_transformer(",
                "        sys.modules[__name__],",
                f"        {opts.class_name}(),",
                "    )",
            ]
        )
        return lines

    meta_flag = "True" if opts.with_meta else "False"
    lines.extend(
        [
            "    transformer = ast_utils.create_transformer(",
            "        sys.modules[__name__],",
            f"        {opts.class_name}(),",
            "    )",
            "    for node_name, node_cls, inline in (",
        ]
    )
    for raw_name, cls_name, is_inline in explicit_bindings:
        lines.append(f"        ({raw_name!r}, {cls_name}, {is_inline}),")
    lines.extend(
        [
            "    ):",
            f"        wrapper: Any = v_args(inline=inline, meta={meta_flag})(node_cls)",
            "        setattr(transformer, node_name, wrapper.__get__(transformer))",
            "    return transformer",
        ]
    )
    return lines


def _render_ast_code(
    emitted: list[dict[str, Any]],
    inlined_names: list[str],
    opts: _StubRenderOptions,
) -> str:
    used_cls_names: set[str] = {opts.class_name}
    explicit_bindings: list[tuple[str, str, bool]] = []
    body_lines: list[str] = []

    for node in emitted:
        raw_name = str(node["name"])
        cls_name, is_as_list, block = _render_ast_dataclass(node, opts)
        final_name = _unique_class_name(cls_name, used_cls_names)
        if final_name != cls_name:
            block[1] = block[1].replace(f"class {cls_name}(", f"class {final_name}(", 1)
        used_cls_names.add(final_name)
        if ast_utils.camel_to_snake(final_name) != raw_name:
            explicit_bindings.append((raw_name, final_name, not is_as_list))
        body_lines.extend(block)

    lark_import = (
        "from lark import Token, Transformer, ast_utils, v_args"
        if explicit_bindings
        else "from lark import Token, Transformer, ast_utils"
    )
    lines = ["from __future__ import annotations", "", "import sys"]
    if emitted:
        lines.append("from dataclasses import dataclass")
    lines.extend(["from typing import Any", "", lark_import])
    if opts.with_meta and emitted:
        lines.append("from lark.tree import Meta")
    lines.append("")
    lines.extend(_render_inlined_comment(inlined_names, opts.include_docstrings))
    if body_lines:
        lines.extend(body_lines)
        lines.append("")
    companion = _render_ast_companion(opts, explicit_bindings)
    lines.extend(companion[1:])
    return "\n".join(lines).rstrip() + "\n"


def _render_stub_source(
    emitted: list[dict[str, Any]],
    inlined_names: list[str],
    opts: _StubRenderOptions,
) -> str:
    if opts.style in _AST_STYLES:
        return _render_ast_code(emitted, inlined_names, opts)
    if opts.style == "visitor":
        return _render_visitor_code(emitted, inlined_names, opts)
    if opts.style == "interpreter":
        return _render_interpreter_code(emitted, inlined_names, opts)
    return _render_transformer_code(emitted, inlined_names, opts)


def _ok_stub_response(
    uri: str, opts: _StubRenderOptions, node_count: int, code: str
) -> dict[str, Any]:
    return {
        "uri": uri,
        "ok": True,
        "error": None,
        "style": opts.style,
        "className": opts.class_name,
        "nodeCount": node_count,
        "code": code,
    }


def _error_stub_response(
    uri: str,
    style: str,
    class_name: str,
    error: str,
    node_count: int = 0,
) -> dict[str, Any]:
    return {
        "uri": uri,
        "ok": False,
        "error": error,
        "style": style,
        "className": class_name,
        "nodeCount": node_count,
        "code": None,
    }


def generate_python_stubs(
    workspace_index: WorkspaceIndex,
    doc: LarkDocument,
    *,
    style: str = "transformer",
    class_name: str | None = None,
    include_imported: bool = True,
    keep_all_tokens: bool = False,
    include_docstrings: bool = True,
    with_meta: bool = False,
) -> dict[str, Any]:
    """Generate syntactically validated Python stubs for a grammar's emitted nodes."""
    if not isinstance(style, str) or style not in _VALID_STYLES:
        fallback_class = _resolve_class_name(doc.uri, "transformer", class_name)
        msg = f"Unsupported stub style {style!r}. Expected one of: {_SUPPORTED_STYLES_LABEL}."
        return _error_stub_response(doc.uri, str(style), fallback_class, msg)

    opts = _StubRenderOptions(
        style=style,
        class_name=_resolve_class_name(doc.uri, style, class_name),
        include_docstrings=include_docstrings,
        with_meta=with_meta,
    )
    nodes = compute_document_aliases(
        workspace_index,
        doc,
        include_imported=include_imported,
        keep_all_tokens=keep_all_tokens,
    )["nodes"]
    emitted = [n for n in nodes if n["isEmitted"]]
    inlined_names = [n["name"] for n in nodes if not n["isEmitted"]]
    code = _render_stub_source(emitted, inlined_names, opts)
    try:
        ast.parse(code)
    except SyntaxError as exc:
        return _error_stub_response(
            doc.uri, opts.style, opts.class_name, str(exc), node_count=len(emitted)
        )
    return _ok_stub_response(doc.uri, opts, len(emitted), code)
