"""
Authentication for the Gleitzeit client: the API token.

The token is taken from (first match): the `api_key` argument,
$GLEITZEIT_API_TOKEN, `auth.token` in gleitzeit.yaml, or the token file
~/.gleitzeit/api_token that `gleitzeit serve` creates - so on the machine running
Gleitzeit nothing has to be passed.
"""

import logging

logger = logging.getLogger(__name__)


class AuthenticationError(Exception):
    """The API rejected the token (401)."""
    pass


class AuthorizationError(Exception):
    """Authorization failed (403)."""
    pass


class AuthMixin:
    """Sends the API token with every request (X-API-Key)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.api_key = kwargs.get('api_key') or self._find_token()

    @staticmethod
    def _find_token():
        try:
            from ...core.api_token import find_token
            token, source = find_token()
            if token:
                logger.debug(f"Using API token from {source}")
            return token
        except Exception as e:  # never fail construction because of the lookup
            logger.debug(f"No API token found: {e}")
            return None

    def _auth_headers(self):
        return {"X-API-Key": self.api_key} if self.api_key else {}
