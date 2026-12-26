# How to contribute to this project

> If you are interested in contributing to the development and maintenance of
> this package, please use [uv](https://docs.astral.sh/uv/) for dependency and
> Python environment management.

## Environment

Clone the project:

```bash
git clone https://gitlab.com/softbutterfly/open-source/lark-parser-language-server.git
cd lark-parser-language-server
```

Install the dependencies (including dev tools):

```bash
uv sync --all-groups
```

## Testing, linting, and type checking

Use `uv` and the `poe` tasks defined in `pyproject.toml`:

```bash
uv run ruff check src/ tests/ scripts/
uv run ruff format --check src/ tests/ scripts/
uv run ty check
uv run pytest --cov=lark_parser_language_server --cov-report=term-missing
```

To run the full test matrix across supported Python versions, use `tox`:

```bash
uv run poe test:tox
```

To lint Markdown documentation and build the docs site:

```bash
uv run poe lint:docs
uv run poe docs:build
```

## Do you want to send a PR?

Before making your first commit and submitting your merge request, run:

```bash
uv run pre-commit install
```

Then commit your changes following Conventional Commits.

## Code of Conduct

> Please note that this project is published with a Code of Conduct for
> collaborators. By participating in this project, you agree to abide by its
> terms.
