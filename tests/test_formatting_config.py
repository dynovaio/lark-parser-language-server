"""Tests for formatter fallback configuration resolution."""

from lsprotocol.types import FormattingOptions

from lark_parser_language_server.document import LarkDocument
from lark_parser_language_server.formatting import (
    has_project_formatter_config,
    infer_document_colon_column,
    normalize_format_settings,
    resolve_formatter_config,
)


class TestFormattingConfig:
    def test_normalize_format_settings_camel_and_snake(self):
        norm = normalize_format_settings(
            {
                "alignColons": "trailing",
                "indent_width": 2,
                "collapseImports": False,
                "unknownKey": 123,
                "tabWidth": None,
            }
        )
        assert norm == {
            "align_colons": "trailing",
            "indent_width": 2,
            "collapse_imports": False,
        }
        assert normalize_format_settings(None) == {}

    def test_precedence_project_file_over_lsp_fallback(self, tmp_path):
        grammar = tmp_path / "g.lark"
        grammar.write_text('start: "a"\n', encoding="utf-8")

        # No project config -> fallback applies
        assert has_project_formatter_config(grammar) is False
        cfg_fb = resolve_formatter_config(
            grammar,
            fallback_settings={"alignColons": "none", "indentWidth": 2},
            options=FormattingOptions(tab_size=2, insert_spaces=True),
        )
        assert cfg_fb.align_colons == "none"

        # Project .lark-formatter.toml overrides fallback
        (tmp_path / ".lark-formatter.toml").write_text(
            'align_colons = "trailing"\n',
            encoding="utf-8",
        )
        assert has_project_formatter_config(grammar) is True
        cfg_proj = resolve_formatter_config(
            grammar,
            fallback_settings={"alignColons": "none"},
        )
        assert cfg_proj.align_colons == "trailing"

    def test_pyproject_toml_format_table_detected(self, tmp_path):
        sub = tmp_path / "sub"
        sub.mkdir()
        grammar = sub / "g.lark"
        grammar.write_text('start: "a"\n', encoding="utf-8")
        (tmp_path / "pyproject.toml").write_text(
            '[tool.lark.format]\nalign_colons = "none"\n',
            encoding="utf-8",
        )
        assert has_project_formatter_config(grammar) is True
        cfg = resolve_formatter_config(
            grammar,
            fallback_settings={"alignColons": "trailing"},
        )
        assert cfg.align_colons == "none"

    def test_infer_document_colon_column(self):
        src = 'start : expr\nexpr  : "a"\nitem  : "b"\n'
        doc = LarkDocument("file:///align.lark", src)
        cfg_trailing = resolve_formatter_config(
            None, fallback_settings={"alignColons": "trailing"}
        )
        assert infer_document_colon_column(doc, cfg_trailing) == 6

        cfg_none = resolve_formatter_config(
            None, fallback_settings={"alignColons": "none"}
        )
        assert infer_document_colon_column(doc, cfg_none) is None

        # Trailing config with no rule colon lines returns None
        comment_only = LarkDocument("file:///comments.lark", "// just a comment\n")
        assert infer_document_colon_column(comment_only, cfg_trailing) is None

    def test_invalid_pyproject_toml_and_non_dict_tables(self, tmp_path):
        grammar = tmp_path / "g.lark"
        grammar.write_text('start: "a"\n', encoding="utf-8")

        # Broken TOML should not raise
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("[tool.lark.format\nbroken =", encoding="utf-8")
        assert has_project_formatter_config(grammar) is False

        # Valid TOML without [tool] table
        pyproject.write_text('[project]\nname = "x"\n', encoding="utf-8")
        assert has_project_formatter_config(grammar) is False

        # Valid TOML with [tool] but without [tool.lark]
        pyproject.write_text("[tool.ruff]\nline-length = 88\n", encoding="utf-8")
        assert has_project_formatter_config(grammar) is False

    def test_resolve_formatter_config_handles_invalid_fallback_values(
        self, tmp_path, monkeypatch
    ):
        from lark_parser_formatter import FormatterConfig

        def _bad_from_dict(_data):
            raise ValueError("invalid config")

        monkeypatch.setattr(FormatterConfig, "from_dict", staticmethod(_bad_from_dict))
        missing_grammar = tmp_path / "does_not_exist.lark"
        cfg = resolve_formatter_config(
            missing_grammar,
            fallback_settings={"alignColons": "none"},
        )
        assert cfg == resolve_formatter_config(None)

        # None source_path with empty fallback uses defaults
        assert resolve_formatter_config(None, fallback_settings={}) is not None
