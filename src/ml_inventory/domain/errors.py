"""Domain and infrastructure exception hierarchy."""


class InventoryError(Exception):
    """Base exception for the inventory control system."""


class ValidationError(InventoryError):
    """Raised when input arguments or domain invariants fail validation."""


class SpreadsheetParseError(ValidationError):
    """Raised when an imported spreadsheet fails header or row format validation."""


class NotFoundError(InventoryError):
    """Raised when a requested entity does not exist."""


class DuplicateError(InventoryError):
    """Raised when creating an entity or reversal that already exists."""


class StateTransitionError(InventoryError):
    """Raised when an invalid or non-monotonic state transition is requested."""


class ReversalError(InventoryError):
    """Raised when a movement cannot be reversed or has already been reversed."""


class BootstrapError(InventoryError):
    """Raised when catalog bootstrap fails verification or structural rules."""


class MigrationError(InventoryError):
    """Raised when SQLite schema migration or pre-upgrade backup fails."""
