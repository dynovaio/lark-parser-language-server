[![Community-Project][repository:banner]][dynova:homepage]

[![PyPI - Supported versions][pypi:badge:python]][pypi:package]
[![PyPI - Package version][pypi:badge:version]][pypi:package]
[![PyPI - Downloads][pypi:badge:downloads]][pypi:package]
[![PyPI - License][pypi:badge:license]][pypi:package]

[![Codacy Grade Badge][codacy:grade]][codacy:dashboard]
[![Codacy Coverage Badge][codacy:coverage]][codacy:dashboard]
[![GitLab Pipeline Status][repository:pipeline]][repository:commits]

# Lark Parser Language Server

**Language Server Protocol (LSP) implementation for Lark grammar files.**

Lark Parser Language Server is a Language Server Protocol (LSP) implementation
for the Lark parsing library. It provides features such as syntax highlighting,
code completion, and error checking for Lark grammar files in compatible code
editors.

## ✨ Features

The language server provides the following LSP features:

* **Diagnostics & LALR(1) Validation**: Syntax error detection, undefined
  symbol validation, dual Earley / LALR(1) conflict analysis (`Shift/Reduce` and
  `Reduce/Reduce`), and multi-file validation backed by open in-memory buffers
* **Static Linter & Improvements**: `DiagnosticTag.Unnecessary` warnings/hints
  (`unused-import`, `unused-template-param`, `unreachable-symbol`),
  `unproductive-recursion`, `redundant-inline-modifier`, `interegular`-powered
  regex shadowing/collision detection, `// lark-lint:` directives, and
  `lark/documentImprovements`
* **Quick Fixes & AST Refactorings**: `textDocument/codeAction` and
  `lark/refactoringEdits` (auto-import, stub creation, unused removal,
  suppress, extract rule/terminal, inline symbol, left-factor, inline
  `%import`, extract to `.lark` file, and convert to template)
* **Code Completion**: Context-aware suggestions for rules, terminals,
  template parameters, directives, and `%import` module paths/symbols
* **Hover Information**: Formatted CST documentation cards via
  `lark-parser-formatter` (`format_fragment`), including imported and stdlib
  grammars
* **Go to Definition**: Cross-file navigation for rules, terminals, template
  parameters, and `%import` module paths (including Lark stdlib)
* **Find References**: Workspace-wide reference lookup across transitive
  `%import` graphs (with alias tracking)
* **Rename Symbol**: Safe single- and multi-file rename (`prepareRename` +
  `rename`) preserving Lark `rule` vs `TERMINAL` casing and protecting stdlib
* **CodeLens**: Reference counts, `overrides` / `extends` links to imported
  base definitions, and optional `▶ Test Rule` playground lenses
  (`lark.codeLens.playground.enabled`, disabled by default)
* **Visualization Models**: Custom JSON-RPC endpoints `lark/railroadModel`
  (normalized EBNF syntax diagram trees with template expansion and separator
  loop folding), `lark/dependencyGraph` (directed symbol/import graph with
  Tarjan SCC cycle detection), and `lark/lalrStateGraph` (deterministic LALR(1)
  state/conflict graph)
* **Live Playground Runner**: Custom JSON-RPC request `lark/parsePreview`
  executing Lark (`earley`/`lalr`) against in-memory buffers with LRU caching,
  timeout isolation, `_ambig` ambiguity forests, token streams, and reverse
  `grammarLocation` mapping
* **Tree-Node & Alias Index**: Custom JSON-RPC request `lark/documentAliases`
  reporting emitted `Tree`/alias APIs, exact conditional inlining semantics,
  and real emitted arities across `%import`, `%override`, and `%extend`
* **Code Generation**: Custom JSON-RPC requests `lark/generatePythonStubs`
  (typed `transformer`, `v_args_inline`, `visitor`, `interpreter`, and `ast` /
  `ast_utils` stubs with optional `withMeta` support) and
  `lark/generateStandalone` (standalone Python parser or pure-JSON LALR(1)
  table export)
* **Sample Sentence Generator**: Custom JSON-RPC request
  `lark/generateSentences` synthesizing valid deterministic test inputs with
  convergence-weighted EBNF expansion and `interegular` FSM sampling
* **Interactive LALR(1) Debugger**: Custom JSON-RPC endpoints
  `lark/debug/{start,step,state,stop}` supporting `Shift`/`Reduce`
  micro-stepping, granularities, breakpoints by name or grammar line, and LR
  `stateStack` / `valueStack` inspection
* **Semantic Tokens**: Full and range contextual highlighting (rules,
  terminals, parameters, tree aliases, namespaces, directives, operators)
* **Folding Ranges**: AST-based folding for multiline definitions, grouped
  `%import` blocks, comment blocks, `lark-fmt: off/on`, and `#region`
* **Document Symbols**: Outline view with rules and terminals
* **Document Imports API**: Custom JSON-RPC request `lark/documentImports`
  returning structured import trees for editor side views
* **Formatting**: Full-document and range formatting powered by
  `lark-parser-formatter` (`0.4.0+`, supports `.lark-formatter.toml`,
  `[tool.lark.format]` in `pyproject.toml`, and `lark.format.*` LSP fallback)

## Requirements

* Python 3.11.0 or higher

## Install

Install from PyPI

```bash
pip install lark-parser-language-server
```

## Usage

Run the language server as a Python module:

```bash
# Run the server
python -m lark_parser_language_server

# Run with TCP (for debugging)
python -m lark_parser_language_server --tcp --host 127.0.0.1 --port 2087
```

Alternatively, use the `lark-parser-language-server` console script:

```bash
# Run the server
lark-parser-language-server

# Run with TCP (for debugging)
lark-parser-language-server --tcp --host 127.0.0.1 --port 2087
```

## Docs

Documentation is available at our [docs site ↗][docs:url], including:

* [LSP Features](docs/features.md)
* [Usage & Integrations](docs/integrations.md)

## Release Notes

All changes to versions of this library are listed in our
[change log ↗][repository:changelog].

## Contributing

Contributions are greatly appreciated.

Please fork [this repository ↗][repository:url] and open a merge request to
make grammar tweaks, add support for other subgrammars etc.

## Contributors

See the list of contributors in our [contributors page ↗][repository:contributors].

## License

This project is licensed under the terms of the Apache-2.0 license. See the
[LICENSE ↗][repository:license] file.

[dynova:homepage]: https://dynova.io
[repository:banner]: https://gitlab.com/softbutterfly/open-source/open-source-office/-/raw/master/assets/dynova/dynova-open-source--banner--community-project.png
[repository:url]: https://gitlab.com/softbutterfly/open-source/lark-parser-language-server
[repository:pipeline]: https://gitlab.com/softbutterfly/open-source/lark-parser-language-server/badges/master/pipeline.svg
[repository:commits]: https://gitlab.com/softbutterfly/open-source/lark-parser-language-server/-/commits/master
[repository:contributors]: https://gitlab.com/softbutterfly/open-source/lark-parser-language-server/-/graphs/develop
[repository:changelog]: https://gitlab.com/softbutterfly/open-source/lark-parser-language-server/-/blob/develop/CHANGELOG.md
[repository:license]: https://gitlab.com/softbutterfly/open-source/lark-parser-language-server/-/blob/develop/LICENSE

[docs:url]: https://softbutterfly.gitlab.io/open-source/lark-parser-language-server

[pypi:package]: https://pypi.org/project/lark-parser-language-server/
[pypi:badge:python]: https://img.shields.io/pypi/pyversions/lark-parser-language-server
[pypi:badge:version]: https://img.shields.io/pypi/v/lark-parser-language-server
[pypi:badge:downloads]: https://img.shields.io/pypi/dm/lark-parser-language-server
[pypi:badge:license]: https://img.shields.io/pypi/l/lark-parser-language-server

[codacy:grade]: https://app.codacy.com/project/badge/Grade/837a4ad462014a46a2643ae6e974cee9
[codacy:coverage]: https://app.codacy.com/project/badge/Coverage/837a4ad462014a46a2643ae6e974cee9
[codacy:dashboard]: https://app.codacy.com/gl/softbutterfly/lark-parser-language-server/dashboard
