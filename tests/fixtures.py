"""Test fixtures and sample data for lark-parser-language-server tests."""

from pathlib import Path

from pygls.uris import from_fs_path

from lark_parser_language_server.workspace import WorkspaceIndex


def open_workspace_docs(
    tmp_path: Path,
    files: dict[str, str],
) -> tuple[WorkspaceIndex, dict[str, str]]:
    """Write and open multiple grammar files in a single WorkspaceIndex."""
    ws = WorkspaceIndex(workspace_roots=[tmp_path])
    uris: dict[str, str] = {}
    for name, source in files.items():
        path = tmp_path / name
        path.write_text(source, encoding="utf-8")
        uri = from_fs_path(str(path))
        ws.open_document(uri, source)
        uris[name] = uri
    return ws, uris


def open_workspace_doc(
    tmp_path: Path,
    name: str,
    source: str,
) -> tuple[WorkspaceIndex, str]:
    """Write and open a single grammar file in a fresh WorkspaceIndex."""
    ws, uris = open_workspace_docs(tmp_path, {name: source})
    return ws, uris[name]


# Sample valid Lark grammar
VALID_GRAMMAR = """
start: expression

expression: term
         | expression "+" term
         | expression "-" term

term: factor
    | term "*" factor
    | term "/" factor

factor: NUMBER
      | "(" expression ")"

NUMBER: /[0-9]+/
"""

# Sample grammar with parse error
INVALID_GRAMMAR = """
start: expression

expression: term
         | expression "+" term   -> add
         | expression "-" term   -> sub

term: factor
    | term "*" factor  -> mul
    | term "/" factor  -> div

factor: NUMBER
      | "(" expression ")"  # Missing closing quote

NUMBER: /[0-9]+/

%import common.WS
%ignore WS
"""

# Sample grammar with undefined references
UNDEFINED_REFERENCES_GRAMMAR = """
start: expr

expr: NUMBER
    | undefined_rule
    | UNDEFINED_TERMINAL

NUMBER: /[0-9]+/
"""

# Simple grammar for basic testing
SIMPLE_GRAMMAR = """
start: greeting

greeting: "hello" NAME

NAME: /[a-zA-Z]+/
"""

# Empty grammar
EMPTY_GRAMMAR = ""

# Grammar with comments
COMMENTED_GRAMMAR = """
// This is a comment
start: expression  // Another comment

// Rule definition
expression: NUMBER

NUMBER: /[0-9]+/
"""

# Grammar with imports
IMPORT_GRAMMAR = """
%import common.WORD
%import common.WS
%ignore WS

start: WORD+
"""

# Grammar with terminals and rules
MIXED_GRAMMAR = """
start: rule_name TERMINAL_NAME

rule_name: "test"

TERMINAL_NAME: /[A-Z]+/

%import common.WS
%ignore WS
"""
