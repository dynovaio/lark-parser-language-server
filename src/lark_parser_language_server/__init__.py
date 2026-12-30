"""Lark Parser Language Server - A language server for Lark grammars."""

__version__ = "0.9.2"
VERSION = tuple(int(part) for part in __version__.split(".")[:3] if part.isdigit())

__all__ = ["__version__", "VERSION"]
