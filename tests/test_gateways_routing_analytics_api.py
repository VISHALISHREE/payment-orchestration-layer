"""Tests for the previously-missing PDF A7.1 endpoints: GET /gateways,
GET /gateways/{name}/health, GET /gateways/{name}/metrics,
PUT /gateways/{name}/config, GET/PUT /routing/config,
GET /analytics/success-rate, GET /analytics/volume, and
GET/POST /api/v1/health.
"""

from __future__ import annotations


def test_list_gateways_returns_all_seeded_gateways(client):
    resp = client.get("/api/v1/gateways")
    assert resp.status_code == 200
    names = {g["gateway"] for g in resp.json()}
    assert names == {"razorpay", "stripe", "payu", "upi"}


def test_list_gateways_requires_auth(client):
    resp = client.get("/api/v1/gateways", headers={"Authorization": ""})
    assert resp.status_code == 401


def test_gateway_health_returns_circuit_state(client):
    resp = client.get("/api/v1/gateways/razorpay/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["gateway"] == "razorpay"
    assert body["circuit_state"] in ("CLOSED", "OPEN", "HALF_OPEN")


def test_gateway_health_unknown_gateway_is_404(client):
    resp = client.get("/api/v1/gateways/not-a-real-gateway/health")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "GATEWAY_NOT_FOUND"


def test_gateway_metrics_returns_seeded_numbers(client):
    resp = client.get("/api/v1/gateways/upi/metrics")
    assert resp.status_code == 200
    body = resp.json()
    assert body["success_count"] > 0
    assert body["success_rate"] is not None
    assert 0 <= body["success_rate"] <= 1


def test_gateway_metrics_unknown_gateway_is_404(client):
    resp = client.get("/api/v1/gateways/not-a-real-gateway/metrics")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "GATEWAY_NOT_FOUND"


def test_gateway_metrics_with_no_recorded_history_at_all_returns_zeroed_defaults(client, db_session):
    # A brand-new gateway with NO gateway_health_metrics row at all (not
    # even an aggregate one) -- distinct from the "falls back to aggregate"
    # case, which every seeded gateway already has data for.
    import uuid

    from app.models.gateway_config import GatewayConfig

    name = "metrics-test-gw-" + uuid.uuid4().hex[:8]
    db_session.add(GatewayConfig(gateway=name, display_name="Metrics Test Gateway", enabled=True))
    db_session.flush()

    resp = client.get(f"/api/v1/gateways/{name}/metrics")
    assert resp.status_code == 200
    body = resp.json()
    assert body["success_count"] == 0
    assert body["failure_count"] == 0
    assert body["success_rate"] is None
    assert body["circuit_state"] == "CLOSED"


def test_update_gateway_config_unknown_gateway_is_404(client):
    resp = client.put("/api/v1/gateways/not-a-real-gateway/config", json={"enabled": False})
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "GATEWAY_NOT_FOUND"


def test_update_gateway_config_disable_and_re_enable(client, db_session):
    resp = client.put("/api/v1/gateways/payu/config", json={"enabled": False})
    assert resp.status_code == 200
    assert resp.json()["enabled"] is False

    resp2 = client.get("/api/v1/gateways")
    payu = next(g for g in resp2.json() if g["gateway"] == "payu")
    assert payu["enabled"] is False

    # Re-enable so this test leaves no lasting effect even within its own
    # rolled-back transaction (defensive, not strictly required).
    client.put("/api/v1/gateways/payu/config", json={"enabled": True})


def test_disabled_gateway_is_excluded_from_routing(client, db_session, make_transaction):
    from app.services.router import GatewayRouter

    # Disable every gateway except razorpay so routing has exactly one
    # live candidate to prove disabling actually removes a gateway from
    # consideration (not just from the list endpoint's display).
    for gw in ("stripe", "payu", "upi"):
        resp = client.put(f"/api/v1/gateways/{gw}/config", json={"enabled": False})
        assert resp.status_code == 200

    txn = make_transaction(state="CREATED")

    router_service = GatewayRouter()
    winner = router_service.select(db_session, txn.id)
    assert winner.gateway == "razorpay"


def test_get_routing_config_returns_pdf_default_weights(client):
    resp = client.get("/api/v1/routing/config")
    assert resp.status_code == 200
    body = resp.json()
    assert body["weight_success_rate"] == 0.35
    assert body["weight_latency"] == 0.20
    assert body["weight_cost"] == 0.20
    assert body["weight_health"] == 0.15
    assert body["weight_fit"] == 0.10


def test_put_routing_config_updates_weights(client):
    new_weights = {
        "weight_success_rate": 0.5,
        "weight_latency": 0.2,
        "weight_cost": 0.1,
        "weight_health": 0.1,
        "weight_fit": 0.1,
    }
    resp = client.put("/api/v1/routing/config", json=new_weights)
    assert resp.status_code == 200
    assert resp.json()["weight_success_rate"] == 0.5

    confirm = client.get("/api/v1/routing/config")
    assert confirm.json()["weight_success_rate"] == 0.5

    # Restore the PDF default so other tests in this (rolled-back) session
    # aren't surprised by a different weighting mid-suite.
    client.put(
        "/api/v1/routing/config",
        json={
            "weight_success_rate": 0.35, "weight_latency": 0.20, "weight_cost": 0.20,
            "weight_health": 0.15, "weight_fit": 0.10,
        },
    )


def test_put_routing_config_rejects_weights_not_summing_to_one(client):
    resp = client.put(
        "/api/v1/routing/config",
        json={
            "weight_success_rate": 0.9, "weight_latency": 0.2, "weight_cost": 0.2,
            "weight_health": 0.15, "weight_fit": 0.10,
        },
    )
    assert resp.status_code == 422


def test_analytics_success_rate_lists_all_gateways(client):
    resp = client.get("/api/v1/analytics/success-rate")
    assert resp.status_code == 200
    names = {g["gateway"] for g in resp.json()}
    assert names == {"razorpay", "stripe", "payu", "upi"}
    for g in resp.json():
        assert g["success_rate"] is None or 0 <= g["success_rate"] <= 1


def test_analytics_volume_counts_created_transactions(client, merchant):
    from tests.test_payments_api import headers, payload

    before = client.get("/api/v1/analytics/volume").json()["total"]

    client.post("/api/v1/payments", json=payload(merchant), headers=headers(mock_response="success"))

    after = client.get("/api/v1/analytics/volume").json()
    assert after["total"] == before + 1
    assert after["by_gateway"].get("razorpay", 0) >= 1


def test_analytics_volume_since_until_filters_exclude_out_of_range_transactions(client, merchant, db_session):
    import datetime

    from tests.test_payments_api import headers, payload

    created = client.post("/api/v1/payments", json=payload(merchant), headers=headers(mock_response="success"))
    assert created.status_code == 201

    future_start = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)
    excluded = client.get("/api/v1/analytics/volume", params={"since": future_start.isoformat()}).json()
    assert excluded["total"] == 0

    past_start = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)
    included = client.get("/api/v1/analytics/volume", params={"since": past_start.isoformat()}).json()
    assert included["total"] >= 1


def test_health_endpoint_available_under_api_v1_prefix(client):
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}

    # Original unprefixed path still works too (docker-compose healthcheck
    # and README both reference it).
    resp2 = client.get("/health")
    assert resp2.status_code == 200
