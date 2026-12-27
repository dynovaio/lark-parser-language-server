"""Tests for lark_parser_language_server.document module."""

from unittest.mock import patch

from lark.exceptions import LarkError, ParseError
from lsprotocol.types import (
    DiagnosticSeverity,
    FormattingOptions,
    Position,
    Range,
)

from lark_parser_language_server.document import LarkDocument
from tests.fixtures import (
    COMMENTED_GRAMMAR,
    EMPTY_GRAMMAR,
    IMPORT_GRAMMAR,
    MIXED_GRAMMAR,
    SIMPLE_GRAMMAR,
    UNDEFINED_REFERENCES_GRAMMAR,
    VALID_GRAMMAR,
)


class TestLarkDocument:
    """Test cases for LarkDocument class."""

    def test_init_with_valid_grammar(self):
        """Test initialization with valid grammar."""
        doc = LarkDocument("file:///test.lark", VALID_GRAMMAR)

        assert doc.uri == "file:///test.lark"
        assert doc.source == VALID_GRAMMAR
        assert doc.lines == VALID_GRAMMAR.splitlines()
        assert isinstance(doc._symbol_table, object)
        assert doc._parsed_tree is not None
        assert doc._diagnostics == []
        assert doc._ast is not None

    def test_init_with_empty_grammar(self):
        """Test initialization with empty grammar."""
        doc = LarkDocument("file:///test.lark", EMPTY_GRAMMAR)

        assert doc.uri == "file:///test.lark"
        assert doc.source == EMPTY_GRAMMAR
        assert doc.lines == []
        # Empty grammar should have parse errors
        diagnostics = doc.get_diagnostics()
        assert len(diagnostics) > 0  # Should have diagnostics for empty grammar

    def test_init_with_simple_grammar(self):
        """Test initialization with simple grammar."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        # Should have parsed successfully
        assert doc._parsed_tree is not None
        assert doc._ast is not None

        # Should have extracted symbols
        assert hasattr(doc._symbol_table, "definitions")
        assert hasattr(doc._symbol_table, "references")

    def test_analyze_method_flow(self):
        """Test the analysis method flow."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        # All analysis steps should have completed
        assert doc._parsed_tree is not None
        assert doc._ast is not None
        assert hasattr(doc._symbol_table, "definitions")

    @patch("lark_parser_language_server.document.PARSER.parse")
    def test_parse_grammar_error_handling(self, mock_parse):
        """Test parse grammar error handling."""
        mock_parse.side_effect = ParseError("Test parse error")

        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        diagnostics = doc.get_diagnostics()
        assert len(diagnostics) > 0
        assert "Error analyzing document" in diagnostics[0].message

    @patch("lark_parser_language_server.document.AST_BUILDER.build")
    def test_build_ast_error_handling(self, mock_build):
        """Test AST building error handling."""
        mock_build.side_effect = Exception("AST build error")

        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        diagnostics = doc.get_diagnostics()
        assert len(diagnostics) > 0

    @patch("lark_parser_language_server.analysis.lalr_analyzer.Lark")
    def test_load_document_grammar_error(self, mock_lark):
        """Test load document grammar error handling."""
        mock_lark.side_effect = LarkError("Grammar error")

        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        diagnostics = doc.get_diagnostics()
        assert len(diagnostics) > 0

    @patch("lark_parser_language_server.analysis.lalr_analyzer.Lark")
    def test_load_document_grammar_uses_fs_path(self, mock_lark):
        """Test file:// URIs are resolved to filesystem paths for Lark."""
        LarkDocument("file:///home/user/project/main.lark", SIMPLE_GRAMMAR)

        mock_lark.assert_called_once()
        assert mock_lark.call_args.kwargs["source_path"] == (
            "/home/user/project/main.lark"
        )

    @patch("logging.Logger.warning")
    @patch("lark_parser_language_server.analysis.lalr_analyzer.Lark")
    def test_load_document_grammar_non_file_uri_omits_source_path(
        self, mock_lark, mock_warning
    ):
        """Test non-file URIs omit source_path and log a warning."""
        LarkDocument("untitled:Untitled-1", SIMPLE_GRAMMAR)

        mock_lark.assert_called_once()
        assert "source_path" not in mock_lark.call_args.kwargs
        mock_warning.assert_called_once()

    def test_load_document_grammar_relative_import(self, tmp_path):
        """Test relative grammar %import resolves from a file:// URI."""
        sub_grammar = tmp_path / "sub.lark"
        sub_grammar.write_text('ITEM: "hello"\n', encoding="utf-8")

        main_grammar = tmp_path / "main.lark"
        main_source = "%import .sub.ITEM\nstart: ITEM\n"
        main_grammar.write_text(main_source, encoding="utf-8")

        doc = LarkDocument(main_grammar.as_uri(), main_source)

        assert doc.get_diagnostics() == []

    def test_on_parse_error_handler(self):
        """Test parse error handler."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        handler = doc._on_parse_error_handler()

        # Test with error that has line/column
        error = ParseError("Test error")
        error.line = 5
        error.column = 10

        result = handler(error)
        assert result is True

        # Should have added a diagnostic
        diagnostics = doc.get_diagnostics()
        parse_errors = [d for d in diagnostics if "Parse error" in d.message]
        assert len(parse_errors) > 0

    def test_add_diagnostic(self):
        """Test adding diagnostics."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        initial_count = len(doc._diagnostics)

        # Add diagnostic with error object
        error = Exception("Test error")
        error.line = 1
        error.column = 5
        error.width = 3

        doc._add_diagnostic(error, DiagnosticSeverity.Warning, "Custom message")

        assert len(doc._diagnostics) == initial_count + 1
        diagnostic = doc._diagnostics[-1]
        assert diagnostic.message == "Custom message"
        assert diagnostic.severity == DiagnosticSeverity.Warning
        assert diagnostic.source == "lark-parser-language-server"

    def test_add_diagnostic_boundary_checking(self):
        """Test diagnostic boundary checking."""
        doc = LarkDocument("file:///test.lark", "line1\nline2")

        # Test with out-of-bounds line
        error = Exception("Test error")
        error.line = -1
        error.column = 0
        error.width = 1

        doc._add_diagnostic(error)

        diagnostic = doc._diagnostics[-1]
        assert diagnostic.range.start.line >= 0
        assert diagnostic.range.start.character >= 0

    def test_add_diagnostic_no_attributes(self):
        """Test diagnostic with error that has no line/column attributes."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        error = Exception("Simple error")
        # No line/column/width attributes

        doc._add_diagnostic(error)

        diagnostic = doc._diagnostics[-1]
        assert diagnostic.range.start.line == 0
        assert diagnostic.range.start.character == 0

    def test_get_diagnostics(self):
        """Test getting diagnostics."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        diagnostics = doc.get_diagnostics()
        assert isinstance(diagnostics, list)

        # Add a diagnostic and verify it's returned
        doc._add_diagnostic(Exception("Test"), message="Test diagnostic")
        diagnostics = doc.get_diagnostics()
        assert len(diagnostics) > 0

    def test_get_symbol_at_position(self):
        """Test getting symbol at position."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        # Test valid position
        symbol = doc.get_symbol_at_position(0, 0)
        # May or may not return a symbol depending on content
        if symbol:
            assert isinstance(symbol, tuple)
            assert len(symbol) == 3  # (name, start, end)
            assert isinstance(symbol[0], str)
            assert isinstance(symbol[1], int)
            assert isinstance(symbol[2], int)

    def test_get_symbol_at_position_out_of_bounds(self):
        """Test getting symbol at out-of-bounds positions."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        # Line out of bounds
        result = doc.get_symbol_at_position(1000, 0)
        assert result is None

        # Column out of bounds
        result = doc.get_symbol_at_position(0, 1000)
        assert result is None

    def test_get_symbol_at_position_word_boundaries(self):
        """Test symbol detection at word boundaries."""
        doc = LarkDocument("file:///test.lark", "test_symbol another")

        # Test at different positions
        for col in range(len(doc.lines[0])):
            symbol = doc.get_symbol_at_position(0, col)
            # Should either return None or a valid symbol tuple
            if symbol:
                assert isinstance(symbol, tuple)
                assert len(symbol) == 3

    def test_get_definition_location(self):
        """Test getting definition location."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        # Test with existing symbols (may or may not exist in simple grammar)
        location = doc.get_definition_location("start")
        if location:
            assert location.uri == doc.uri
            assert isinstance(location.range, Range)

        # Test with non-existent symbol
        location = doc.get_definition_location("nonexistent_symbol")
        assert location is None

    def test_get_references(self):
        """Test getting references."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        # Test with some symbol (may or may not have references)
        references = doc.get_references("start")
        assert isinstance(references, list)

        # Test with non-existent symbol
        references = doc.get_references("nonexistent_symbol")
        assert references == []

    def test_get_document_symbols(self):
        """Test getting document symbols."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        symbols = doc.get_document_symbols()
        assert isinstance(symbols, list)

        # If symbols exist, they should have proper structure
        for symbol in symbols:
            assert hasattr(symbol, "name")
            assert hasattr(symbol, "kind")
            assert hasattr(symbol, "range")

    def test_get_completions(self):
        """Test getting completions."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        completions = doc.get_completions(0, 0)
        assert isinstance(completions, list)

        # Should at least have keyword completions
        assert len(completions) > 0

        # Check completion structure
        for completion in completions:
            assert hasattr(completion, "label")
            assert hasattr(completion, "kind")

    def test_get_hover_info(self):
        """Test getting hover information."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        # Test at various positions
        hover = doc.get_hover_info(0, 0)
        # May or may not return hover info
        if hover:
            assert hasattr(hover, "contents")

        # Test at invalid position
        hover = doc.get_hover_info(1000, 1000)
        assert hover is None

    def test_format_with_valid_grammar(self):
        """Test formatting with valid grammar returns list[TextEdit]."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        options = FormattingOptions(
            tab_size=4, insert_spaces=True, insert_final_newline=True
        )
        result = doc.format(options)

        assert isinstance(result, list)
        assert len(result) == 1
        assert isinstance(result[0].new_text, str)

    def test_format_invalid_grammar_returns_empty_list(self):
        """Test formatting returns [] when source cannot be parsed."""
        doc = LarkDocument("file:///test.lark", "start: @@@\n")

        options = FormattingOptions(
            tab_size=2, insert_spaces=False, insert_final_newline=False
        )
        result = doc.format(options)

        assert result == []

    def test_format_options_variations(self):
        """Test formatting with different options."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        options = FormattingOptions(
            tab_size=4, insert_spaces=False, insert_final_newline=True
        )
        result = doc.format(options)
        assert isinstance(result, list)

        options = FormattingOptions(
            tab_size=2, insert_spaces=True, insert_final_newline=False
        )
        result = doc.format(options)
        assert isinstance(result, list)


class TestLarkDocumentErrorHandling:
    """Test error handling in LarkDocument."""

    def test_analyze_exception_handling(self):
        """Test analyze handles exceptions gracefully."""
        with patch.object(
            LarkDocument, "_parse_grammar", side_effect=Exception("Test error")
        ):
            doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

            diagnostics = doc.get_diagnostics()
            assert len(diagnostics) > 0
            assert "Error analyzing document" in diagnostics[0].message

    def test_collect_definitions_exception_handling(self):
        """Test collect definitions error handling."""
        with patch(
            "lark_parser_language_server.symbol_table.SymbolTable.collect_definitions",
            side_effect=Exception("Definition error"),
        ):
            doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

            diagnostics = doc.get_diagnostics()
            assert len(diagnostics) > 0

    def test_validate_definitions_with_errors(self):
        """Test validate definitions with symbol table errors."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        # Manually add an error to symbol table
        from lark_parser_language_server.symbol_table.errors import (
            MultipleDefinitionsError,
        )

        error = MultipleDefinitionsError("test_rule")
        doc._symbol_table.definition_errors.append((error, None))

        # Re-run validation
        doc._validate_definitions()

        # Should have added diagnostic for the error
        diagnostics = doc.get_diagnostics()
        assert any(str(error) in d.message for d in diagnostics)

    def test_validate_references_with_errors(self):
        """Test validate references with symbol table errors."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        # Manually add a reference error to symbol table
        from lark_parser_language_server.symbol_table.errors import (
            DefinitionNotFoundForReferenceError,
        )

        error = DefinitionNotFoundForReferenceError("undefined_rule")
        doc._symbol_table.reference_errors.append((error, None, None))

        # Re-run validation
        doc._validate_references()

        # Should have added diagnostic for the error
        diagnostics = doc.get_diagnostics()
        assert any(str(error) in d.message for d in diagnostics)


class TestLarkDocumentIntegration:
    """Integration tests for LarkDocument."""

    def test_complete_workflow_valid_grammar(self):
        """Test complete workflow with valid grammar."""
        doc = LarkDocument("file:///test.lark", VALID_GRAMMAR)

        # Should have completed all analysis steps
        assert doc._parsed_tree is not None
        assert doc._ast is not None

        # Should be able to provide all services
        diagnostics = doc.get_diagnostics()
        symbols = doc.get_document_symbols()
        completions = doc.get_completions(0, 0)

        assert isinstance(diagnostics, list)
        assert isinstance(symbols, list)
        assert isinstance(completions, list)

    def test_complete_workflow_complex_grammar(self):
        """Test complete workflow with complex grammar."""
        complex_grammar = """
        start: expr+

        ?expr: atom
             | expr "+" atom    -> add
             | expr "*" atom    -> mul

        atom: NUMBER           -> number
            | "(" expr ")"

        %import common.NUMBER
        %import common.WS_INLINE
        %ignore WS_INLINE
        """

        doc = LarkDocument("file:///test.lark", complex_grammar)

        # Should handle complex grammar
        assert doc._parsed_tree is not None
        diagnostics = doc.get_diagnostics()
        # Complex grammar might have some issues but shouldn't crash
        assert isinstance(diagnostics, list)

    def test_workflow_with_imports(self):
        """Test workflow with import statements."""
        doc = LarkDocument("file:///test.lark", IMPORT_GRAMMAR)

        # Should handle imports
        assert doc._parsed_tree is not None
        symbols = doc.get_document_symbols()
        assert isinstance(symbols, list)

    def test_workflow_with_comments(self):
        """Test workflow with commented grammar."""
        doc = LarkDocument("file:///test.lark", COMMENTED_GRAMMAR)

        # Should handle comments gracefully
        assert doc._parsed_tree is not None
        diagnostics = doc.get_diagnostics()
        symbols = doc.get_document_symbols()

        assert isinstance(diagnostics, list)
        assert isinstance(symbols, list)

    def test_edge_case_empty_lines(self):
        """Test handling of empty lines and whitespace."""
        grammar_with_empty_lines = """

        start: rule1


        rule1: "test"



        TERMINAL: /test/

        """

        doc = LarkDocument("file:///test.lark", grammar_with_empty_lines)

        # Should handle empty lines gracefully
        assert doc._parsed_tree is not None

        # Test position queries on empty lines
        for line_num in range(len(doc.lines)):
            symbol = doc.get_symbol_at_position(line_num, 0)
            # Should not crash
            assert symbol is None or isinstance(symbol, tuple)

    def test_edge_case_very_long_lines(self):
        """Test handling of very long lines."""
        long_rule = "start: " + " | ".join([f'"option{i}"' for i in range(50)])

        doc = LarkDocument("file:///test.lark", long_rule)

        # Should handle long lines
        assert doc._parsed_tree is not None

        # Test symbol queries at various positions
        symbol = doc.get_symbol_at_position(0, 0)
        if symbol:
            assert isinstance(symbol, tuple)

    def test_symbol_queries_consistency(self):
        """Test consistency of symbol-related queries."""
        doc = LarkDocument("file:///test.lark", MIXED_GRAMMAR)

        # Get all document symbols
        document_symbols = doc.get_document_symbols()

        # Test definition locations for each symbol
        for symbol in document_symbols:
            location = doc.get_definition_location(symbol.name)
            # Should either return a location or None
            if location:
                assert location.uri == doc.uri
                assert isinstance(location.range, Range)

    def test_completion_consistency(self):
        """Test completion consistency across different positions."""
        doc = LarkDocument("file:///test.lark", MIXED_GRAMMAR)

        # Test completions at different positions
        for line in range(min(3, len(doc.lines))):
            for col in range(
                min(10, len(doc.lines[line]) if line < len(doc.lines) else 0)
            ):
                completions = doc.get_completions(line, col)
                assert isinstance(completions, list)
                # Should always have at least keyword completions
                assert len(completions) > 0

    def test_hover_consistency(self):
        """Test hover consistency."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        # Test hover at various positions
        for line in range(min(3, len(doc.lines))):
            if line < len(doc.lines):
                for col in range(min(10, len(doc.lines[line]))):
                    hover = doc.get_hover_info(line, col)
                    # Should return None or valid hover
                    if hover:
                        assert hasattr(hover, "contents")

    def test_format_preserves_functionality(self):
        """Test that formatting preserves document functionality."""
        doc = LarkDocument("file:///test.lark", SIMPLE_GRAMMAR)

        options = FormattingOptions(
            tab_size=4, insert_spaces=True, insert_final_newline=True
        )
        edits = doc.format(options)
        assert len(edits) == 1

        new_doc = LarkDocument("file:///test_formatted.lark", edits[0].new_text)

        assert new_doc._parsed_tree is not None
        new_diagnostics = new_doc.get_diagnostics()
        new_symbols = new_doc.get_document_symbols()

        assert isinstance(new_diagnostics, list)
        assert isinstance(new_symbols, list)


class TestPhase2SemanticFixes:
    """Regression tests for Phase 2 semantic, diagnostic, and grammar fixes (B1-B6)."""

    def test_b1_and_b5_get_references_includes_parenthesized_and_excludes_lhs(self):
        """Test Find References returns RHS usages (including (...)) without LHS or aliases."""
        source = (
            'start: (foo | bar) -> root\nfoo: "a" | (foo "b") -> branch\nbar: "c"\n'
        )
        doc = LarkDocument("file:///refs.lark", source)

        foo_refs = doc.get_references("foo")
        assert len(foo_refs) == 2
        assert foo_refs[0].range.start == Position(line=0, character=8)
        assert foo_refs[1].range.start == Position(line=1, character=12)
        assert doc.get_references("root") == []

    def test_b2_undefined_references_detected_inside_rules(self):
        """Test undefined rules and terminals inside rules emit 0-based diagnostics."""
        doc = LarkDocument("file:///undef.lark", UNDEFINED_REFERENCES_GRAMMAR)
        messages = [d.message for d in doc.get_diagnostics()]

        assert any(
            "No definition found for rule 'undefined_rule'" in m for m in messages
        )
        assert any(
            "No definition found for terminal 'UNDEFINED_TERMINAL'" in m
            for m in messages
        )

    def test_b2_template_parameters_are_valid_in_local_scope_only(self):
        """Test template parameter is valid inside its rule and flagged outside."""
        source = 'pair{x}: x "," x\nstart: pair{ITEM} | x\nITEM: "a"\n'
        doc = LarkDocument("file:///tpl.lark", source)
        diagnostics = doc.get_diagnostics()

        assert len(diagnostics) == 1
        assert "No definition found for rule 'x'" in diagnostics[0].message
        assert diagnostics[0].range.start == Position(line=1, character=20)

    def test_b3_syntax_error_coordinates_are_zero_based(self):
        """Test 1-based Lark UnexpectedInput coordinates are normalized to 0-based LSP."""
        source = 'start: "ok"\nbad: @@@\n'
        doc = LarkDocument("file:///syntax.lark", source)
        diagnostics = doc.get_diagnostics()

        assert len(diagnostics) >= 1
        assert diagnostics[0].range.start == Position(line=1, character=5)

    def test_b4_duplicate_tree_aliases_do_not_error_or_pollute_document_symbols(self):
        """Test repeated -> alias labels across rules/alternatives are valid and non-symbols."""
        source = 'start: expr | other\nexpr: "1" -> lit\n    | "2" -> lit\nother: "3" -> lit\n'
        doc = LarkDocument("file:///aliases.lark", source)

        assert doc.get_diagnostics() == []
        symbol_names = [s.name for s in doc.get_document_symbols()]
        assert "lit" not in symbol_names

    def test_b6_startless_subgrammar_and_non_lalr_grammar_have_no_false_errors(self):
        """Test valid imported sub-grammars without start and Earley grammars have 0 errors."""
        sub_doc = LarkDocument("file:///sub.lark", 'ITEM: "hello"\nhelper: ITEM\n')
        assert sub_doc.get_diagnostics() == []

        earley_only = 'start: a "x" | b "x"\na: "y"\nb: "y"\n'
        earley_doc = LarkDocument("file:///earley.lark", earley_only)
        assert earley_doc.get_diagnostics() == []

    def test_override_extend_multiline_regex_and_crlf_backslash(self):
        """Test %extend/%override, multiline /.../x regexes, and CRLF continuations."""
        source = (
            "start: expr \\\r\n"
            "    NUM\r\n"
            'expr: "a"\r\n'
            '%extend expr: "b"\r\n'
            "NUM: /\r\n"
            "  [0-9]+\r\n"
            "/x\r\n"
        )
        doc = LarkDocument("file:///modern.lark", source)

        assert doc.get_diagnostics() == []
        completion_labels = [c.label for c in doc.get_completions(0, 0)]
        assert completion_labels.count("expr") == 1
        assert "%import" in completion_labels

    def test_symbol_lookup_ignores_comments_strings_regexes_and_directives(self):
        """Test get_symbol_at_position returns None on comments, literals, and %directives."""
        source = '// start comment\nstart: "start" /start/\n%ignore WS\nWS: /[ ]+/\n'
        doc = LarkDocument("file:///lexical.lark", source)

        assert doc.get_symbol_at_position(0, 4) is None  # inside // comment
        assert doc.get_symbol_at_position(1, 9) is None  # inside "start"
        assert doc.get_symbol_at_position(1, 17) is None  # inside /start/
        assert doc.get_symbol_at_position(2, 3) is None  # on %ignore
        assert doc.get_symbol_at_position(1, 2) == ("start", 0, 5)

        # Fallback line scanner when a lexical error occurs earlier in the buffer
        broken = LarkDocument(
            "file:///broken.lark",
            '%im\n# hash comment\nstart: "esc\\"str" // trailing\n',
        )
        assert len(broken.get_diagnostics()) > 0
        assert broken.get_symbol_at_position(1, 3) is None  # inside # comment
        assert broken.get_symbol_at_position(2, 7) is None  # on opening quote
        assert broken.get_symbol_at_position(2, 9) is None  # inside escaped string
        assert broken.get_symbol_at_position(2, 22) is None  # inside // comment
        assert broken.get_symbol_at_position(2, 2) == ("start", 0, 5)

    def test_hover_on_template_parameter_and_percent_completion(self):
        """Test hover resolves local template parameter and completion avoids %%import."""
        tpl_doc = LarkDocument(
            "file:///hover_tpl.lark",
            'pair{item}: item "," item\nstart: pair{WORD}\nWORD: /[a-z]+/\n',
        )
        hover = tpl_doc.get_hover_info(0, 13)
        assert hover is not None
        assert "Grammar rule: item" in hover.contents.value

        incomplete_doc = LarkDocument("file:///completion_pct.lark", "%im\n")
        items_after_percent = incomplete_doc.get_completions(0, 3)
        import_item = next(c for c in items_after_percent if c.label == "%import")
        assert import_item.insert_text == "import"

    def test_multiline_rules_with_inline_and_lifted_comments_have_zero_diagnostics(
        self,
    ):
        """Test multiline rules with inline and lifted comments before | do not emit _NL_OR errors."""
        source = (
            '?spec_atom : "(" spec_expr ")" // inline comment before alternative\n'
            "    // lifted comment before |\n"
            "    # hash comment before |\n"
            "    | spec\n\n"
            'spec_expr : ("a"\n'
            "    // comment inside parenthesized alternatives\n"
            '    | "b")\n\n'
            "spec : /#[a-z]+/ spec_expr\n"
        )
        doc = LarkDocument("file:///multiline_comments.lark", source)

        assert doc.get_diagnostics() == []
        # Cursor inside lifted comment returns None
        assert doc.get_symbol_at_position(1, 10) is None
        # Cursor inside /#[a-z]+/ regex returns None, but symbol after /#[a-z]+/ resolves
        assert doc.get_symbol_at_position(9, 9) is None
        assert doc.get_symbol_at_position(9, 18) == ("spec_expr", 17, 26)

    def test_multi_dot_relative_imports_populate_symbol_table_without_parse_error(
        self,
    ):
        """Test ..common imports build AST and symbol table with zero Parse error or cascade errors."""
        source = (
            "%import ..common.WS\n"
            "%import ..common (NUMBER, WORD)\n"
            "start: WORD NUMBER\n"
            "%ignore WS\n"
        )
        doc = LarkDocument("file:///nested/sub/grammar.lark", source)

        messages = [d.message for d in doc.get_diagnostics()]
        assert not any(msg.startswith("Parse error:") for msg in messages)
        assert not any("No definition found" in msg for msg in messages)
        assert "WS" in doc._symbol_table.definitions
        assert "NUMBER" in doc._symbol_table.definitions
        assert "WORD" in doc._symbol_table.definitions

    def test_declared_abstract_lowercase_rules_do_not_crash_grammar_validation(self):
        """Test modular sub-grammars with %declare lowercase rules have zero false diagnostics."""
        source = "%declare _INDENT subrule\nhelper: _INDENT subrule\n"
        doc = LarkDocument("file:///subgrammar.lark", source)

        assert doc.get_diagnostics() == []

        # Also cover %declare start without local body
        declared_start = '%declare start\nhelper: "ok"\n'
        doc_start = LarkDocument("file:///declared_start.lark", declared_start)
        assert doc_start.get_diagnostics() == []

    def test_snapshot_fallback_and_format_range_and_import_completions(self, tmp_path):
        """Test snapshot preservation, format_range edge cases, and import completions."""
        lib = tmp_path / "mylib.lark"
        lib.write_text('TOK: "t"\n', encoding="utf-8")
        main = tmp_path / "main.lark"
        valid_src = "%import .mylib.TOK\nstart: TOK\n"
        main.write_text(valid_src, encoding="utf-8")

        from lark_parser_language_server.workspace import WorkspaceIndex

        idx = WorkspaceIndex(workspace_roots=[tmp_path])
        good_doc = idx.open_document(main.as_uri(), valid_src)

        # Broken edit with no recovered definitions preserves previous valid snapshot
        bad_doc = LarkDocument(main.as_uri(), "@@@\n", workspace_index=idx)
        bad_doc.apply_fallback_snapshot(good_doc)
        assert bad_doc._effective_ast() is good_doc._ast
        assert bad_doc._effective_symbol_table() is good_doc._symbol_table
        bad_doc.apply_fallback_snapshot(None)  # no-op

        # Valid edit clears fallback snapshot
        good_doc.apply_fallback_snapshot(bad_doc)
        assert good_doc._fallback_ast is None

        # Format & format_range on empty document return []
        empty = LarkDocument("file:///empty.lark", "")
        opts = FormattingOptions(
            tab_size=4, insert_spaces=True, insert_final_newline=False
        )
        assert empty.format(opts) == []
        assert empty.format_range(Range(Position(0, 0), Position(0, 0)), opts) == []

        # Unchanged formatted text with insert_final_newline=False returns []
        clean = LarkDocument("file:///clean.lark", 'start : "a"')
        assert clean.format(opts) == []

        # format_range ending at column 0 of next line covers only previous line
        multi = LarkDocument("file:///multi.lark", 'a: "1"\nb: "2"\n')
        edits = multi.format_range(
            Range(Position(0, 0), Position(1, 0)),
            FormattingOptions(tab_size=4, insert_spaces=True),
        )
        assert isinstance(edits, list)

        # Completions inside %import list exclude already-listed symbols
        list_doc = LarkDocument(
            main.as_uri(),
            "%import common (WS, )\n",
            workspace_index=idx,
            validate_runtime=False,
        )
        labels = [c.label for c in list_doc.get_completions(0, 20)]
        assert "NUMBER" in labels
        assert "WS" not in labels

        # Completions with trailing dot resolve module symbols
        dot_doc = LarkDocument(
            main.as_uri(),
            "%import common.\n",
            workspace_index=idx,
            validate_runtime=False,
        )
        dot_labels = [c.label for c in dot_doc.get_completions(0, 15)]
        assert "WS" in dot_labels

        # Hover on import path & aliased imported symbol shows module info
        imp_doc = LarkDocument(
            main.as_uri(),
            "%import .mylib.TOK -> MY_TOK\nstart: MY_TOK\n",
            workspace_index=idx,
        )
        mod_hover = imp_doc.get_hover_info(0, 10)
        assert mod_hover is not None
        assert "mylib" in mod_hover.contents.value
        alias_hover = imp_doc.get_hover_info(0, 24)
        assert alias_hover is not None
        assert "Aliased locally from `TOK`" in alias_hover.contents.value

        # Cursor on non-symbol returns None for hover and go_to_definition
        assert imp_doc.get_hover_info(0, 0) is None
        assert imp_doc.get_definition_location_at(0, 0) is None
        assert imp_doc.get_definition_location_at(0, 16) is not None  # ORIG in alias
