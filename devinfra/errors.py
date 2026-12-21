"""Shared exceptions for dev-infra."""


class DevError(Exception):
    """User-facing error; the CLI prints it without a traceback."""
