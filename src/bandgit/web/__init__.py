"""Built-in web comparison UI & local JSON API (also powers the macOS GarageBand HUD)."""

from .server import create_server, serve_web

__all__ = ["create_server", "serve_web"]
