[![Community-Project][dynova-banner-community]][dynova-homepage]

[![PyPI - Supported versions][badge-pypi-python-versions]][repository]
[![PyPI - Package version][badge-pypi-version]][repository]
[![PyPI - Downloads][badge-pypi-downloads]][repository]
[![PyPI - License][badge-pypi-license]][repository]

[![Codacy Badge - Code Quality](https://app.codacy.com/project/badge/Grade/32cf38efba474a4ab376b35ddfcf5e61)](https://app.codacy.com/gh/dynovaio/lark-parser-language-server/dashboard?utm_source=gh&utm_medium=referral&utm_content=&utm_campaign=Badge_grade)
[![Codacy Badge - Code Coverage](https://app.codacy.com/project/badge/Coverage/32cf38efba474a4ab376b35ddfcf5e61)](https://app.codacy.com/gh/dynovaio/lark-parser-language-server/dashboard?utm_source=gh&utm_medium=referral&utm_content=&utm_campaign=Badge_coverage)
[![pipeline status](https://gitlab.com/softbutterfly/open-source/lark-parser-language-server/badges/master/pipeline.svg)](https://gitlab.com/softbutterfly/open-source/lark-parser-language-server/-/commits/master)

# Lark Parser Language Server

Lark Parser Language Server is a Language Server Protocol (LSP) implementation
for the Lark parsing library. It provides features such as syntax highlighting,
code completion, and error checking for Lark grammar files in compatible code
editors.

## ✨ Features

The language server provides the following LSP features:

* **Diagnostics**: Syntax error detection and undefined symbol validation
* **Code Completion**: Intelligent suggestions for rules, terminals, and
keywords
* **Hover Information**: Documentation and type information on hover
* **Go to Definition**: Navigate to rule and terminal definitions
* **Find References**: Locate all usages of symbols
* **Document Symbols**: Outline view with rules and terminals
* **Semantic Analysis**: Advanced grammar validation
* **Formatting**: Full-document and range formatting powered by
`lark-parser-formatter` (supports `.lark-formatter.toml` and
`[tool.lark.format]` in `pyproject.toml`)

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

Documentation is available at our [docs site ↗][docs].

## Release Notes

All changes to versions of this library are listed in our
[change log ↗][changelog].

## Contributing

Contributions are greatly appreciated.

Please fork this repository and open a pull request to make grammar tweaks, add
support for other subgrammars etc.

## Contributors

See the list of contributors in our [contributors page ↗][contributors].

## License

This project is licensed under the terms of the Apache-2.0 license. See the
[LICENSE ↗][license] file.

[dynova-homepage]: https://dynova.io
[dynova-banner-community]: https://gitlab.com/softbutterfly/open-source/open-source-office/-/raw/master/assets/dynova/dynova-open-source--banner--community-project.png
[badge-pypi-python-versions]: https://img.shields.io/pypi/pyversions/lark-parser-language-server
[badge-pypi-version]: https://img.shields.io/pypi/v/lark-parser-language-server
[badge-pypi-downloads]: https://img.shields.io/pypi/dm/lark-parser-language-server
[badge-pypi-license]: https://img.shields.io/pypi/l/lark-parser-language-server

[repository]: https://gitlab.com/softbutterfly/open-source/lark-parser-language-server
[docs]: https://softbutterfly.gitlab.io/open-source/lark-parser-language-server
[changelog]: https://gitlab.com/softbutterfly/open-source/lark-parser-language-server/-/blob/develop/CHANGELOG.md
[contributors]: https://gitlab.com/softbutterfly/open-source/lark-parser-language-server/-/graphs/develop
[license]: https://gitlab.com/softbutterfly/open-source/lark-parser-language-server/-/blob/develop/LICENSE
