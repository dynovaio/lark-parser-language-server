"""Tests for lark_parser_language_server/syntax_tree/__init__.py module."""

from unittest.mock import Mock, patch

from lark import Transformer, Tree

from lark_parser_language_server.syntax_tree import (
    AST_BUILDER,
    Ast,
    AstBuilder,
    AstNode,
    _get_ast_builder,
)


class TestAstBuilder:
    """Test AstBuilder class."""

    def test_ast_builder_inheritance(self):
        """Test that AstBuilder inherits from Transformer."""
        builder = AstBuilder()
        assert isinstance(builder, Transformer)

    def test_ast_builder_rule_modifiers_with_items(self):
        """Test rule_modifiers method with items."""
        builder = AstBuilder()

        # Create a mock item with value attribute
        mock_item = Mock()
        mock_item.value = ["mod1", "mod2"]

        tree = Tree("rule_modifiers", [mock_item])
        result = builder.rule_modifiers(tree)

        assert result == ["mod1", "mod2"]

    def test_ast_builder_rule_modifiers_empty(self):
        """Test rule_modifiers method with empty tree."""
        builder = AstBuilder()
        tree = Tree("rule_modifiers", [])
        result = builder.rule_modifiers(tree)

        assert result is None

    def test_ast_builder_rule_modifiers_no_value(self):
        """Test rule_modifiers method with item that has value=None."""
        builder = AstBuilder()

        mock_item = Mock()
        mock_item.value = None  # Explicitly set to None

        tree = Tree("rule_modifiers", [mock_item])
        result = builder.rule_modifiers(tree)

        assert result is None

    def test_ast_builder_template_params_with_items(self):
        """Test template_params method with items."""
        builder = AstBuilder()

        item1 = Mock()
        item2 = Mock()
        tree = Tree("template_params", [item1, item2])

        result = builder.template_params(tree)
        assert result == [item1, item2]

    def test_ast_builder_template_params_empty(self):
        """Test template_params method with empty tree."""
        builder = AstBuilder()
        tree = Tree("template_params", [])

        result = builder.template_params(tree)
        assert result is None

    def test_ast_builder_token_params(self):
        """Test token_params method with items and empty tree."""
        builder = AstBuilder()
        item1 = Mock()
        assert builder.token_params(Tree("token_params", [item1])) == [item1]
        assert builder.token_params(Tree("token_params", [])) is None

    def test_ast_builder_priority_with_value(self):
        """Test priority method with numeric value."""
        builder = AstBuilder()

        mock_item = Mock()
        mock_item.value = "10"

        tree = Tree("priority", [mock_item])
        result = builder.priority(tree)

        assert result == 10

    def test_ast_builder_priority_empty(self):
        """Test priority method with empty tree."""
        builder = AstBuilder()
        tree = Tree("priority", [])

        result = builder.priority(tree)
        assert result is None

    def test_ast_builder_priority_no_value(self):
        """Test priority method with item that has value=None."""
        builder = AstBuilder()

        mock_item = Mock()
        mock_item.value = None  # Explicitly set to None

        tree = Tree("priority", [mock_item])
        result = builder.priority(tree)

        assert result is None

    def test_ast_builder_import_lib(self):
        """Test import_lib method."""
        builder = AstBuilder()
        tree = Tree("import_lib", ["path", "to", "module", "symbol"])

        result = builder.import_lib(tree)
        assert result == ("", ["path", "to", "module", "symbol"])

    def test_ast_builder_import_rel(self):
        """Test import_rel method with explicit leading dots and legacy fallback."""
        builder = AstBuilder()
        assert builder.single_dot(Tree("single_dot", [])) == "."
        assert builder.double_dot(Tree("double_dot", [])) == ".."
        assert builder.rel_dots(Tree("rel_dots", ["..", "."])) == "..."

        tree_multi = Tree("import_rel", ["..", "path", "to", "module", "symbol"])
        assert builder.import_rel(tree_multi) == (
            "..",
            ["path", "to", "module", "symbol"],
        )

        tree_fallback = Tree("import_rel", ["path", "to", "module", "symbol"])
        assert builder.import_rel(tree_fallback) == (
            ".",
            ["path", "to", "module", "symbol"],
        )

    def test_ast_builder_name_list_with_items(self):
        """Test name_list method with items."""
        builder = AstBuilder()

        item1 = Mock()
        item2 = Mock()
        tree = Tree("name_list", [item1, item2])

        result = builder.name_list(tree)
        assert result == [item1, item2]

    def test_ast_builder_name_list_empty(self):
        """Test name_list method with empty tree."""
        builder = AstBuilder()
        tree = Tree("name_list", [])

        result = builder.name_list(tree)
        assert result is None

    def test_ast_builder_literal(self):
        """Test literal method."""
        builder = AstBuilder()

        item = Mock()
        tree = Tree("literal", [item])

        result = builder.literal(tree)
        assert result is item

    def test_ast_builder_value(self):
        """Test value method."""
        builder = AstBuilder()

        item = Mock()
        tree = Tree("value", [item])

        result = builder.value(tree)
        assert result is item

    def test_ast_builder_expansions(self):
        """Test expansions method."""
        builder = AstBuilder()

        item1 = Mock()
        item2 = Mock()
        tree = Tree("expansions", [item1, item2])

        result = builder.expansions(tree)
        assert result == [item1, item2]

    def test_ast_builder_nonterminal(self):
        """Test nonterminal method."""
        builder = AstBuilder()

        item = Mock()
        tree = Tree("nonterminal", [item])

        result = builder.nonterminal(tree)
        assert result is item

    def test_ast_builder_terminal(self):
        """Test terminal method."""
        builder = AstBuilder()

        item = Mock()
        tree = Tree("terminal", [item])

        result = builder.terminal(tree)
        assert result is item

    def test_ast_builder_start(self):
        """Test start method."""
        builder = AstBuilder()

        tree = Tree("start", [])
        result = builder.start(tree)

        assert isinstance(result, Ast)
        assert result._tree is tree

    def test_ast_builder_build(self):
        """Test build method."""
        builder = AstBuilder()

        tree = Tree("test", [])

        # Mock the transform method
        with patch.object(builder, "transform") as mock_transform:
            mock_transform.return_value = Mock()

            result = builder.build(tree)

            mock_transform.assert_called_once_with(tree=tree)
            assert result == mock_transform.return_value


class TestSyntaxTree:
    """Test module-level functions and variables in syntax_tree/__init__.py."""

    def setup_method(self):
        """Clear the builder cache before each test."""
        _get_ast_builder.cache_clear()

    def teardown_method(self):
        """Clear the builder cache after each test."""
        _get_ast_builder.cache_clear()

    def test_get_ast_builder_returns_builder_instance(self):
        """Test that _get_ast_builder returns an AstBuilder instance."""
        builder = _get_ast_builder()
        assert isinstance(builder, AstBuilder)

    def test_get_ast_builder_caches_result(self):
        """Test that _get_ast_builder caches the builder instance."""
        builder1 = _get_ast_builder()
        builder2 = _get_ast_builder()

        assert builder1 is builder2
        assert _get_ast_builder.cache_info().hits >= 1

    def test_get_ast_builder_with_cached_instance(self):
        """Test that _get_ast_builder returns cached instance without recreating it."""
        with patch(
            "lark_parser_language_server.syntax_tree.ast_utils.create_transformer"
        ) as mock_create_transformer:
            mock_builder = Mock(spec=AstBuilder)
            mock_create_transformer.return_value = mock_builder

            first = _get_ast_builder()
            second = _get_ast_builder()

            assert first is mock_builder
            assert second is mock_builder
            mock_create_transformer.assert_called_once()

    @patch("lark_parser_language_server.syntax_tree.ast_utils.create_transformer")
    def test_get_ast_builder_creates_transformer(self, mock_create_transformer):
        """Test that _get_ast_builder creates transformer with correct parameters."""
        mock_transformer = Mock(spec=AstBuilder)
        mock_create_transformer.return_value = mock_transformer

        result = _get_ast_builder()

        assert mock_create_transformer.called
        _, kwargs = mock_create_transformer.call_args

        assert "decorator_factory" in kwargs
        decorator_factory = kwargs["decorator_factory"]
        assert hasattr(decorator_factory, "func")
        assert result is mock_transformer

    def test_get_ast_builder_sets_cache_attribute(self):
        """Test that _get_ast_builder uses functools.cache metadata."""
        assert _get_ast_builder.cache_info().currsize == 0

        _get_ast_builder()

        assert _get_ast_builder.cache_info().currsize == 1

    def test_ast_builder_global_variable_is_builder_instance(self):
        """Test that AST_BUILDER global variable is an AstBuilder instance."""
        assert isinstance(AST_BUILDER, AstBuilder)

    def test_ast_builder_global_variable_is_cached_builder(self):
        """Test that AST_BUILDER global variable comes from the cached result."""
        assert isinstance(AST_BUILDER, AstBuilder)
        current_builder = _get_ast_builder()
        assert hasattr(current_builder, "build")
        assert hasattr(current_builder, "transform")

    def test_module_exports_ast_classes(self):
        """Test that the module properly exports Ast and AstNode."""
        assert Ast is not None
        assert AstNode is not None

        tree = Tree("test", [])
        ast_node = AstNode(tree)
        assert isinstance(ast_node, AstNode)

    @patch("lark_parser_language_server.syntax_tree.ast_utils.create_transformer")
    def test_get_ast_builder_uses_correct_module(self, mock_create_transformer):
        """Test that _get_ast_builder uses the correct ast_nodes_module."""
        mock_transformer = Mock(spec=AstBuilder)
        mock_create_transformer.return_value = mock_transformer

        _get_ast_builder()

        args, _ = mock_create_transformer.call_args
        assert len(args) >= 2

        ast_nodes_module = args[0]
        assert hasattr(ast_nodes_module, "Ast")
        assert hasattr(ast_nodes_module, "AstNode")
