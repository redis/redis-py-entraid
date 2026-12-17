import time

import jwt
import pytest
from msal import TokenCache
from redis.auth.err import RequestTokenErr

from redis_entraid.identity_provider import ServicePrincipalProvider, DefaultAzureCredentialProvider
from tests.conftest import AuthType


class TestEntraIDIdentityProvider:
    CUSTOM_CACHE = TokenCache()

    def test_request_token_from_service_principal_identity(self, identity_provider: ServicePrincipalProvider):
        assert identity_provider.request_token(force_refresh=True)

    @pytest.mark.parametrize(
        "identity_provider",
        [
            {
                "idp_kwargs": {"auth_type": AuthType.DEFAULT_AZURE_CREDENTIAL},
            }
        ],
        indirect=True,
    )
    def test_request_token_from_default_azure_credential(self, identity_provider: DefaultAzureCredentialProvider):
        assert identity_provider.request_token(force_refresh=True)

    @pytest.mark.parametrize(
        "identity_provider",
        [
            {
                "idp_kwargs": {"token_cache": CUSTOM_CACHE},
            }
        ],
        indirect=True,
    )
    def test_request_token_caches_token_after_initial_request(self, identity_provider: ServicePrincipalProvider):
        assert len(list(self.CUSTOM_CACHE.search(TokenCache.CredentialType.ACCESS_TOKEN))) == 0

        token = identity_provider.request_token()
        assert len(list(self.CUSTOM_CACHE.search(TokenCache.CredentialType.ACCESS_TOKEN))) == 1
        assert list(self.CUSTOM_CACHE.search(
            TokenCache.CredentialType.ACCESS_TOKEN
        ))[0].get('secret') == token.get_value()

        identity_provider.request_token()
        assert len(list(self.CUSTOM_CACHE.search(TokenCache.CredentialType.ACCESS_TOKEN))) == 1
        assert list(self.CUSTOM_CACHE.search(
            TokenCache.CredentialType.ACCESS_TOKEN
        ))[0].get('secret') == token.get_value()

        new_token = identity_provider.request_token(force_refresh=True)
        assert token.get_value() != new_token.get_value()
        assert len(list(self.CUSTOM_CACHE.search(TokenCache.CredentialType.ACCESS_TOKEN))) == 1
        assert list(self.CUSTOM_CACHE.search(
            TokenCache.CredentialType.ACCESS_TOKEN
        ))[0].get('secret') == new_token.get_value()


_CLIENT_ID = "client-id"
_SCOPES = ["https://redis.azure.com/.default"]
_TOKEN_ENDPOINT = "https://login.microsoftonline.com/tenant/oauth2/v2.0/token"


def _jwt(name: str) -> str:
    now = int(time.time())
    return jwt.encode({"exp": now + 3600, "iat": now, "oid": name}, "s" * 32, algorithm="HS256")


def _cached_secrets(cache: TokenCache):
    return [entry["secret"] for entry in cache.search(TokenCache.CredentialType.ACCESS_TOKEN)]


class _StubConfidentialClientApplication:
    """
    Stands in for ConfidentialClientApplication: it uses a real MSAL TokenCache,
    serves a valid cached token, and otherwise returns the next scripted response.
    """

    def __init__(self, responses):
        self.client_id = _CLIENT_ID
        self.token_cache = TokenCache()
        self.responses = list(responses)
        self.idp_calls = 0

    def add_token(self, access_token: str):
        self.token_cache.add({
            "client_id": self.client_id,
            "scope": _SCOPES,
            "token_endpoint": _TOKEN_ENDPOINT,
            "response": {"access_token": access_token, "expires_in": 3600},
        })

    def remove_tokens_for_client(self):
        for entry in list(self.token_cache.search(
            TokenCache.CredentialType.ACCESS_TOKEN,
            query={"client_id": self.client_id, "home_account_id": None},
        )):
            self.token_cache.remove_at(entry)

    def acquire_token_for_client(self, scopes, **kwargs):
        for entry in self.token_cache.search(
            TokenCache.CredentialType.ACCESS_TOKEN, target=scopes, query={"client_id": self.client_id},
        ):
            if int(entry["expires_on"]) - time.time() > 5 * 60:
                return {"access_token": entry["secret"]}

        self.idp_calls += 1
        response = self.responses.pop(0)
        if callable(response):
            response = response()
        if isinstance(response, Exception):
            raise response
        if "access_token" in response:
            self.add_token(response["access_token"])
        return response


class TestServicePrincipalProviderCache:
    def test_failed_forced_refresh_keeps_cached_token(self):
        old_token = _jwt("old")
        app = _StubConfidentialClientApplication([
            {"error": "temporarily_unavailable", "error_description": "Entra ID is down"},
        ])
        app.add_token(old_token)
        provider = ServicePrincipalProvider(app, _SCOPES)

        with pytest.raises(RequestTokenErr, match="Entra ID is down"):
            provider.request_token(force_refresh=True)

        assert _cached_secrets(app.token_cache) == [old_token]
        # The next request that is not forced gets the cached token without a call.
        assert provider.request_token().get_value() == old_token
        assert app.idp_calls == 1

    def test_forced_refresh_raising_error_keeps_cached_token(self):
        old_token = _jwt("old")
        app = _StubConfidentialClientApplication([ConnectionError("network down")])
        app.add_token(old_token)
        provider = ServicePrincipalProvider(app, _SCOPES)

        with pytest.raises(RequestTokenErr):
            provider.request_token(force_refresh=True)

        assert _cached_secrets(app.token_cache) == [old_token]

    def test_successful_forced_refresh_replaces_cached_token(self):
        old_token, new_token = _jwt("old"), _jwt("new")
        app = _StubConfidentialClientApplication([{"access_token": new_token}])
        app.add_token(old_token)
        provider = ServicePrincipalProvider(app, _SCOPES)

        assert provider.request_token(force_refresh=True).get_value() == new_token
        assert _cached_secrets(app.token_cache) == [new_token]
        assert app.idp_calls == 1

    def test_failed_forced_refresh_keeps_token_of_concurrent_request(self):
        old_token, concurrent_token = _jwt("old"), _jwt("concurrent")
        app = _StubConfidentialClientApplication([])

        def concurrent_request_then_fail():
            # A concurrent request finds the cache empty and gets a new token
            # while the forced request is in flight.
            app.add_token(concurrent_token)
            return {"error": "temporarily_unavailable", "error_description": "Entra ID is down"}

        app.responses.append(concurrent_request_then_fail)
        app.add_token(old_token)
        provider = ServicePrincipalProvider(app, _SCOPES)

        with pytest.raises(RequestTokenErr):
            provider.request_token(force_refresh=True)

        assert _cached_secrets(app.token_cache) == [concurrent_token]

    def test_failed_restore_keeps_request_token_error(self, monkeypatch, caplog):
        app = _StubConfidentialClientApplication([
            {"error": "temporarily_unavailable", "error_description": "Entra ID is down"},
        ])
        app.add_token(_jwt("old"))
        provider = ServicePrincipalProvider(app, _SCOPES)

        modify = app.token_cache.modify

        def fail_to_restore(credential_type, old_entry, new_key_value_pairs=None):
            # TokenCache.remove_at also calls modify, without new values.
            if new_key_value_pairs is None:
                return modify(credential_type, old_entry)
            # A persistent cache can fail to write, for example on a lock timeout.
            raise OSError("cache file locked")

        monkeypatch.setattr(app.token_cache, "modify", fail_to_restore)

        with pytest.raises(RequestTokenErr, match="Entra ID is down"):
            provider.request_token(force_refresh=True)

        assert any(
            record.levelname == "WARNING" and isinstance(record.exc_info[1], OSError)
            for record in caplog.records
        )

    def test_failed_forced_refresh_does_not_restore_token_that_expired(self, monkeypatch):
        old_token = _jwt("old")
        app = _StubConfidentialClientApplication([])
        app.add_token(old_token)
        later = time.time() + 7200

        def expire_then_fail():
            # The saved token expires while the forced request is in flight.
            monkeypatch.setattr(time, "time", lambda: later)
            return {"error": "temporarily_unavailable", "error_description": "Entra ID is down"}

        app.responses.append(expire_then_fail)
        provider = ServicePrincipalProvider(app, _SCOPES)

        with pytest.raises(RequestTokenErr):
            provider.request_token(force_refresh=True)

        # now=0 keeps search() from dropping an expired token that was restored by mistake.
        assert list(app.token_cache.search(TokenCache.CredentialType.ACCESS_TOKEN, now=0)) == []
