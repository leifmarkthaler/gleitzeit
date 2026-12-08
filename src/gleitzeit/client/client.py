"""
Modular Gleitzeit Python Client SDK.

This is the main client class that combines all mixins to provide
the complete Gleitzeit client functionality.
"""

import logging
from typing import Optional, Dict, Any

from .base import BaseClient
from .mixins import (
    AuthMixin,
    RetryMixin,
    WorkflowMixin,
    TaskMixin,
    MonitoringMixin,
    WebSocketMixin
)

logger = logging.getLogger(__name__)


class GleitzeitClient(
    AuthMixin,
    RetryMixin,
    WorkflowMixin,
    TaskMixin,
    MonitoringMixin,
    WebSocketMixin,
    BaseClient
):
    """
    Complete Gleitzeit client with modular mixin architecture.

    This client combines all functionality through mixins:
    - AuthMixin: the API token
    - RetryMixin: Retry logic and error handling
    - WorkflowMixin: Workflow operations
    - TaskMixin: Task operations
    - MonitoringMixin: System monitoring and health checks
    - BaseClient: Core HTTP functionality

    Example usage:
        ```python
        async with GleitzeitClient() as client:
            response = await client.submit_workflow({"name": "example", "tasks": [...]})
            status = await client.wait_for_workflow(response.workflow_id)
        ```

    Authentication: the API token is sent with every request. It is found
    automatically on the machine running Gleitzeit (see AuthMixin); pass
    `api_key=` to connect to another machine.

    All operations include:
    - Automatic retry with exponential backoff (network errors, 5xx)
    - Connection pooling
    """

    def __init__(
        self,
        api_url: Optional[str] = None,
        api_key: Optional[str] = None,
        pool_size: int = 5,
        timeout: int = 30,
        retry_config: Optional[Dict[str, Any]] = None,
    ):
        """
        Initialize Gleitzeit client with all mixin functionality.

        Args:
            api_url: Base URL of the Gleitzeit API (default: GLEITZEIT_API_URL, else http://localhost:8000)
            api_key: The API token (default: $GLEITZEIT_API_TOKEN, gleitzeit.yaml
                     or ~/.gleitzeit/api_token)
            pool_size: Size of the connection pool
            timeout: Default request timeout in seconds
            retry_config: Custom retry configuration
        """
        super().__init__(
            api_url=api_url,
            api_key=api_key,
            pool_size=pool_size,
            timeout=timeout,
            retry_config=retry_config
        )
        logger.info(f"Initialized Gleitzeit client for {self.api_url}")

    async def initialize(self):
        """Alias for connect() for backward compatibility."""
        await self.connect()

    async def shutdown(self):
        """Alias for close() for backward compatibility."""
        await self.close()

    def __repr__(self) -> str:
        return (f"<GleitzeitClient(api_url='{self.api_url}', "
                f"token={'set' if self.api_key else 'missing'}, pool_size={self.pool_size})>")


# Backward compatibility - export the new modular client as the main client
__all__ = ['GleitzeitClient']