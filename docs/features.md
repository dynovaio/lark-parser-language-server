# LSP Features

`lark-parser-language-server` implements Language Server Protocol (LSP)
features for Lark grammar (`.lark`) files, including multi-file workspace
navigation backed by open in-memory buffers.

## Diagnostics, Two-Phase Analysis & LALR(1)

* Parses documents with the dedicated `lark4ls.lark` grammar and reports syntax
  errors with 0-based LSP coordinates.
* Uses `TwoPhaseAnalysisScheduler` (default `100 ms` fast AST phase + `300 ms`
  deferred model phase) preserving the last valid AST/symbol snapshot during
  transient typing errors.
* Runs dual **Earley / LALR(1)** validation (`lark.analysis.parser`:
  `"earley"`, `"lalr"`, or `"both"`) with exhaustive `LALR_Analyzer` conflict
  reporting (`lalr-shift-reduce`, `lalr-reduce-reduce`) and
  `DiagnosticRelatedInformation`.
* Supports per-file `// lark-lint:` headers (`parser=`, `start=`, `lexer=`,
  `ignore=`) and line suppressions (`disable-next-line`, `disable-line`).
* Runs Lark runtime validation with a custom in-memory import loader connected
  to `WorkspaceIndex`, so unsaved edits in open tabs are validated immediately.
* Supports modular sub-grammars without `start` and abstract `%declare` rules.

## Static Linter & Improvements

* `unused-import`, `unused-template-param`, `unreachable-symbol` (tagged with
  `DiagnosticTag.Unnecessary`; sub-grammars without `start` are protected).
* `unproductive-recursion` (direct and mutual CFG productivity fixpoint).
* `redundant-inline-modifier` (`?rule` where every alternative is aliased or
  keeps 2+ children).
* `regex-shadowing` and `regex-collision` powered by `interegular` (without
  false positives for idiomatic `str` vs `re` at equal priority).
* Non-intrusive structural suggestions via `lark/documentImprovements` and
  optional `CodeLens` (`left-factor`, `extract-literal`, `inline-bridge`,
  `collapse-imports`, `template-candidate`).

## Quick Fixes & AST Refactorings

* **Quick Fixes** (`textDocument/codeAction`): auto-import from `common` or
  workspace modules, create rule/terminal stubs, remove unused imports,
  parameters, unreachable symbols, or redundant `?`, collapse `%import`, and
  insert `// lark-lint: disable-next-line` suppressions.
* **AST Refactorings** (`textDocument/codeAction` and `lark/refactoringEdits`):
  `extract_rule`, `extract_terminal`, `inline_symbol`, `left_factor`,
  `inline_import`, `extract_to_file`, `convert_to_template`, and
  `collapse_imports`.

## Import Resolution

`ImportResolver` resolves `%import` statements across:

* Lark standard library grammars (`common`, `unicode`, `python`, `lark`).
* Relative imports (`.sibling`, `.sub.module`, and tolerant static navigation
  for multi-dot paths such as `..shared`).
* Configured workspace directories (`lark.grammar.importPaths`), `<root>/grammars`,
  and workspace root directories.

## Navigation, Hover & Completion

* **Go to Definition**: jumps to local rules/terminals, template parameters
  `{x}`, `%import` module paths, and canonical definitions across transitive
  `%import` chains (including `-> alias` and `%override`/`%extend`).
* **Find References**: searches the workspace import graph, tracking local
  aliases and `%import`/`%override`/`%extend` sites.
* **Hover**: renders formatted CST snippets using `lark-parser-formatter`
  (`format_fragment`), including module export summaries and origin metadata
  for imported and stdlib symbols.
* **Completion**: context-aware suggestions triggered by `.`, `%`, and `(`:
  * Module names and symbols inside `%import <mod>.` and `%import <mod> (...)`.
  * Local template parameters sorted first inside rule/terminal bodies.
  * Document symbols and Lark directives (`%import`, `%ignore`, `%override`,
    `%extend`, `%declare`).

## Folding & Semantic Tokens

* **Folding Ranges** (`textDocument/foldingRange`): folds multiline rules,
  terminals, `%override`/`%extend`, grouped and multiline `%import` blocks,
  comment blocks (`//`, `#`), `#region`/`#endregion`, and
  `lark-fmt` / `lark-formatter` `off`/`on` suppression blocks.
* **Semantic Tokens** (`textDocument/semanticTokens/full` and `range`): hybrid
  lexical + AST classification with types:
  * `function`, `class`, `parameter`, `namespace`, `property`, `keyword`,
    `operator`, `number`.
* Modifiers:
  * `declaration`, `definition`, `readonly` (`_`-prefixed), `abstract`
    (`%declare`), `modification` (`?inlined`, `%override`, `%extend`), and
    `defaultLibrary` (Lark stdlib).

## Rename, CodeLens & Formatting

* **Rename** (`prepareRename` + `rename`): single- and multi-file rename
  enforcing Lark `rule` (lowercase) vs `TERMINAL` (uppercase) rules, local
  scoping for template parameters and `->` tree aliases, collision checks, and
  stdlib protection (unaliased stdlib symbols are blocked; local aliases are
  editable).
* **CodeLens**: displays workspace reference counts on primary definitions and
  `overrides`/`extends` navigation lenses pointing to imported base symbols.
* **Formatting**: full-document and range formatting powered by
  `lark-parser-formatter` (`0.4.0+`, honoring `.lark-formatter.toml`,
  `[tool.lark.format]` in `pyproject.toml`, and `lark.format.*` fallback).
