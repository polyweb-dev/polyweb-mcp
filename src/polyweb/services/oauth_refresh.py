"""Coalesced refresh of vault OAuth grants before execution loads their tokens.

``CredentialService`` only decides that a grant's access token is due; this
module owns the refresh itself, so the credential seam never imports the
vault OAuth services (which import it).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from uuid import UUID

import httpx

from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore
from polyweb.infrastructure.singleflight import SingleFlightCoalescer
from polyweb.models.projects import DEFAULT_INSTALLATION_ACCOUNT_ID, CredentialInstanceRead
from polyweb.persistence.storage import SQLiteRepository
from polyweb.persistence.transactions import DEFAULT_WRITE_ATTEMPTS
from polyweb.services.control_errors import (
    ControlStorageUnavailable,
    ResourceConflict,
    ResourceNotFound,
    UpstreamUnavailable,
)
from polyweb.services.credential_oauth import OAuthTarget
from polyweb.services.credentials import CredentialStorageUnavailable
from polyweb.services.vault_keys import VaultOAuthService

logger = logging.getLogger(__name__)

#: One in-flight OAuth refresh per credential, shared by concurrent balance polls.
_OAUTH_REFRESHES = SingleFlightCoalescer()


class VaultOAuthRefresher:
    """Refresh one vault OAuth grant outside any read session.

    Concurrent polls of one credential share a single refresh: Parallel rotates
    single-use refresh tokens, so a second refresh with the old token would be
    rejected and mark a healthy grant ``refresh_failed``. The leader re-checks
    that the token is still due, so a poll arriving just after another refresh
    finished does not refresh again. ``refresh`` owns its write transactions and
    records a vendor rejection on the grant itself.
    """

    def __init__(
        self,
        repository: SQLiteRepository,
        secret_store: EncryptedDbSecretStore,
        *,
        account_id: UUID = DEFAULT_INSTALLATION_ACCOUNT_ID,
        http_client: httpx.AsyncClient | None = None,
        clock: Callable[[], datetime] | None = None,
        max_write_attempts: int = DEFAULT_WRITE_ATTEMPTS,
    ) -> None:
        self._repository = repository
        self._secret_store = secret_store
        self._account_id = account_id
        self._http_client = http_client
        self._clock = clock
        self._max_write_attempts = max_write_attempts

    async def __call__(
        self,
        credential: CredentialInstanceRead,
        owner_id: UUID,
        still_due: Callable[[], Awaitable[bool]],
    ) -> None:
        service = VaultOAuthService(
            self._repository,
            self._secret_store,
            owner_id,
            account_id=self._account_id,
            http_client=self._http_client,
            clock=self._clock,
            max_write_attempts=self._max_write_attempts,
        )

        async def refresh_if_due() -> None:
            if await still_due():
                await service.refresh(OAuthTarget(), credential.id)

        try:
            await _OAUTH_REFRESHES.do(str(credential.id), refresh_if_due)
        except ControlStorageUnavailable as error:
            raise CredentialStorageUnavailable("the credential store is unavailable") from error
        except (UpstreamUnavailable, ResourceNotFound, ResourceConflict) as error:
            # The current access token still serves while it is valid.
            logger.warning(
                "OAuth token refresh failed for credential %s: %s",
                credential.id,
                type(error).__name__,
            )
