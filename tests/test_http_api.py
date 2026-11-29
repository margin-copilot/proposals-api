import base64
import json

import httpx
import jwt
import pytest
from margin_copilot_shared.testing.issuer import LocalIssuer

from proposals_api.adapters.inbound.http_api import create_http_app
from proposals_api.adapters.outbound.fakes import FakePriceBook, MemoryProposalStore
from tests.helpers import (
    G_CENTER,
    G_DIRECTORS,
    G_NORTH,
    GROUPS,
    NOW,
    PRICES,
    PRODUCTS,
    RAMADAN_DAY,
)

AUDIENCE = "proposals-api"


@pytest.fixture
def issuer():
    return LocalIssuer()


@pytest.fixture
def now():
    """The service's clock; a test moves it with @pytest.mark.parametrize("now", [...])."""
    return NOW


@pytest.fixture
def client(issuer, now):
    app = create_http_app(
        FakePriceBook(PRODUCTS, PRICES),
        MemoryProposalStore(),
        GROUPS,
        issuer.validator(audience=AUDIENCE, allowed_callers=frozenset({"action-agent"})),
        issuer.validator(audience=AUDIENCE, allowed_callers=frozenset({"cli"})),
        clock=lambda: now,
        rules_validator=issuer.validator(
            audience=AUDIENCE, allowed_callers=frozenset({"orchestrator"})
        ),
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://p")


def bearer(issuer, azp, *groups, oid="oid-user"):
    token = issuer.issue(audience=AUDIENCE, azp=azp, oid=oid, groups=list(groups))
    return {"Authorization": f"Bearer {token}"}


UHT = {"product": "UHT milk 1 L", "region": "N", "new_price": "7.25"}
CHECK = {"product": "UHT milk 1 L", "region": "N", "change_pct": "3.6"}


async def make_draft(client, issuer, body=UHT, *groups):
    return await client.post("/drafts", json=body, headers=bearer(issuer, "action-agent", *groups))


async def test_a_draft_is_201_and_pending(client, issuer):
    response = await make_draft(client, issuer, UHT, G_NORTH)
    assert response.status_code == 201
    body = response.json()
    assert (body["status"], body["approver"], body["new_price"]) == ("pending", "manager", "7.25")


SOME_ID = "a" * 32
# Route: (method, path, body, the one calling app it accepts).
ROUTES = {
    "drafts": ("POST", "/drafts", UHT, "action-agent"),
    "listing": ("GET", "/proposals", None, "cli"),
    "approve": ("POST", f"/proposals/N/{SOME_ID}/approve", None, "cli"),
    "reject": ("POST", f"/proposals/N/{SOME_ID}/reject", None, "cli"),
    "rules": ("POST", "/rules/check", CHECK, "orchestrator"),
}
CALLERS = ("action-agent", "cli", "orchestrator", "unlisted-cli")


async def call(client, route, token):
    method, path, body, _ = ROUTES[route]
    return await client.request(
        method, path, json=body, headers={"Authorization": f"Bearer {token}"}
    )


@pytest.mark.parametrize("route", ROUTES)
async def test_each_route_accepts_only_its_own_callers(client, issuer, route):
    """The orchestrator's token opens only the rules check, an agent's never a decision."""
    refused = {}
    for azp in CALLERS:
        token = issuer.issue(audience=AUDIENCE, azp=azp, groups=[G_DIRECTORS])
        response = await call(client, route, token)
        refused[azp] = (response.status_code, response.json()) == (
            403,
            {"error": "calling app not allowed"},
        )
    own = ROUTES[route][3]
    assert refused == {azp: azp != own for azp in CALLERS}


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def changed_payload(issuer, azp):
    token = issuer.issue(audience=AUDIENCE, azp=azp, groups=[G_NORTH])
    header, _, signature = token.split(".")
    claims = jwt.decode(token, options={"verify_signature": False}) | {"groups": [G_DIRECTORS]}
    return f"{header}.{b64(json.dumps(claims).encode())}.{signature}"


def unsigned(issuer, azp):
    payload = issuer.issue(audience=AUDIENCE, azp=azp, groups=[G_DIRECTORS]).split(".")[1]
    return f"{b64(json.dumps({'alg': 'none'}).encode())}.{payload}."


OTHER_TENANT = "22222222-2222-2222-2222-222222222222"
FOREIGN = {
    "wrong aud": lambda issuer, azp: issuer.issue(audience="another-api", azp=azp),
    "expired": lambda issuer, azp: issuer.issue(audience=AUDIENCE, azp=azp, lifetime=-60),
    "another issuer": lambda _, azp: LocalIssuer(OTHER_TENANT).issue(audience=AUDIENCE, azp=azp),
    "changed payload": changed_payload,
    "alg none": unsigned,
}


@pytest.mark.parametrize("route", ROUTES)
async def test_foreign_tokens_are_401_on_every_route(client, issuer, route):
    own = ROUTES[route][3]
    statuses = {
        variant: (await call(client, route, make(issuer, own))).status_code
        for variant, make in FOREIGN.items()
    }
    assert statuses == dict.fromkeys(FOREIGN, 401)
    no_scope = issuer.issue(audience=AUDIENCE, azp=own, scp="other.scope", groups=[G_NORTH])
    response = await call(client, route, no_scope)
    assert (response.status_code, response.json()) == (403, {"error": "missing scope"})


async def test_people_list_and_decide(client, issuer):
    proposal = (await make_draft(client, issuer, UHT, G_NORTH)).json()
    north = bearer(issuer, "cli", G_NORTH, oid="oid-north")
    listed = (await client.get("/proposals", headers=north)).json()["proposals"]
    assert [p["id"] for p in listed] == [proposal["id"]]
    approved = await client.post(f"/proposals/N/{proposal['id']}/approve", headers=north)
    assert (approved.status_code, approved.json()["status"]) == (200, "approved")
    again = await client.post(f"/proposals/N/{proposal['id']}/reject", headers=north)
    assert (again.status_code, again.json()["error"]) == (409, "already decided")
    assert (await client.get("/proposals?status=approved", headers=north)).json()["proposals"]


async def test_problems_carry_their_status_and_clause(client, issuer):
    fresh = {"product": "Fresh milk 1 L", "region": "N", "change_pct": "5"}
    capped = await make_draft(client, issuer, fresh, G_DIRECTORS)
    assert capped.status_code == 422
    assert capped.json()["clause"] == "PP-04 §3.1"
    several = await make_draft(client, issuer, {**UHT, "product": "milk"}, G_NORTH)
    assert (several.status_code, several.json()["matches"]) == (
        409,
        ["Fresh milk 1 L", "UHT milk 1 L"],
    )
    elsewhere = await make_draft(client, issuer, {**UHT, "region": "C"}, G_NORTH)
    assert (elsewhere.status_code, elsewhere.json()["error"]) == (403, "region not allowed")


async def test_director_level_drafts_need_the_director(client, issuer):
    olive = {"product": "Olive oil 1 L", "region": "C", "change_pct": "7"}
    proposal = (await make_draft(client, issuer, olive, G_CENTER)).json()
    center = bearer(issuer, "cli", G_CENTER)
    denied = await client.post(f"/proposals/C/{proposal['id']}/approve", headers=center)
    assert (denied.status_code, denied.json()["error"]) == (403, "needs the pricing director")
    director = bearer(issuer, "cli", G_DIRECTORS)
    assert (
        await client.post(f"/proposals/C/{proposal['id']}/approve", headers=director)
    ).is_success


@pytest.mark.parametrize(
    "path", ["/proposals/X/" + "a" * 32 + "/approve", "/proposals/N/xyz/approve"]
)
async def test_unknown_region_or_id_is_404(client, issuer, path):
    response = await client.post(path, headers=bearer(issuer, "cli", G_DIRECTORS))
    assert (response.status_code, response.json()["error"]) == (404, "no such proposal")


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (b"not json", 400),
        (b'{"product": "UHT milk 1 L", "tier": "C", "new_price": "1"}', 400),
        (b"{" + b" " * 5000 + b"}", 413),
    ],
)
async def test_bad_drafts_are_refused_without_details(client, issuer, body, status):
    response = await client.post(
        "/drafts", content=body, headers=bearer(issuer, "action-agent", G_NORTH)
    )
    assert response.status_code == status
    assert "tier" not in response.text


async def test_an_unknown_status_is_400(client, issuer):
    response = await client.get("/proposals?status=all", headers=bearer(issuer, "cli", G_NORTH))
    assert response.status_code == 400


WEB = "https://web.example"
PREFLIGHT = {
    "Access-Control-Request-Method": "POST",
    "Access-Control-Request-Headers": "authorization",
}


def cors_client(issuer):
    app = create_http_app(
        FakePriceBook(PRODUCTS, PRICES),
        MemoryProposalStore(),
        GROUPS,
        issuer.validator(audience=AUDIENCE, allowed_callers=frozenset({"action-agent"})),
        issuer.validator(audience=AUDIENCE, allowed_callers=frozenset({"cli"})),
        allowed_origins=[WEB],
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://p")


async def test_a_preflight_to_a_decision_route_skips_the_token_check(issuer):
    path = "/proposals/N/" + "a" * 32 + "/approve"
    response = await cors_client(issuer).options(path, headers={"Origin": WEB, **PREFLIGHT})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == WEB


async def test_another_origin_gets_no_cors_headers(issuer):
    response = await cors_client(issuer).options(
        "/proposals", headers={"Origin": "https://evil.example", **PREFLIGHT}
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers


async def test_a_cross_origin_decision_still_needs_a_review_token(issuer):
    agent = bearer(issuer, "action-agent", G_DIRECTORS)
    response = await cors_client(issuer).post(
        "/proposals/N/" + "a" * 32 + "/approve", headers={**agent, "Origin": WEB}
    )
    assert (response.status_code, response.json()) == (403, {"error": "calling app not allowed"})
    assert response.headers["access-control-allow-origin"] == WEB


async def test_a_rules_check_is_200_for_the_orchestrator(client, issuer):
    orchestrator = bearer(issuer, "orchestrator", G_NORTH)
    response = await client.post("/rules/check", json=CHECK, headers=orchestrator)
    assert response.status_code == 200
    body = response.json()
    assert (body["tier"], body["new_price"], body["verdict"]) == ("B", "7.25", "allowed")
    assert (body["approver"], body["clause"], body["refusal"]) == ("manager", "PP-04 §3.2", None)
    north = bearer(issuer, "cli", G_NORTH)
    assert (await client.get("/proposals", headers=north)).json() == {"proposals": []}


async def test_another_regions_check_is_a_no_access_verdict(client, issuer):
    orchestrator = bearer(issuer, "orchestrator", G_NORTH)
    response = await client.post(
        "/rules/check", json={**CHECK, "region": "S"}, headers=orchestrator
    )
    assert response.status_code == 200
    assert {k: v for k, v in response.json().items() if v is not None} == {"refusal": "no_access"}


async def test_check_problems_keep_their_status(client, issuer):
    orchestrator = bearer(issuer, "orchestrator", G_NORTH)
    several = await client.post(
        "/rules/check", json={**CHECK, "product": "milk"}, headers=orchestrator
    )
    assert (several.status_code, several.json()["error"]) == (409, "several products match")
    no_price = await client.post(
        "/rules/check", json={**CHECK, "product": "Olive oil 1 L"}, headers=orchestrator
    )
    assert (no_price.status_code, no_price.json()["error"]) == (404, "no current price")


@pytest.mark.parametrize(
    ("body", "status", "error"),
    [
        (b'{"product": "", "region": "N", "change_pct": "3.6"}', 400, "invalid check"),
        (b'{"product": "UHT milk 1 L", "region": "N", "change_pct": "-1"}', 400, "invalid check"),
        (
            b'{"product": "UHT milk 1 L", "region": "N", "change_pct": "3.6", "tier": "C"}',
            400,
            "invalid check",
        ),
        (b'{"product": "' + b"echo-me " * 640 + b'"}', 413, "request too large"),
    ],
)
async def test_bad_checks_are_refused_without_details(client, issuer, body, status, error):
    """Exactly the fixed error: nothing of the body comes back."""
    response = await client.post(
        "/rules/check", content=body, headers=bearer(issuer, "orchestrator", G_NORTH)
    )
    assert (response.status_code, response.json()) == (status, {"error": error})


@pytest.mark.parametrize("now", [RAMADAN_DAY])
async def test_rules_check_agrees_with_drafts_during_ramadan(client, issuer):
    orchestrator = bearer(issuer, "orchestrator", G_NORTH)
    agent = bearer(issuer, "action-agent", G_NORTH)
    milk = {"product": "Fresh milk 1 L", "region": "N", "change_pct": "1"}
    checked = await client.post("/rules/check", json=milk, headers=orchestrator)
    assert checked.status_code == 200
    body = checked.json()
    assert (body["verdict"], body["approver"], body["clause"]) == ("not_allowed", None, "PP-07 §2")
    assert (body["manager_limit_pct"], body["cap_pct"]) == (None, None)
    drafted = await client.post("/drafts", json=milk, headers=agent)
    assert (drafted.status_code, drafted.json()["clause"]) == (422, "PP-07 §2")

    cola = {"product": "Cola 1 L", "region": "N", "change_pct": "3"}
    body = (await client.post("/rules/check", json=cola, headers=orchestrator)).json()
    assert (body["verdict"], body["approver"], body["clause"]) == (
        "needs_director",
        "director",
        "PP-07 §3",
    )
    assert (body["manager_limit_pct"], body["cap_pct"]) == (None, None)
    drafted = await client.post("/drafts", json=cola, headers=agent)
    assert drafted.status_code == 201
    assert (drafted.json()["approver"], drafted.json()["clause"]) == ("director", "PP-07 §3")
