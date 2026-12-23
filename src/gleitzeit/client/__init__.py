"""
Gleitzeit Python Client SDK with modular architecture.

The client provides a modular mixin-based architecture for interacting
with the Gleitzeit API, supporting authentication, workflow management,
task operations, and system monitoring.
"""

from .client import GleitzeitClient
from ..core.api_token import find_token  # the read-only token lookup (docs/authentication.md)
from .mixins import (
    AuthenticationError,
    AuthorizationError,
    OutcomeUnknownError,
    WorkflowResponse,
    WorkflowStatus,
    TaskStatus,
    SystemHealth,
    WorkerStatus
)

__all__ = [
    # Main client
    'GleitzeitClient',

    # The read-only lookup of the API token: (token, source)
    'find_token',

    # Exceptions
    'AuthenticationError',
    'AuthorizationError',
    'OutcomeUnknownError',

    # Data classes
    'WorkflowResponse',
    'WorkflowStatus',
    'TaskStatus',
    'SystemHealth',
    'WorkerStatus',
]

# Version
from .. import __version__  # noqa: E402 (the package version)