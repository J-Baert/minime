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


class SourceError(MinimeError):
    """A source folder cannot be added, found or removed."""


class ManifestError(MinimeError):
    """The ingest manifest in ``state/`` is unreadable or does not match its schema."""


class ExternalServiceError(MinimeError):
    """An external service is switched on but cannot be used as configured."""


class QmdError(MinimeError):
    """qmd is missing, failed, or its search daemon is unreachable."""


class InvalidReferenceError(MinimeError):
    """A document reference, search query or identifier is malformed."""


class DocumentNotFoundError(MinimeError, LookupError):
    """No document, note or skill exists under the given reference."""


class ModelDownloadError(MinimeError):
    """Downloading the search models failed or stalled."""

    def __init__(self, message: str, *, is_certificate_problem: bool = False) -> None:
        """Record the message and whether TLS inspection is the likely cause.

        Args:
            message: What went wrong.
            is_certificate_problem: Whether a stall or certificate error points at
                a TLS-inspecting proxy.
        """
        super().__init__(message)
        self.is_certificate_problem = is_certificate_problem


class StoreError(MinimeError):
    """The git store is missing, or a git command in it failed."""


class NoChangeError(StoreError):
    """A requested change would leave the store exactly as it is."""


class ChangeNotFoundError(StoreError, LookupError):
    """No commit in the store carries the given change id."""


class RevertConflictError(StoreError):
    """A change cannot be reverted because later changes touched the same content."""
