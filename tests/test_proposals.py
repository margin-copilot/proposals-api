from datetime import UTC, datetime
from decimal import Decimal

import pytest
from margin_copilot_shared.contracts import DraftRequest, RulesCheck, RulesVerdict

from proposals_api.adapters.outbound.fakes import FakePriceBook, MemoryProposalStore
from proposals_api.application.proposals import Product, check, decide, draft, listing
from proposals_api.domain.rules import Ambiguous, Conflict, Forbidden, Invalid, NotFound
from tests.helpers import (
    G_CENTER,
    G_DIRECTORS,
    G_NORTH,
    G_SOUTH,
    GROUPS,
    NOW,
    PRICES,
    PRODUCTS,
    RAMADAN_DAY,
    caller,
)

NORTH = caller(G_NORTH, oid="oid-north")


def book(products=PRODUCTS, prices=PRICES):
    return FakePriceBook(products, prices)


async def make(request, who=NORTH, store=None, prices=None, now=NOW):
    store = store or MemoryProposalStore()
    return await draft(request, who, GROUPS, prices or book(), store, now), store


async def test_tier_and_price_come_from_the_price_book():
    proposal, store = await make(DraftRequest(product="UHT milk 1 L", new_price=Decimal("7.25")))
    assert (proposal.region, proposal.sku, proposal.tier) == ("N", "DAI-002", "B")
    assert (proposal.current_price, proposal.new_price) == (Decimal("7.00"), Decimal("7.25"))
    assert proposal.change_pct == Decimal("3.57")
    assert (proposal.approver, proposal.clause) == ("manager", "PP-04 §3.2")
    assert (proposal.status, proposal.proposed_by) == ("pending", "oid-north")
    assert await store.get("N", proposal.id) is not None


async def test_a_percent_becomes_a_rounded_price():
    center = caller(G_CENTER)
    proposal, _ = await make(
        DraftRequest(product="olive oil 1 l", change_pct=Decimal("7")), who=center
    )
    assert (proposal.new_price, proposal.change_pct) == (Decimal("85.87"), Decimal("7.00"))
    assert proposal.approver == "director"


async def test_a_manager_cannot_draft_for_another_region():
    with pytest.raises(Forbidden, match="region not allowed"):
        await make(DraftRequest(product="UHT milk 1 L", region="S", change_pct=Decimal("2")))


async def test_a_director_must_name_the_region():
    with pytest.raises(Invalid, match="Say which region"):
        await make(DraftRequest(product="UHT milk", new_price=Decimal("7.25")), caller(G_DIRECTORS))


async def test_an_exact_name_beats_partial_matches():
    products = [*PRODUCTS, Product("DAI-099", "UHT milk 1 L lactose-free", "B")]
    proposal, _ = await make(
        DraftRequest(product="UHT milk 1 L", new_price=Decimal("7.25")), prices=book(products)
    )
    assert proposal.sku == "DAI-002"


async def test_several_matches_are_ambiguous():
    with pytest.raises(Ambiguous) as several:
        await make(DraftRequest(product="milk", new_price=Decimal("7.25")))
    assert several.value.matches == ("Fresh milk 1 L", "UHT milk 1 L")


async def test_no_match_is_not_found():
    with pytest.raises(NotFound, match="no product matches"):
        await make(DraftRequest(product="caviar", new_price=Decimal("7.25")))


async def test_no_visible_price_is_not_found():
    with pytest.raises(NotFound, match="no current price"):
        await make(DraftRequest(product="olive oil", new_price=Decimal("80.00")))


async def test_a_decided_proposal_cannot_be_decided_again():
    proposal, store = await make(DraftRequest(product="UHT milk 1 L", new_price=Decimal("7.25")))
    approved = await decide("N", proposal.id, True, NORTH, GROUPS, store, NOW)
    assert (approved.status, approved.decided_by) == ("approved", "oid-north")
    with pytest.raises(Conflict, match="already decided"):
        await decide("N", proposal.id, False, NORTH, GROUPS, store, NOW)


async def test_a_concurrent_change_is_a_conflict():
    proposal, store = await make(DraftRequest(product="UHT milk 1 L", new_price=Decimal("7.25")))
    _, etag = await store.get("N", proposal.id)
    await store.replace(proposal.model_copy(update={"status": "rejected"}), etag)
    with pytest.raises(Conflict, match="changed meanwhile"):
        await store.replace(proposal.model_copy(update={"status": "approved"}), etag)


async def test_another_region_learns_nothing_about_a_proposal():
    proposal, store = await make(DraftRequest(product="UHT milk 1 L", new_price=Decimal("7.25")))
    for proposal_id in (proposal.id, "f" * 32):
        with pytest.raises(Forbidden, match="region not allowed"):
            await decide("N", proposal_id, True, caller(G_SOUTH), GROUPS, store, NOW)


async def test_managers_list_only_their_region():
    store = MemoryProposalStore()
    await make(DraftRequest(product="UHT milk 1 L", new_price=Decimal("7.25")), store=store)
    await make(DraftRequest(product="olive oil", change_pct=Decimal("3")), caller(G_CENTER), store)
    assert [p.region for p in await listing("pending", NORTH, GROUPS, store)] == ["N"]
    assert await listing("pending", caller(G_SOUTH), GROUPS, store) == []
    everything = await listing("pending", caller(G_DIRECTORS), GROUPS, store)
    assert sorted(p.region for p in everything) == ["C", "N"]


async def test_a_draft_stores_prices_in_cents():
    proposal, _ = await make(DraftRequest(product="UHT milk 1 L", new_price=Decimal("7.3")))
    assert proposal.model_dump(mode="json")["new_price"] == "7.30"


async def test_a_fresh_produce_increase_goes_to_the_director():
    tomatoes = Product("PRO-001", "Tomatoes 1 kg", "A")
    prices = book([tomatoes], {("PRO-001", "N"): Decimal("7.00")})
    proposal, _ = await make(
        DraftRequest(product="Tomatoes 1 kg", change_pct=Decimal("5")), prices=prices
    )
    assert (proposal.approver, proposal.clause, proposal.change_pct) == (
        "director",
        "PP-04 §3.4",
        Decimal("5.00"),
    )


async def test_a_draft_during_ramadan_follows_pp07():
    store = MemoryProposalStore()
    with pytest.raises(Invalid) as refused:
        await make(
            DraftRequest(product="Fresh milk 1 L", change_pct=Decimal("1")),
            store=store,
            now=RAMADAN_DAY,
        )
    assert refused.value.clause == "PP-07 §2"
    assert await store.list(("N",), "pending") == []
    cola, _ = await make(DraftRequest(product="Cola 1 L", change_pct=Decimal("3")), now=RAMADAN_DAY)
    assert (cola.approver, cola.clause) == ("director", "PP-07 §3")


async def test_the_decision_date_decides_for_a_draft_made_before_ramadan():
    before, during = datetime(2026, 2, 10, 9, tzinfo=UTC), datetime(2026, 2, 20, 9, tzinfo=UTC)
    cola = DraftRequest(product="Cola 1 L", change_pct=Decimal("3"))
    proposal, store = await make(cola, now=before)
    assert (proposal.approver, proposal.clause) == ("manager", "PP-04 §3.3")
    with pytest.raises(Forbidden, match="needs the pricing director"):
        await decide("N", proposal.id, True, NORTH, GROUPS, store, during)
    approved = await decide("N", proposal.id, True, caller(G_DIRECTORS), GROUPS, store, during)
    assert approved.status == "approved"


def rules(product="UHT milk 1 L", region="N", pct="3.6"):
    return RulesCheck(product=product, region=region, change_pct=Decimal(pct))


async def test_a_check_reads_tier_and_price_as_the_user_and_creates_nothing():
    """`check` takes no store: nothing it does can create a proposal."""
    verdict = await check(rules(), NORTH, GROUPS, book(), on=NOW.date())
    assert verdict == RulesVerdict(
        product="UHT milk 1 L",
        tier="B",
        region="N",
        current_price=Decimal("7.00"),
        new_price=Decimal("7.25"),
        change_pct=Decimal("3.6"),
        verdict="allowed",
        approver="manager",
        manager_limit_pct=Decimal(4),
        cap_pct=Decimal(10),
        clause="PP-04 §3.2",
    )


async def test_a_manager_cannot_check_another_region():
    """A refusal decided by code from the token, before any lookup (an empty book would 404)."""
    verdict = await check(rules(region="S"), NORTH, GROUPS, book(products=[]), on=NOW.date())
    assert verdict == RulesVerdict(refusal="no_access")


async def test_a_check_without_a_visible_price_is_not_found():
    with pytest.raises(NotFound, match="no current price"):
        await check(rules(product="Olive oil 1 L"), NORTH, GROUPS, book(), on=NOW.date())


async def test_a_check_on_several_matches_is_ambiguous():
    with pytest.raises(Ambiguous) as several:
        await check(rules(product="milk"), NORTH, GROUPS, book(), on=NOW.date())
    assert several.value.matches == ("Fresh milk 1 L", "UHT milk 1 L")


async def test_fresh_produce_has_no_tier_limits():
    tomatoes = Product("PRO-001", "Tomatoes 1 kg", "C")
    prices = book([tomatoes], {("PRO-001", "N"): Decimal("8.00")})
    verdict = await check(
        rules(product="Tomatoes 1 kg", pct="5"), NORTH, GROUPS, prices, on=NOW.date()
    )
    assert (verdict.verdict, verdict.clause) == ("needs_director", "PP-04 §3.4")
    assert (verdict.manager_limit_pct, verdict.cap_pct) == (None, None)
