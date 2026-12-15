"""Servidor MCP com dados macroeconômicos oficiais do Brasil."""

from importlib.metadata import PackageNotFoundError, version

try:
    # A versão vem só do pyproject.toml, para o servidor nunca anunciar uma versão diferente da publicada.
    __version__ = version("mcp-brasil-macro")
except PackageNotFoundError:  # pragma: no cover - rodando a partir do código-fonte sem instalar
    __version__ = "0.0.0"
