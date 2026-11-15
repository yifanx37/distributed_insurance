"""Exceptions raised by the platform.

These play the role of Solidity's ``require(..., "message")`` reverts: when one
is raised, the operation is rejected and no state has been changed.
"""


class PlatformError(Exception):
    """Base class for every rejected operation."""


class PhaseError(PlatformError):
    """The operation is not allowed in the platform's current phase."""


class PermissionDenied(PlatformError):
    """The caller is not allowed to perform this operation."""


class InsufficientFunds(PlatformError):
    """A balance or allowance is too small for the requested transfer."""


class ValidationError(PlatformError):
    """An argument is invalid (unknown token, duplicate username, ...)."""
