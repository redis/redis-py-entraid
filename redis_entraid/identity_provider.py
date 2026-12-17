from dataclasses import dataclass, field
from enum import Enum
import logging
import time
from typing import Optional, Any, List, Tuple, Iterable

import requests
from azure.identity import DefaultAzureCredential
from msal import (
    ConfidentialClientApplication,
    ManagedIdentityClient,
    UserAssignedManagedIdentity,
    SystemAssignedManagedIdentity,
    TokenCache,
)
from redis.auth.err import RequestTokenErr
from redis.auth.idp import IdentityProviderInterface
from redis.auth.token import TokenInterface, JWToken

logger = logging.getLogger(__name__)


class ManagedIdentityType(Enum):
    USER_ASSIGNED = UserAssignedManagedIdentity
    SYSTEM_ASSIGNED = SystemAssignedManagedIdentity


class ManagedIdentityIdType(Enum):
    CLIENT_ID = "client_id"
    OBJECT_ID = "object_id"
    RESOURCE_ID = "resource_id"


@dataclass
class ManagedIdentityProviderConfig:
    identity_type: ManagedIdentityType
    resource: str
    id_type: Optional[ManagedIdentityIdType] = None
    id_value: Optional[str] = ''
    kwargs: Optional[dict] = field(default_factory=dict)
    timeout: Optional[float] = None


@dataclass
class ServicePrincipalIdentityProviderConfig:
    client_credential: Any
    client_id: str
    scopes: Optional[List[str]] = None
    timeout: Optional[float] = None
    tenant_id: Optional[str] = None
    token_kwargs: Optional[dict] = field(default_factory=dict)
    app_kwargs: Optional[dict] = field(default_factory=dict)


@dataclass
class DefaultAzureCredentialIdentityProviderConfig:
    scopes: Iterable[str]
    additional_tenant_id: Optional[str] = None
    authority: Optional[str] = None
    token_kwargs: Optional[dict] = field(default_factory=dict)
    app_kwargs: Optional[dict] = field(default_factory=dict)


class _TimeoutSession(requests.Session):
    """
    A requests session that applies a default timeout to each request.
    MSAL does not give a timeout to the requests of the managed identity client.
    """
    def __init__(self, timeout: Optional[float]):
        super().__init__()
        self._timeout = timeout

    def request(self, *args, **kwargs):
        kwargs.setdefault("timeout", self._timeout)
        return super().request(*args, **kwargs)


class ManagedIdentityProvider(IdentityProviderInterface):
    """
    Identity Provider implementation for Azure Managed Identity auth type.
    """
    def __init__(
            self,
            app: ManagedIdentityClient,
            resource: str,
            **kwargs
    ):
        """
        :param kwargs: See: :class:`ManagedIdentityClient` for additional configuration.
        """
        self._app = app
        self._resource = resource
        self._kwargs = kwargs

    def request_token(self, force_refresh=False) -> TokenInterface:
        """
        Request token from identity provider. Force refresh isn't supported for this provider type.
        """
        try:
            response = self._app.acquire_token_for_client(resource=self._resource, **self._kwargs)

            if "error" in response:
                raise RequestTokenErr(response["error_description"])
        except Exception as e:
            raise RequestTokenErr(e)

        return JWToken(response["access_token"])


class ServicePrincipalProvider(IdentityProviderInterface):
    """
    Identity Provider implementation for Azure Service Principal auth type.
    """
    def __init__(
            self,
            app: ConfidentialClientApplication,
            scopes: Optional[List[str]] = None,
            **kwargs
    ):
        """
        :param kwargs: See: :class:`ConfidentialClientApplication` for additional configuration.
        """
        self._app = app
        self._scopes = scopes
        self._kwargs = kwargs

    def request_token(self, force_refresh=False) -> TokenInterface:
        """
        Request token from identity provider.

        A forced refresh keeps the cached tokens until a new token arrives.
        If the forced request fails, the cached tokens that are still valid
        are restored, so the next request that is not forced gets them
        without a call to the identity provider.
        If the restore fails, the failure is logged and the original
        error is raised.
        """
        if not force_refresh:
            return self._acquire_token()

        # MSAL serves the cached token as long as it is valid, so a forced
        # refresh must remove it. Keep a copy to restore on failure.
        cached_tokens = self._search_client_access_tokens()
        self._app.remove_tokens_for_client()
        try:
            return self._acquire_token()
        except RequestTokenErr:
            try:
                self._restore_access_tokens(cached_tokens)
            except Exception:
                # The token manager retries only on RequestTokenErr, so a
                # failed restore must not replace it.
                logger.warning(
                    "Failed to restore the cached tokens after a failed forced refresh",
                    exc_info=True,
                )
            raise

    def _acquire_token(self) -> TokenInterface:
        try:
            response = self._app.acquire_token_for_client(scopes=self._scopes, **self._kwargs)

            if "error" in response:
                raise RequestTokenErr(response["error_description"])
        except Exception as e:
            raise RequestTokenErr(e)

        return JWToken(response["access_token"])

    def _search_client_access_tokens(self) -> List[dict]:
        # The same query as ConfidentialClientApplication.remove_tokens_for_client,
        # without the environment, so it also matches the authority aliases.
        return list(self._app.token_cache.search(
            TokenCache.CredentialType.ACCESS_TOKEN,
            query={"client_id": self._app.client_id, "home_account_id": None},
        ))

    def _restore_access_tokens(self, access_tokens: List[dict]) -> None:
        # A token that a concurrent request got in the meantime is newer.
        if self._search_client_access_tokens():
            return

        now = time.time()
        for access_token in access_tokens:
            if int(access_token["expires_on"]) > now:
                self._app.token_cache.modify(
                    TokenCache.CredentialType.ACCESS_TOKEN, access_token, access_token
                )


class DefaultAzureCredentialProvider(IdentityProviderInterface):
    """
    Identity Provider implementation for Default Azure Credential flow.
    """

    def __init__(
            self,
            app: DefaultAzureCredential,
            scopes: Tuple[str],
            additional_tenant_id: Optional[str] = None,
            **kwargs
    ):
        self._app = app
        self._scopes = scopes
        self._additional_tenant_id = additional_tenant_id
        self._kwargs = kwargs

    def request_token(self, force_refresh=False) -> TokenInterface:
        try:
            response = self._app.get_token(*self._scopes, tenant_id=self._additional_tenant_id, **self._kwargs)
        except Exception as e:
            raise RequestTokenErr(e)

        return JWToken(response.token)


def _create_provider_from_managed_identity(config: ManagedIdentityProviderConfig) -> ManagedIdentityProvider:
    """
    Create a Managed identity provider following Managed Identity auth flow.

    :param config: Config for managed assigned identity provider
    See: :class:`ManagedIdentityClient` acquire_token_for_client method.

    :return: :class:`ManagedIdentityProvider`
    """
    if config.identity_type == ManagedIdentityType.USER_ASSIGNED:
        if config.id_type is None or config.id_value == '':
            raise ValueError("Id_type and id_value are required for User Assigned identity auth")

        kwargs = {
            config.id_type.value: config.id_value
        }

        managed_identity = config.identity_type.value(**kwargs)
    else:
        managed_identity = config.identity_type.value()

    app = ManagedIdentityClient(managed_identity, http_client=_TimeoutSession(config.timeout))
    return ManagedIdentityProvider(app, config.resource, **config.kwargs)


def _create_provider_from_service_principal(config: ServicePrincipalIdentityProviderConfig) -> ServicePrincipalProvider:
    """
    Create a Service Principal identity provider following Service Principal auth flow.

    :param config: Config for service principal identity provider

    :return: :class:`ServicePrincipalProvider`
    See: :class:`ConfidentialClientApplication`.
    """

    if config.scopes is None:
        scopes = ["https://redis.azure.com/.default"]
    else:
        scopes = config.scopes

    authority = f"https://login.microsoftonline.com/{config.tenant_id}" \
        if config.tenant_id is not None else "https://login.microsoftonline.com/common"

    app = ConfidentialClientApplication(
        client_id=config.client_id,
        client_credential=config.client_credential,
        timeout=config.timeout,
        authority=authority,
        **config.app_kwargs
    )
    return ServicePrincipalProvider(app, scopes, **config.token_kwargs)


def _create_provider_from_default_azure_credential(
        config: DefaultAzureCredentialIdentityProviderConfig
) -> DefaultAzureCredentialProvider:
    """
    Create a Default Azure Credential identity provider following Default Azure Credential flow.

    :param config: Config for default Azure Credential identity provider
    :return: :class:`DefaultAzureCredentialProvider`
    See: :class:`DefaultAzureCredential`.
    """

    app = DefaultAzureCredential(
        authority=config.authority,
        **config.app_kwargs
    )

    return DefaultAzureCredentialProvider(app, config.scopes, config.additional_tenant_id, **config.token_kwargs)
