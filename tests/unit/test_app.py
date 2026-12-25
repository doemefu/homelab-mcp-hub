import pytest
from starlette.responses import Response
from starlette.testclient import TestClient

import mcp_hub.app as app_module
from mcp_hub.app import REQUIRED_SCOPES, ChallengeScopeMiddleware, HubApp
from mcp_hub.config import Settings
from mcp_hub.registry import load_registry
from mcp_hub.tokenstore.store import StoreConfig


def test_internal_port_serves_health_and_metrics_only(hub: HubApp) -> None:
    with TestClient(hub.asgi, base_url="http://127.0.0.1:8084") as internal:
        assert internal.get("/healthz").json() == {"status": "ok"}
        assert internal.get("/readyz").status_code == 200
        assert internal.post("/mcp", json={}).status_code == 404
        assert internal.get("/metrics").status_code == 200  # spec 080 §9.7: metrics on the internal port only


def test_readyz_is_503_before_startup(hub: HubApp) -> None:
    internal = TestClient(hub.asgi, base_url="http://127.0.0.1:8084")  # no context manager: no lifespan
    assert internal.get("/readyz").status_code == 503


def test_public_port_via_dispatcher_reaches_mcp(hub: HubApp) -> None:
    with TestClient(hub.asgi, base_url="https://mcp.furchert.ch") as public:
        assert public.get("/.well-known/oauth-protected-resource/mcp").status_code == 200


def test_production_adapters_get_the_token_store_configuration(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores: list[StoreConfig | None] = []
    real = app_module.MailboxOpener

    def recording(store: StoreConfig | None = None) -> object:
        stores.append(store)
        return real(store)

    monkeypatch.setattr(app_module, "MailboxOpener", recording)
    app_module.create_app(settings, load_registry(settings.secrets_dir / "accounts.json"))
    assert stores == [StoreConfig.from_settings(settings)]


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("sent", ['Bearer error="x"', 'Bearer error="x", scope="mail:read calendar:read"'])
def test_the_scope_is_added_to_a_challenge_only_where_it_is_missing(status: int, sent: str) -> None:
    """Spec 080 §4.4: the SDK names the scopes on a 403 since mcp 2.4.0, up to 2.3.0 it did not."""
    app = ChallengeScopeMiddleware(Response(status_code=status, headers={"WWW-Authenticate": sent}), REQUIRED_SCOPES)
    challenge = TestClient(app).get("/").headers["www-authenticate"]
    assert challenge == 'Bearer error="x", scope="mail:read calendar:read"'
