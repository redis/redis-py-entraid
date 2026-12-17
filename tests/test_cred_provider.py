import asyncio
import os
import subprocess
import sys
from time import sleep

import pytest
from redis.auth.token import TokenInterface
from redis.auth.token_manager import DEFAULT_REQUEST_TIMEOUT_IN_MS, RetryPolicy, TokenManagerConfig

from redis_entraid.cred_provider import EntraIdCredentialsProvider, create_from_default_azure_credential, \
    create_from_managed_identity, create_from_service_principal
from redis_entraid.identity_provider import ManagedIdentityType, _TimeoutSession
from tests.conftest import AuthType


class TestEntraIdCredentialsProvider:
    @pytest.mark.parametrize(
        "credential_provider",
        [
            {
                "idp_kwargs": {"auth_type": AuthType.SERVICE_PRINCIPAL},
            },
        ],
        ids=["Service principal"],
        indirect=True,
    )
    def test_get_credentials(self, credential_provider: EntraIdCredentialsProvider):
        credentials = credential_provider.get_credentials()
        assert len(credentials) == 2


    @pytest.mark.parametrize(
        "credential_provider",
        [
            {
                "idp_kwargs": {"auth_type": AuthType.MANAGED_IDENTITY},
            },
            {
                "idp_kwargs": {
                    "auth_type": AuthType.MANAGED_IDENTITY,
                    "identity_type": ManagedIdentityType.USER_ASSIGNED
                },
            }
        ],
        ids=["Managed Identity (System-assigned)", "Managed Identity (User-assigned)"],
        indirect=True,
    )
    @pytest.mark.managed_identity
    def test_get_credentials_managed_identity(self, credential_provider: EntraIdCredentialsProvider):
        credentials = credential_provider.get_credentials()
        assert len(credentials) == 2

    @pytest.mark.parametrize(
        "credential_provider",
        [
            {
                "idp_kwargs": {"auth_type": AuthType.DEFAULT_AZURE_CREDENTIAL},
            },
        ],
        ids=["Default Azure Credentials (via EnvironmentCredential)"],
        indirect=True,
    )
    def test_get_credentials_default_azure_credential_env(self, credential_provider: EntraIdCredentialsProvider):
        credentials = credential_provider.get_credentials()
        assert len(credentials) == 2

    @pytest.mark.parametrize(
        "credential_provider",
        [
            {
                "idp_kwargs": {"auth_type": AuthType.DEFAULT_AZURE_CREDENTIAL},
            },
        ],
        ids=["Default Azure Credentials (via ManagedIdentityCredential)"],
        indirect=True,
    )
    @pytest.mark.managed_identity
    def test_get_credentials_default_azure_credential_managed(self, credential_provider: EntraIdCredentialsProvider):
        credentials = credential_provider.get_credentials()
        assert len(credentials) == 2


    @pytest.mark.parametrize(
        "credential_provider",
        [
            {
                "cred_provider_kwargs": {"block_for_initial": False},
                "idp_kwargs": {"auth_type": AuthType.SERVICE_PRINCIPAL},
            },
        ],
        ids=["Service principal"],
        indirect=True,
    )
    @pytest.mark.asyncio
    async def test_get_credentials_async(self, credential_provider: EntraIdCredentialsProvider):
        credentials = await credential_provider.get_credentials_async()
        assert len(credentials) == 2


    @pytest.mark.parametrize(
        "credential_provider",
        [
            {
                "cred_provider_kwargs": {"block_for_initial": True},
                "idp_kwargs": {"auth_type": AuthType.MANAGED_IDENTITY},
            },
            {
                "idp_kwargs": {
                    "auth_type": AuthType.MANAGED_IDENTITY,
                    "identity_type": ManagedIdentityType.USER_ASSIGNED
                },
            }
        ],
        ids=["Managed Identity (System-assigned)", "Managed Identity (User-assigned)"],
        indirect=True,
    )
    @pytest.mark.asyncio
    @pytest.mark.managed_identity
    async def test_get_credentials_async_managed_identity(self, credential_provider: EntraIdCredentialsProvider):
        credentials = await credential_provider.get_credentials_async()
        assert len(credentials) == 2


    @pytest.mark.parametrize(
        "credential_provider",
        [
            {
                "cred_provider_kwargs": {"expiration_refresh_ratio": 0.00002},
            }
        ],
        indirect=True,
    )
    def test_get_credentials_executes_on_next(self, credential_provider: EntraIdCredentialsProvider):
        tokens = []

        def on_next(token: TokenInterface):
            nonlocal tokens
            tokens.append(token)

        credential_provider.on_next(on_next)

        # Run token manager
        credential_provider.get_credentials()
        sleep(1)

        assert len(tokens) > 0

    @pytest.mark.parametrize(
        "credential_provider",
        [
            {
                "cred_provider_kwargs": {"expiration_refresh_ratio": 0.00004},
            }
        ],
        indirect=True,
    )
    @pytest.mark.asyncio
    async def test_get_credentials_async_executes_on_next(self, credential_provider: EntraIdCredentialsProvider):
        tokens = []

        def on_next(token: TokenInterface):
            nonlocal tokens
            tokens.append(token)

        credential_provider.on_next(on_next)

        # Run token manager
        await credential_provider.get_credentials_async()
        await asyncio.sleep(1)

        assert len(tokens) > 0

    @pytest.mark.parametrize(
        "credential_provider",
        [
            {
                "cred_provider_kwargs": {"expiration_refresh_ratio": 0.00003},
            }
        ],
        indirect=True,
    )
    def test_get_credentials_executes_on_error(self, credential_provider: EntraIdCredentialsProvider):
        errors = []

        def on_next(token: TokenInterface):
            raise Exception("Some exception")

        def on_error(error: Exception):
            nonlocal errors
            errors.append(error)
            raise error

        credential_provider.on_next(on_next)
        credential_provider.on_error(on_error)

        # Run token manager
        credential_provider.get_credentials()
        sleep(1)

        assert len(errors) > 0
        assert str(errors[0]) == "Some exception"

    @pytest.mark.parametrize(
        "credential_provider",
        [
            {
                "cred_provider_kwargs": {"expiration_refresh_ratio": 0.00002},
            }
        ],
        indirect=True,
    )
    @pytest.mark.asyncio
    async def test_get_credentials_async_executes_on_error(self, credential_provider: EntraIdCredentialsProvider):
        errors = []

        async def on_next(token: TokenInterface):
            raise Exception("Some exception")

        async def on_error(error: Exception):
            nonlocal errors
            errors.append(error)
            raise error

        credential_provider.on_next(on_next)
        credential_provider.on_error(on_error)

        # Run token manager
        await credential_provider.get_credentials_async()
        await asyncio.sleep(1)

        assert len(errors) > 0
        assert str(errors[0]) == "Some exception"


class _RecordingConfidentialClientApplication:
    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.instances.append(self)


class TestServicePrincipalTimeout:
    @pytest.fixture(autouse=True)
    def recording_app(self, monkeypatch):
        _RecordingConfidentialClientApplication.instances = []
        monkeypatch.setattr(
            "redis_entraid.identity_provider.ConfidentialClientApplication",
            _RecordingConfidentialClientApplication,
        )

    @staticmethod
    def _msal_timeout():
        (app,) = _RecordingConfidentialClientApplication.instances
        return app.kwargs["timeout"]

    @staticmethod
    def _config(**kwargs):
        return TokenManagerConfig(0.7, 0, retry_policy=RetryPolicy(3, 3), **kwargs)

    def test_default_uses_default_request_timeout(self):
        create_from_service_principal("client-id", "secret", "tenant")
        assert self._msal_timeout() == DEFAULT_REQUEST_TIMEOUT_IN_MS / 1000 == 30

    def test_not_passed_uses_token_manager_timeout(self):
        create_from_service_principal(
            "client-id", "secret", "tenant",
            token_manager_config=self._config(request_timeout_in_ms=2500),
        )
        assert self._msal_timeout() == 2.5

    def test_not_passed_without_token_manager_timeout(self):
        create_from_service_principal(
            "client-id", "secret", "tenant",
            token_manager_config=self._config(request_timeout_in_ms=None),
        )
        assert self._msal_timeout() is None

    @pytest.mark.parametrize("request_timeout_in_ms", [0, -1])
    def test_not_passed_with_non_positive_token_manager_timeout(self, request_timeout_in_ms):
        create_from_service_principal(
            "client-id", "secret", "tenant",
            token_manager_config=self._config(request_timeout_in_ms=request_timeout_in_ms),
        )
        assert self._msal_timeout() == DEFAULT_REQUEST_TIMEOUT_IN_MS / 1000

    def test_not_passed_with_none_token_manager_config(self):
        create_from_service_principal(
            "client-id", "secret", "tenant",
            token_manager_config=None,
        )
        assert self._msal_timeout() is None

    def test_explicit_none_means_no_timeout(self):
        create_from_service_principal(
            "client-id", "secret", "tenant",
            timeout=None,
            token_manager_config=self._config(request_timeout_in_ms=2500),
        )
        assert self._msal_timeout() is None

    def test_explicit_timeout_wins(self):
        create_from_service_principal(
            "client-id", "secret", "tenant",
            timeout=7,
            token_manager_config=self._config(request_timeout_in_ms=2500),
        )
        assert self._msal_timeout() == 7


class _RecordingManagedIdentityClient:
    instances = []

    def __init__(self, managed_identity, http_client):
        self.http_client = http_client
        self.instances.append(self)


class TestManagedIdentityTimeout:
    @pytest.fixture(autouse=True)
    def recording_client(self, monkeypatch):
        _RecordingManagedIdentityClient.instances = []
        monkeypatch.setattr(
            "redis_entraid.identity_provider.ManagedIdentityClient",
            _RecordingManagedIdentityClient,
        )

    @staticmethod
    def _session_timeout():
        (client,) = _RecordingManagedIdentityClient.instances
        assert isinstance(client.http_client, _TimeoutSession)
        return client.http_client._timeout

    @staticmethod
    def _config(**kwargs):
        return TokenManagerConfig(0.7, 0, retry_policy=RetryPolicy(3, 3), **kwargs)

    def test_default_uses_default_request_timeout(self):
        create_from_managed_identity(ManagedIdentityType.SYSTEM_ASSIGNED, "resource")
        assert self._session_timeout() == DEFAULT_REQUEST_TIMEOUT_IN_MS / 1000 == 30

    def test_not_passed_uses_token_manager_timeout(self):
        create_from_managed_identity(
            ManagedIdentityType.SYSTEM_ASSIGNED, "resource",
            token_manager_config=self._config(request_timeout_in_ms=2500),
        )
        assert self._session_timeout() == 2.5

    def test_not_passed_without_token_manager_timeout(self):
        create_from_managed_identity(
            ManagedIdentityType.SYSTEM_ASSIGNED, "resource",
            token_manager_config=self._config(request_timeout_in_ms=None),
        )
        assert self._session_timeout() is None

    def test_explicit_none_means_no_timeout(self):
        create_from_managed_identity(ManagedIdentityType.SYSTEM_ASSIGNED, "resource", timeout=None)
        assert self._session_timeout() is None

    def test_explicit_timeout_wins(self):
        create_from_managed_identity(
            ManagedIdentityType.SYSTEM_ASSIGNED, "resource",
            token_manager_config=self._config(request_timeout_in_ms=2500),
            timeout=7,
        )
        assert self._session_timeout() == 7


class TestTimeoutSession:
    @pytest.fixture
    def sent_kwargs(self, monkeypatch):
        sent = {}

        def request(self, *args, **kwargs):
            sent.update(kwargs)

        monkeypatch.setattr("requests.Session.request", request)
        return sent

    def test_applies_default_timeout(self, sent_kwargs):
        _TimeoutSession(2.5).get("http://169.254.169.254/metadata/identity/oauth2/token")
        assert sent_kwargs["timeout"] == 2.5

    def test_explicit_request_timeout_wins(self, sent_kwargs):
        _TimeoutSession(2.5).get("http://169.254.169.254/metadata/identity/oauth2/token", timeout=1)
        assert sent_kwargs["timeout"] == 1


class _RecordingDefaultAzureCredential:
    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.instances.append(self)


class TestDefaultAzureCredentialTimeout:
    @pytest.fixture(autouse=True)
    def recording_credential(self, monkeypatch):
        _RecordingDefaultAzureCredential.instances = []
        monkeypatch.setattr(
            "redis_entraid.identity_provider.DefaultAzureCredential",
            _RecordingDefaultAzureCredential,
        )

    @staticmethod
    def _credential_kwargs():
        (credential,) = _RecordingDefaultAzureCredential.instances
        return credential.kwargs

    @staticmethod
    def _config(**kwargs):
        return TokenManagerConfig(0.7, 0, retry_policy=RetryPolicy(3, 3), **kwargs)

    def test_default_uses_default_request_timeout(self):
        create_from_default_azure_credential(("https://redis.azure.com/.default",))
        kwargs = self._credential_kwargs()
        assert kwargs["connection_timeout"] == kwargs["read_timeout"] == 30

    def test_app_kwargs_timeouts_win(self):
        app_kwargs = {"connection_timeout": 5, "read_timeout": 6}
        create_from_default_azure_credential(
            ("https://redis.azure.com/.default",), app_kwargs=app_kwargs,
        )
        kwargs = self._credential_kwargs()
        assert kwargs["connection_timeout"] == 5
        assert kwargs["read_timeout"] == 6
        # The caller's dict is not changed.
        assert app_kwargs == {"connection_timeout": 5, "read_timeout": 6}

    def test_without_token_manager_timeout_keeps_azure_core_defaults(self):
        create_from_default_azure_credential(
            ("https://redis.azure.com/.default",),
            token_manager_config=self._config(request_timeout_in_ms=None),
        )
        kwargs = self._credential_kwargs()
        assert "connection_timeout" not in kwargs
        assert "read_timeout" not in kwargs


def test_import_raises_no_deprecation_warning():
    # The default token manager configs are built when the module is imported.
    subprocess.run(
        [
            sys.executable,
            "-W", "error::DeprecationWarning:redis_entraid.cred_provider",
            "-c", "import redis_entraid.cred_provider",
        ],
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        check=True,
    )
