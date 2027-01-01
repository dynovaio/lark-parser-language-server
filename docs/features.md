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
* **CodeLens**: displays workspace reference counts on primary definitions,
  `overrides`/`extends` navigation lenses pointing to imported base symbols,
  and optional `▶ Test Rule` lenses (`lark-parser.openPlayground`) controlled by
  `lark.codeLens.playground.enabled` (default `false`).
* **Formatting**: full-document and range formatting powered by
  `lark-parser-formatter` (`0.4.0+`, honoring `.lark-formatter.toml`,
  `[tool.lark.format]` in `pyproject.toml`, and `lark.format.*` fallback).

## Visualization & Live Playground

* **Railroad Diagram Model** (`lark/railroadModel`): returns normalized EBNF
  syntax trees (`choice`, `sequence`, `empty`, `optional`, `zero_or_more`,
  `one_or_more` with `item (sep item)*` separator folding, `repeat`,
  `nonterminal`, `terminal`, `literal`, `regex`, `char_range`, `alias`, and
  `template_call` with optional in-place expansion and cycle protection).
  Consolidates `%override`/`%extend` statements and falls back to the last
  valid AST during live edits.
* **Dependency Graph** (`lark/dependencyGraph`): builds a directed graph of
  local, imported, and unresolved rules/terminals with edge kinds (`reference`,
  `template_arg`, `ignore`, `override`, `extend`), reachability analysis from
  effective start rules, and Tarjan SCC cycle detection.
* **LALR(1) State Graph** (`lark/lalrStateGraph`): extracts deterministic
  BFS-numbered `LR0ItemSet` states, kernel/closure items, transitions,
  reductions, and `shift_reduce`/`reduce_reduce` conflicts from
  `LALR_Analyzer`, with optional `ruleFilter` and `maxStates` clamping.
* **Live Parse Preview** (`lark/parsePreview`): compiles and runs grammars
  directly from open in-memory buffers (including transitive `%import` buffers)
  with an LRU cache keyed by closure SHA-256 hash and parser options, timeout
  isolation (`timeoutMs`), incremental token streaming, serialized CSTs with
  Earley `_ambig` forests and `maybe_placeholders` support, reverse
  `grammarLocation` links (rules, terminals, and `->` aliases), and structured
  diagnostics for `UnexpectedToken`, `UnexpectedCharacters` (via `exc.allowed`),
  and `UnexpectedEOF`.

## Code Generation, Tooling & Debugging

* **Tree-Node & Alias Index** (`lark/documentAliases`): computes the runtime
  `Tree(data, children)` API produced by a grammar across `%import`,
  `%override`, and `%extend`, classifying each rule/alias producer with
  `inlining` (`"never"`, `"conditional"`, `"always"`), emitted flag
  (`isEmitted`), and arity computed over the real emitted child-count image.
* **Typed Python Stub Generator** (`lark/generatePythonStubs`): emits
  `ast.parse`-validated Python 3.11+ code across five styles: `transformer`
  (`Transformer[Token, Any]`), `v_args_inline` (`@v_args(inline=True)`),
  `visitor` (`Visitor[Token]`), `interpreter`
  (`lark.visitors.Interpreter[Token, Any]`), and `ast` (with backward-compatible
  alias `ast_utils`: `@dataclass` `ast_utils.Ast` nodes, optional `WithMeta`
  via `withMeta`, companion `Transformer`, and `build_transformer()`). Rejects
  unknown `style` values explicitly, sanitizes Python keyword collisions, and
  omits always-inlined rules.
* **Standalone Parser & JSON Table Export** (`lark/generateStandalone`):
  compiles LALR(1) grammars in memory to generate either a dependency-free
  standalone Python parser via `lark.tools.standalone.gen_standalone`
  (optional `compress`) or a pure-JSON LALR(1) table (`format: "lark-lalr-v1"`)
  via `memo_serialize` with reconstruction metadata (`larkVersion`,
  `startRules`, `lexer`, `keepAllTokens`, `maybePlaceholders`).
* **Sample Sentence Generator** (`lark/generateSentences`): synthesizes valid,
  deterministic sample inputs from any rule using exponential convergence
  weights, a four-level readability cascade over `interegular` FSMs for regex
  terminals, `%declare` terminal handling, whitespace-aware token joining, and
  optional Earley parse verification (`verifyParse`, `includeInvalid`).
* **Interactive LALR(1) Debugger** (`lark/debug/start`, `lark/debug/step`,
  `lark/debug/state`, `lark/debug/stop`): provides LRU-bounded interactive
  sessions with true `Shift` and per-rule `Reduce` micro-stepping over
  `ParserState`, `micro`/`token`/`reduction`/`continue` granularities,
  breakpoints by rule/alias/terminal name or `.lark` file line, and full
  `stateStack` LR kernel item inspection (both formatted strings and structured
  objects).
