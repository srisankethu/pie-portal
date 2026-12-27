"""A request that is refused says so, whatever was in it."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.authz import Principal, current_principal
from app.domain.enums import Role
from app.main import app


@pytest.fixture()
def client():
    app.dependency_overrides[current_principal] = lambda: Principal(
        user_id="usr_owner", organization_id="org_pie", role=Role.OWNER, name="Owner",
        email=None)
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        app.dependency_overrides.pop(current_principal, None)


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "1e999"])
@pytest.mark.parametrize("url, body", [
    ("/api/v1/quote-support",
     '{"customer": "Pitti", "products": ["A"], "proposed_price": %s}'),
    ("/api/v1/quote-intelligence/assess",
     '{"customer": "Pitti", "lines": [{"line_id": "a", "product": "A", "qty": 1,'
     ' "proposed_price": %s}]}'),
])
def test_a_price_that_is_not_a_number_is_refused_rather_than_a_server_error(
        client, url, body, value):
    """Refusing it quoted it back, and JSON has no way to write it."""
    r = client.post(url, content=body % value, headers={"content-type": "application/json"})
    assert r.status_code == 422, r.text
    assert "proposed_price" in r.json()["detail"][0]["loc"]
