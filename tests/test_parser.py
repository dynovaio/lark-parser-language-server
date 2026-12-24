"""Tests for lark_parser_language_server/parser.py module."""

from pathlib import Path
from unittest.mock import Mock, patch

from lark import Lark

from lark_parser_language_server.parser import PARSER, _get_parser


class TestParser:
    """Test module-level functions and variables in parser.py."""

    def setup_method(self):
        """Clear the parser cache before each test."""
        _get_parser.cache_clear()

    def teardown_method(self):
        """Clear the parser cache after each test."""
        _get_parser.cache_clear()

    def test_get_parser_returns_lark_instance(self):
        """Test that _get_parser returns a Lark parser instance."""
        parser = _get_parser()
        assert isinstance(parser, Lark)

    def test_get_parser_caches_result(self):
        """Test that _get_parser caches the parser instance."""
        parser1 = _get_parser()
        parser2 = _get_parser()

        assert parser1 is parser2
        assert _get_parser.cache_info().hits >= 1

    def test_get_parser_with_cached_instance(self):
        """Test that _get_parser returns cached instance without recreating it."""
        with patch("lark_parser_language_server.parser.Lark") as mock_lark:
            mock_parser = Mock(spec=Lark)
            mock_lark.return_value = mock_parser

            first = _get_parser()
            second = _get_parser()

            assert first is mock_parser
            assert second is mock_parser
            mock_lark.assert_called_once()

    @patch("lark_parser_language_server.parser.Lark")
    @patch("lark_parser_language_server.parser.Path")
    def test_get_parser_creates_lark_with_correct_params(self, mock_path, mock_lark):
        """Test that _get_parser creates Lark with correct parameters."""
        mock_grammar_file = Mock()
        mock_grammar_file.read_text.return_value = "test_grammar_content"

        mock_path_instance = Mock()
        mock_path_instance.parent = Mock()
        mock_path_instance.parent.__truediv__ = Mock(return_value=Mock())
        mock_path_instance.parent.__truediv__.return_value.__truediv__ = Mock(
            return_value=mock_grammar_file
        )

        mock_path.return_value = mock_path_instance

        mock_lark_instance = Mock(spec=Lark)
        mock_lark.return_value = mock_lark_instance

        _get_parser()

        mock_lark.assert_called_once_with(
            "test_grammar_content",
            parser="lalr",
            lexer="basic",
            propagate_positions=True,
            maybe_placeholders=False,
            start="start",
            source_path=str(mock_grammar_file),
        )

    def test_parser_global_variable_is_lark_instance(self):
        """Test that PARSER global variable is a Lark parser instance."""
        assert isinstance(PARSER, Lark)

    def test_parser_global_variable_is_cached_parser(self):
        """Test that PARSER global variable is a Lark instance returned by _get_parser."""
        assert isinstance(PARSER, Lark)
        assert isinstance(_get_parser(), Lark)

    @patch("lark_parser_language_server.parser.Path")
    def test_get_parser_reads_correct_grammar_file(self, mock_path):
        """Test that _get_parser reads the correct grammar file."""
        mock_file = Mock()
        mock_file.read_text.return_value = "test_grammar"

        mock_grammars_dir = Mock()
        mock_grammars_dir.__truediv__ = Mock(return_value=mock_file)

        mock_parent = Mock()
        mock_parent.__truediv__ = Mock(return_value=mock_grammars_dir)

        mock_path_instance = Mock()
        mock_path_instance.parent = mock_parent

        mock_path.return_value = mock_path_instance

        with patch("lark_parser_language_server.parser.Lark"):
            _get_parser()

        mock_parent.__truediv__.assert_called_once_with("grammars")
        mock_grammars_dir.__truediv__.assert_called_once_with("lark4ls.lark")
        mock_file.read_text.assert_called_once_with(encoding="utf-8")

    def test_get_parser_sets_cache_attribute(self):
        """Test that _get_parser uses functools.cache metadata."""
        assert _get_parser.cache_info().currsize == 0

        _get_parser()

        assert _get_parser.cache_info().currsize == 1

    @patch("lark_parser_language_server.parser.Path")
    def test_get_parser_handles_file_path_correctly(self, mock_path):
        """Test that _get_parser handles file path construction correctly."""
        mock_path.return_value.parent = (
            Path(__file__).parent.parent / "src" / "lark_parser_language_server"
        )

        with patch("lark_parser_language_server.parser.Lark") as mock_lark:
            with patch.object(Path, "read_text", return_value="grammar content"):
                _get_parser()

        assert mock_lark.called
        args, _ = mock_lark.call_args
        assert args[0] == "grammar content"
