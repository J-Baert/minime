"""Domain exceptions for minime; the CLI maps them to exit codes."""

from __future__ import annotations


class MinimeError(ValueError):
    """Base class for every failure minime raises on purpose."""


class PathGuardError(MinimeError):
    """A write target resolved to a location outside minime's data folder."""


class ConfigError(MinimeError):
    """The config file is missing, unreadable or does not match the schema."""


class InitError(MinimeError):
    """The data folder cannot be created at the requested location."""
