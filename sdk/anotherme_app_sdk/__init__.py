"""Convenience SDK for AnotherMe applications.

Applications own their domain data and speak HTTP/MCP to Core; this package only wraps that
contract. It never imports Core and never reads provider credentials.
"""

from .app import create_app
from .config import Config, ConfigError
from .core_client import CoreClient, CoreError
from .db import AppDatabase, Migration, MigrationError, load_migrations
from .mcp import create_mcp, dump_json, mount_mcp, tool, validate_model
from .ui import ui_config_router

__all__ = [
    "AppDatabase",
    "Config",
    "ConfigError",
    "CoreClient",
    "CoreError",
    "Migration",
    "MigrationError",
    "create_app",
    "create_mcp",
    "dump_json",
    "load_migrations",
    "mount_mcp",
    "tool",
    "ui_config_router",
    "validate_model",
]
