# Usage & Integrations

## CLI Invocation

Run the server as a Python module or via its console script:

```bash
# Default stdio transport (used by most editors)
lark-parser-language-server

# Module execution
python -m lark_parser_language_server

# TCP transport for debugging
lark-parser-language-server --tcp --host 127.0.0.1 --port 2087

# WebSocket transport with verbose logging
lark-parser-language-server --ws --host 127.0.0.1 --port 2087 --log-level DEBUG
```

## Workspace Settings

The server accepts settings via `initialize` (`initializationOptions`) and
`workspace/didChangeConfiguration` in either nested JSON objects or flat
dotted keys:

* `lark.grammar.importPaths` (`string[]`, default `[]`): extra directories
  searched for non-relative `%import` statements (relative entries are resolved
  against workspace roots).
* `lark.codeLens.references.enabled` (`boolean`, default `true`): toggles
  `textDocument/codeLens` reference counts and override/extend lenses.

## CodeLens Bridge Commands

When `textDocument/codeLens` is enabled, returned lenses invoke the following
client-side commands:

* `lark-parser.showReferences`: `[uri, position, locations]` to open a peek
  references view.
* `lark-parser.openImportedGrammar`: `[targetUri, targetRange]` to open the
  base definition referenced by an `%override` or `%extend` lens.

## Custom Request: `lark/documentImports`

Clients can request structured import metadata for an open document to drive
sidebars or import explorers:

```json
{
  "textDocument": {
    "uri": "file:///path/to/main.lark"
  }
}
```

Response payload:

```json
[
  {
    "path": ".base",
    "resolvedUri": "file:///path/to/base.lark",
    "isStdlib": false,
    "isRelative": true,
    "range": {
      "start": { "line": 0, "character": 0 },
      "end": { "line": 0, "character": 31 }
    },
    "symbols": [
      {
        "name": "expr",
        "alias": "base_expr",
        "kind": "rule",
        "selectionRange": {
          "start": { "line": 0, "character": 22 },
          "end": { "line": 0, "character": 31 }
        },
        "targetUri": "file:///path/to/base.lark",
        "targetRange": {
          "start": { "line": 0, "character": 0 },
          "end": { "line": 0, "character": 4 }
        }
      }
    ]
  }
]
```

For re-exported symbols, `targetUri` and `targetRange` always point to the
canonical origin definition.
