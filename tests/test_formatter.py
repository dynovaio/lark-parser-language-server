"""Integration tests for formatting powered by lark-parser-formatter."""

from lsprotocol.types import (
    DocumentFormattingParams,
    DocumentRangeFormattingParams,
    FormattingOptions,
    Position,
    Range,
    TextDocumentIdentifier,
    TextEdit,
)

from lark_parser_language_server.document import LarkDocument
from lark_parser_language_server.server import LarkLanguageServer


def _apply_edit(source: str, edit: TextEdit) -> str:
    """Apply a single LSP TextEdit (0-based line/character) to ``source``."""
    lines = source.splitlines(keepends=True)

    def offset_of(pos: Position) -> int:
        if pos.line >= len(lines):
            return len(source)
        return sum(len(line) for line in lines[: pos.line]) + pos.character

    start = offset_of(edit.range.start)
    end = offset_of(edit.range.end)
    return source[:start] + edit.new_text + source[end:]


class TestDocumentFormatting:
    """Tests for LarkDocument.format powered by lark-parser-formatter."""

    def test_format_aligns_rules_and_preserves_comment_blocks(self):
        """Consecutive comment lines stay grouped and rule colons align."""
        source = '// Header line 1\n// Header line 2\nshort: "a"\nlonger_rule: "b"\n'
        doc = LarkDocument("file:///test.lark", source)
        options = FormattingOptions(tab_size=4, insert_spaces=True)

        edits = doc.format(options)

        assert len(edits) == 1
        result = _apply_edit(source, edits[0])
        assert "// Header line 1\n// Header line 2\n" in result
        assert 'short       : "a"\n' in result
        assert 'longer_rule : "b"\n' in result

    def test_format_relative_single_import(self):
        """Relative single-symbol %import must not gain an extra dot."""
        source = "%import .foo\nstart: foo\n"
        doc = LarkDocument("file:///test.lark", source)
        options = FormattingOptions(tab_size=4, insert_spaces=True)

        edits = doc.format(options)

        assert len(edits) == 1
        result = _apply_edit(source, edits[0])
        assert "%import .foo" in result
        assert "%import ..foo" not in result

    def test_format_shortening_document_has_accurate_range(self):
        """Shrinking line count must replace the entire original document."""
        source = 'start: "a"\n\n\n\n\n\nother: "b"\n'
        doc = LarkDocument("file:///test.lark", source)
        options = FormattingOptions(tab_size=4, insert_spaces=True)

        edits = doc.format(options)

        assert len(edits) == 1
        result = _apply_edit(source, edits[0])
        assert result == 'start : "a"\n\nother : "b"\n'

    def test_format_idempotent_returns_empty_list(self):
        """Formatting an already formatted document produces no edits."""
        source = 'start : "a"\n\nother : "b"\n'
        doc = LarkDocument("file:///test.lark", source)
        options = FormattingOptions(tab_size=4, insert_spaces=True)

        assert doc.format(options) == []

    def test_format_empty_document_returns_empty_list(self):
        """Formatting an empty document returns no edits."""
        doc = LarkDocument("file:///test.lark", "")
        options = FormattingOptions(tab_size=4, insert_spaces=True)

        assert doc.format(options) == []

    def test_format_syntax_error_returns_empty_list(self):
        """Formatting an unparseable document returns no edits."""
        doc = LarkDocument("file:///test.lark", "start: @@@\n")
        options = FormattingOptions(tab_size=4, insert_spaces=True)

        assert doc.format(options) == []

    def test_format_respects_insert_final_newline_false(self):
        """Respect insert_final_newline=False from LSP FormattingOptions."""
        source = 'start:   "a"\n'
        doc = LarkDocument("file:///test.lark", source)
        options = FormattingOptions(
            tab_size=4, insert_spaces=True, insert_final_newline=False
        )

        edits = doc.format(options)

        assert len(edits) == 1
        assert not edits[0].new_text.endswith("\n")

    def test_format_respects_tabs_and_tab_size(self):
        """Respect insert_spaces=False and tab_size from LSP FormattingOptions."""
        source = 'start: "a"\n    | "b"\n'
        doc = LarkDocument("file:///test.lark", source)
        options = FormattingOptions(tab_size=2, insert_spaces=False)

        edits = doc.format(options)

        assert len(edits) == 1
        assert '\t| "b"' in edits[0].new_text

    def test_format_discovers_lark_formatter_toml(self, tmp_path):
        """Discover .lark-formatter.toml next to the grammar file."""
        config_file = tmp_path / ".lark-formatter.toml"
        config_file.write_text(
            'align_colons = "none"\ncomment_style = "#"\n', encoding="utf-8"
        )
        grammar_file = tmp_path / "test.lark"
        source = '// note\nshort: "a"\nlonger_rule: "b"\n'
        grammar_file.write_text(source, encoding="utf-8")

        doc = LarkDocument(grammar_file.as_uri(), source)
        edits = doc.format(FormattingOptions(tab_size=4, insert_spaces=True))

        assert len(edits) == 1
        result = _apply_edit(source, edits[0])
        assert result.startswith("# note\n")
        assert 'short: "a"\n' in result
        assert 'longer_rule: "b"\n' in result

    def test_format_discovers_pyproject_toml_section(self, tmp_path):
        """Discover [tool.lark.format] in pyproject.toml."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[tool.lark.format]\nalign_colons = "none"\n', encoding="utf-8"
        )
        grammar_file = tmp_path / "test.lark"
        source = 'short: "a"\nlonger_rule: "b"\n'
        grammar_file.write_text(source, encoding="utf-8")

        doc = LarkDocument(grammar_file.as_uri(), source)
        edits = doc.format(FormattingOptions(tab_size=4, insert_spaces=True))

        assert len(edits) == 1
        result = _apply_edit(source, edits[0])
        assert 'short: "a"\n' in result
        assert 'longer_rule: "b"\n' in result

    def test_format_supports_v020_wrap_long_lines_and_reflow_comments(self, tmp_path):
        """Support wrap_long_lines and reflow_comments introduced in formatter 0.2.0."""
        config_file = tmp_path / ".lark-formatter.toml"
        config_file.write_text(
            "column_limit = 40\nwrap_long_lines = true\nreflow_comments = true\n",
            encoding="utf-8",
        )
        grammar_file = tmp_path / "wrapped.lark"
        source = (
            "// This is a very long standalone comment line that should be reflowed nicely across multiple lines.\n"
            'start: "alpha" "bravo" "charlie" "delta" "echo" "foxtrot"\n'
        )
        grammar_file.write_text(source, encoding="utf-8")

        doc = LarkDocument(grammar_file.as_uri(), source)
        edits = doc.format(FormattingOptions(tab_size=4, insert_spaces=True))

        assert len(edits) == 1
        result = _apply_edit(source, edits[0])
        assert "\\\n" in result
        comment_lines = [line for line in result.splitlines() if line.startswith("//")]
        assert len(comment_lines) >= 2

        # Formatted output with backslash continuations parses cleanly with 0 diagnostics
        reloaded = LarkDocument(grammar_file.as_uri(), result)
        assert reloaded.get_diagnostics() == []

    def test_format_supports_v021_multi_dot_relative_imports_and_hover(self, tmp_path):
        """Support multi-dot relative imports introduced in formatter 0.2.1 across format and hover."""
        config_file = tmp_path / ".lark-formatter.toml"
        config_file.write_text(
            "group_imports = true\ncollapse_imports = true\n",
            encoding="utf-8",
        )
        grammar_file = tmp_path / "nested" / "sub" / "grammar.lark"
        grammar_file.parent.mkdir(parents=True)
        source = (
            'start: WORD NUMBER\nWORD: "w"\n'
            "%import ..common.WS\n"
            "%import ..common.NUMBER\n"
            "%import ...shared.tokens (IDENT)\n"
            "%ignore WS\n"
        )
        grammar_file.write_text(source, encoding="utf-8")

        doc = LarkDocument(grammar_file.as_uri(), source)
        edits = doc.format(FormattingOptions(tab_size=4, insert_spaces=True))

        assert len(edits) == 1
        result = _apply_edit(source, edits[0])
        assert "%import ...shared.tokens (IDENT)\n" in result
        assert "%import ..common (NUMBER, WS)\n" in result
        assert "%import .common (" not in result

        reloaded = LarkDocument(grammar_file.as_uri(), result)
        messages = [d.message for d in reloaded.get_diagnostics()]
        assert not any(msg.startswith("Parse error:") for msg in messages)

        # Hover over NUMBER resolves its imported definition and formats ..common path
        num_line = next(
            idx for idx, line in enumerate(reloaded.lines) if line.startswith("start")
        )
        num_col = reloaded.lines[num_line].index("NUMBER") + 1
        hover = reloaded.get_hover_info(num_line, num_col)
        assert hover is not None
        assert "* Imported from `..common`" in hover.contents.value
        assert "%import ..common (NUMBER, WS)" in hover.contents.value


class TestDocumentRangeFormatting:
    """Tests for LarkDocument.format_range powered by compute_range_edit."""

    def test_format_range_modifies_only_selected_rule(self):
        """Range formatting leaves unselected rules untouched."""
        source = 'first:   "a"\n\nsecond:   "b"\n\nthird:   "c"\n'
        doc = LarkDocument("file:///test.lark", source)
        options = FormattingOptions(tab_size=4, insert_spaces=True)
        selection = Range(
            start=Position(line=2, character=0),
            end=Position(line=2, character=10),
        )

        edits = doc.format_range(selection, options)

        assert len(edits) == 1
        result = _apply_edit(source, edits[0])
        assert 'first:   "a"' in result
        assert 'second : "b"' in result
        assert 'third:   "c"' in result

    def test_format_range_end_character_zero_excludes_next_line(self):
        """A selection ending at col 0 of the next line excludes that line."""
        source = 'first:   "a"\n\nsecond:   "b"\n'
        doc = LarkDocument("file:///test.lark", source)
        options = FormattingOptions(tab_size=4, insert_spaces=True)
        selection = Range(
            start=Position(line=0, character=0),
            end=Position(line=1, character=0),
        )

        edits = doc.format_range(selection, options)

        assert len(edits) == 1
        result = _apply_edit(source, edits[0])
        assert 'first  : "a"' in result
        assert 'second:   "b"' in result

    def test_format_range_eof_without_trailing_newline(self):
        """Range formatting at EOF without trailing newline handles final line."""
        source = 'first:   "a"\n\nsecond:   "b"'
        doc = LarkDocument("file:///test.lark", source)
        options = FormattingOptions(
            tab_size=4, insert_spaces=True, insert_final_newline=False
        )
        selection = Range(
            start=Position(line=2, character=0),
            end=Position(line=2, character=13),
        )

        edits = doc.format_range(selection, options)

        assert len(edits) == 1
        result = _apply_edit(source, edits[0])
        assert result == 'first:   "a"\n\nsecond : "b"'

    def test_format_range_on_blank_line_returns_empty_list(self):
        """Range covering only empty lines returns no edits."""
        source = 'first : "a"\n\n\nsecond : "b"\n'
        doc = LarkDocument("file:///test.lark", source)
        options = FormattingOptions(tab_size=4, insert_spaces=True)
        selection = Range(
            start=Position(line=1, character=0),
            end=Position(line=2, character=0),
        )

        assert doc.format_range(selection, options) == []

    def test_format_range_empty_or_invalid_returns_empty_list(self):
        """Empty or unparseable documents return no range edits."""
        options = FormattingOptions(tab_size=4, insert_spaces=True)
        selection = Range(
            start=Position(line=0, character=0),
            end=Position(line=0, character=5),
        )

        assert (
            LarkDocument("file:///empty.lark", "").format_range(selection, options)
            == []
        )
        assert (
            LarkDocument("file:///bad.lark", "start: @@@\n").format_range(
                selection, options
            )
            == []
        )


class TestServerFormattingHandlers:
    """Tests for LSP formatting handlers in LarkLanguageServer."""

    def test_formatting_and_range_formatting_handlers_missing_uri(self):
        """Handlers return [] when the requested URI is not open."""
        server = LarkLanguageServer()
        options = FormattingOptions(tab_size=4, insert_spaces=True)

        fmt_result = server.document_formatting_handler()(
            DocumentFormattingParams(
                text_document=TextDocumentIdentifier(uri="file:///missing.lark"),
                options=options,
            )
        )
        range_result = server.document_range_formatting_handler()(
            DocumentRangeFormattingParams(
                text_document=TextDocumentIdentifier(uri="file:///missing.lark"),
                range=Range(
                    start=Position(line=0, character=0),
                    end=Position(line=0, character=5),
                ),
                options=options,
            )
        )

        assert fmt_result == []
        assert range_result == []
