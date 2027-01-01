from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, Optional, cast

from sonilo.types import AccountServices

if TYPE_CHECKING:
    from sonilo._async_client import AsyncSonilo
    from sonilo._client import Sonilo


class Account:
    def __init__(self, client: "Sonilo") -> None:
        self._client = client

    def services(self) -> AccountServices:
        """Plan limits, available services and — for self-serve accounts —
        free calls per service under `trial`. Those are not offered at the
        moment, so `remaining` is normally 0; the call is then paid from the
        balance, so do not skip it for that reason. Still a plain
        dict at runtime; AccountServices is a typing aid, not a model."""
        return cast(AccountServices, self._client._get_json("/v1/account/services"))

    def usage(self, *, days: Optional[int] = None) -> Dict[str, Any]:
        params = {"days": days} if days is not None else None
        return self._client._get_json("/v1/account/usage", params=params)


class AsyncAccount:
    def __init__(self, client: "AsyncSonilo") -> None:
        self._client = client

    async def services(self) -> AccountServices:
        """Async variant of Account.services()."""
        return cast(
            AccountServices, await self._client._get_json("/v1/account/services")
        )

    async def usage(self, *, days: Optional[int] = None) -> Dict[str, Any]:
        params = {"days": days} if days is not None else None
        return await self._client._get_json("/v1/account/usage", params=params)
