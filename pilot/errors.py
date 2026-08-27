"""Domain errors shared by the HTTP API, CLI, and worker."""


class PilotError(Exception):
    """Base class for expected application errors."""


class ValidationError(PilotError):
    """Input is syntactically valid but violates a domain rule."""


class NotFoundError(PilotError):
    """Requested entity does not exist."""


class ConflictError(PilotError):
    """Request conflicts with existing state or an idempotency record."""


class ConfigurationError(PilotError):
    """Runtime configuration is missing or invalid."""
