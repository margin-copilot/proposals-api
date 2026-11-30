from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from margin_copilot_shared.contracts import Proposal

from proposals_api.domain.rules import (
    TIER_LIMITS,
    Authority,
    Forbidden,
    Invalid,
    authority,
    change_pct,
    check_decision,
    in_ramadan,
    is_dates,
    parse_region_groups,
    price_after,
    required_approver,
    shown_pct,
    verdict_for,
)
from tests.helpers import G_CENTER, G_DIRECTORS, G_NORTH, G_SOUTH, GROUPS, NOW, RAW_GROUPS

D = Decimal
ON = NOW.date()
ITEM = "UHT milk 1 L"  # neither fresh produce nor dates: the tier decides


@pytest.mark.parametrize(
    ("tier", "current", "new", "expected"),
    [
        ("B", "7.00", "7.28", ("manager", "PP-04 §3.2")),
        ("B", "7.00", "7.29", ("director", "PP-04 §3.2")),
        ("B", "70.00", "77.00", ("director", "PP-04 §3.2")),
        ("B", "70.00", "77.01", "PP-04 §3.2"),
        ("C", "10.00", "10.80", ("manager", "PP-04 §3.3")),
        ("C", "10.00", "10.81", ("director", "PP-04 §3.3")),
        ("A", "10.00", "10.30", ("director", "PP-04 §3.1")),
        ("A", "10.00", "10.31", "PP-04 §3.1"),
        ("B", "7.00", "6.90", ("director", "PP-04 §3.5")),
        ("C", "10.00", "9.00", ("director", "PP-04 §3.5")),
    ],
)
def test_approval_boundaries(tier, current, new, expected):
    pct = change_pct(D(current), D(new))
    if isinstance(expected, tuple):
        assert required_approver(tier, pct, ITEM, on=ON) == expected
    else:
        with pytest.raises(Invalid) as refused:
            required_approver(tier, pct, ITEM, on=ON)
        assert refused.value.clause == expected
        assert refused.value.status == 422


def test_no_change_is_refused():
    with pytest.raises(Invalid, match="no change"):
        required_approver("B", change_pct(D("7.00"), D("7.00")), ITEM, on=ON)


def test_a_cap_message_shows_a_value_just_over_the_cap():
    with pytest.raises(Invalid) as refused:
        required_approver("B", change_pct(D("70.00"), D("77.01")), ITEM, on=ON)
    assert "+10.01%" in refused.value.message


def test_percent_is_exact_and_prices_round_half_up():
    assert change_pct(D("7.00"), D("7.25")) > D("3.5714")
    assert price_after(D("80.25"), D("7")) == D("85.87")
    assert price_after(D("10.00"), D("0.05")) == D("10.01")


@pytest.mark.parametrize(
    "raw",
    [
        RAW_GROUPS.replace(G_DIRECTORS, G_NORTH),
        RAW_GROUPS.rsplit(",", 1)[0],
        RAW_GROUPS + ",east:11111111-0000-0000-0000-000000000005",
        RAW_GROUPS.replace(G_SOUTH, "not-a-guid"),
        RAW_GROUPS.replace("north:", "north"),
    ],
)
def test_region_groups_must_be_four_distinct_ids(raw):
    with pytest.raises(ValueError):
        parse_region_groups(raw)


def test_region_groups_parse():
    assert parse_region_groups(RAW_GROUPS) == GROUPS


def test_overage_is_forbidden():
    with pytest.raises(Forbidden):
        authority(frozenset(), True, GROUPS)


def test_no_region_group_is_forbidden():
    with pytest.raises(Forbidden):
        authority(frozenset({"99999999-0000-0000-0000-000000000000"}), False, GROUPS)


def test_two_region_groups_without_director_is_forbidden():
    with pytest.raises(Forbidden):
        authority(frozenset({G_NORTH, G_SOUTH}), False, GROUPS)


def test_a_manager_has_one_region_and_a_director_every_region():
    north = authority(frozenset({G_NORTH, "99999999-0000-0000-0000-000000000000"}), False, GROUPS)
    assert (north.director, north.region) == (False, "N")
    director = authority(frozenset({G_DIRECTORS, G_CENTER}), False, GROUPS)
    assert (director.director, director.region) == (True, None)


def _proposal(region="N", approver="manager", **changes):
    fields = {
        "id": "a" * 32,
        "region": region,
        "sku": "GRO-008",
        "product": "Olive oil 1 L",
        "tier": "B",
        "current_price": D("80.25"),
        "new_price": D("85.87"),
        "change_pct": D("7.00"),
        "approver": approver,
        "clause": "PP-04 §3.2",
        "status": "pending",
        "proposed_by": "oid-center",
        "proposed_at": datetime(2026, 11, 21, tzinfo=UTC),
    }
    return Proposal(**fields | changes)


def test_a_director_reaches_every_region():
    director = authority(frozenset({G_DIRECTORS}), False, GROUPS)
    for region in ("N", "C", "S"):
        check_decision(director, _proposal(region, "director"), approve=True, on=ON)


def test_a_manager_rejects_but_cannot_approve_a_director_level_proposal():
    center = authority(frozenset({G_CENTER}), False, GROUPS)
    check_decision(center, _proposal("C", "director"), approve=False, on=ON)
    with pytest.raises(Forbidden, match="needs the pricing director"):
        check_decision(center, _proposal("C", "director"), approve=True, on=ON)


def test_a_manager_cannot_decide_for_another_region():
    south = authority(frozenset({G_SOUTH}), False, GROUPS)
    with pytest.raises(Forbidden, match="region not allowed"):
        check_decision(south, _proposal("N", "manager"), approve=False, on=ON)


def test_a_shown_percent_never_lands_on_a_limit_by_rounding():
    assert shown_pct(change_pct(D("250.00"), D("260.01"))) == D("4.01")  # exact +4.004%
    assert shown_pct(change_pct(D("250.00"), D("259.99"))) == D("3.99")  # exact +3.996%
    assert shown_pct(D("-0.004")) == D("-0.01")
    assert shown_pct(change_pct(D("7.00"), D("7.25"))) == D("3.57")
    assert shown_pct(change_pct(D("7.00"), D("7.28"))) == D("4.00")  # exactly 4%


def test_a_cap_message_never_rounds_onto_the_cap():
    with pytest.raises(Invalid) as refused:
        required_approver("B", change_pct(D("1000.00"), D("1100.04")), ITEM, on=ON)  # +10.004%
    assert "+10.01%" in refused.value.message


def test_fresh_produce_needs_the_director_without_the_tier_caps():
    tomatoes_5 = change_pct(D("7.00"), D("7.35"))
    assert required_approver("A", tomatoes_5, "Tomatoes 1 kg", on=ON) == ("director", "PP-04 §3.4")
    oranges_3 = change_pct(D("6.00"), D("6.18"))
    assert required_approver("B", oranges_3, "Oranges 1 kg", on=ON) == ("director", "PP-04 §3.4")
    cut = change_pct(D("7.00"), D("6.50"))
    assert required_approver("A", cut, "Tomatoes 1 kg", on=ON) == ("director", "PP-04 §3.5")


def test_fresh_produce_is_the_four_products_pp04_names():
    from proposals_api.domain.rules import is_fresh_produce

    for name in ("Tomatoes 1 kg", "Potatoes 1 kg", "Onions 1 kg", "Oranges 1 kg"):
        assert is_fresh_produce(name)
    for name in ("Orange juice 1 L", "Medjool dates 500 g", "Tomato paste 400 g"):
        assert not is_fresh_produce(name)


def test_tier_limits_are_pp04s():
    """(the manager may apply up to, nobody above), PP-04 §3.1–3.3."""
    assert TIER_LIMITS == {"A": (None, D(3)), "B": (D(4), D(10)), "C": (D(8), None)}


NORTH_MANAGER = Authority(director=False, region="N")
DIRECTOR = Authority(director=True, region=None)


@pytest.mark.parametrize(
    ("who", "tier", "pct", "product", "expected"),
    [
        (NORTH_MANAGER, "B", "4", ITEM, ("allowed", "manager", "PP-04 §3.2")),
        (NORTH_MANAGER, "B", "4.01", ITEM, ("needs_director", "director", "PP-04 §3.2")),
        (NORTH_MANAGER, "B", "4.05", ITEM, ("needs_director", "director", "PP-04 §3.2")),
        (NORTH_MANAGER, "B", "10", ITEM, ("needs_director", "director", "PP-04 §3.2")),
        (NORTH_MANAGER, "B", "10.01", ITEM, ("not_allowed", None, "PP-04 §3.2")),
        (NORTH_MANAGER, "A", "3", ITEM, ("needs_director", "director", "PP-04 §3.1")),
        (NORTH_MANAGER, "A", "3.01", ITEM, ("not_allowed", None, "PP-04 §3.1")),
        (NORTH_MANAGER, "C", "8", ITEM, ("allowed", "manager", "PP-04 §3.3")),
        (NORTH_MANAGER, "C", "8.01", ITEM, ("needs_director", "director", "PP-04 §3.3")),
        (NORTH_MANAGER, "B", "5", "Tomatoes 1 kg", ("needs_director", "director", "PP-04 §3.4")),
        (DIRECTOR, "B", "6", ITEM, ("allowed", "director", "PP-04 §3.2")),
        (DIRECTOR, "A", "3.01", ITEM, ("not_allowed", None, "PP-04 §3.1")),
    ],
)
def test_the_verdict_is_for_the_percent_asked(who, tier, pct, product, expected):
    assert verdict_for(who, tier, D(pct), product, on=ON) == expected


RAMADAN = date(2026, 3, 1)


def test_the_verdict_in_ramadan_follows_pp07():
    assert verdict_for(NORTH_MANAGER, "A", D("1"), "Fresh milk 1 L", on=RAMADAN) == (
        "not_allowed",
        None,
        "PP-07 §2",
    )
    assert verdict_for(NORTH_MANAGER, "C", D("3"), "Cola 1 L", on=RAMADAN) == (
        "needs_director",
        "director",
        "PP-07 §3",
    )


def test_ramadan_is_pp07s_window_inclusive():
    days = ((2, 17), (2, 18), (3, 19), (3, 20))
    assert [in_ramadan(date(2026, m, d)) for m, d in days] == [False, True, True, False]
    assert not in_ramadan(date(2027, 2, 20))


def test_no_tier_a_increase_during_ramadan_even_for_the_director():
    for name in ("Fresh milk 1 L", "Tomatoes 1 kg"):  # fresh produce gets no exception
        with pytest.raises(Invalid) as refused:
            required_approver("A", D("1"), name, on=RAMADAN)
        assert refused.value.clause == "PP-07 §2"
        assert refused.value.message == (
            "PP-07 §2 allows no Tier A increase during Ramadan (18 Feb to 19 Mar 2026), even with "
            "the pricing director."
        )


def test_tier_c_and_dates_need_the_director_up_to_5_percent_in_ramadan():
    assert required_approver("C", D("5"), "Cola 1 L", on=RAMADAN) == ("director", "PP-07 §3")
    assert required_approver("B", D("3"), "Medjool dates 500 g", on=RAMADAN) == (
        "director",
        "PP-07 §3",
    )
    with pytest.raises(Invalid, match=r"5%.*\+5\.01%") as refused:
        required_approver("C", D("5.004"), "Medjool dates 500 g", on=RAMADAN)
    assert refused.value.clause == "PP-07 §3"
    assert refused.value.message == (
        "PP-07 §3 caps Tier C and dates increases at 5% during Ramadan; this would be +5.01%."
    )


def test_tier_b_in_ramadan_follows_pp04_unless_it_is_dates():
    assert required_approver("B", D("3"), "UHT milk 1 L", on=RAMADAN) == ("manager", "PP-04 §3.2")


def test_dates_are_the_word_dates_not_a_substring():
    assert is_dates("Medjool dates 500 g")
    assert not is_dates("Updates 1 L")


def test_outside_ramadan_pp04_applies():
    assert required_approver("C", D("6"), "Cola 1 L", on=date(2026, 11, 21)) == (
        "manager",
        "PP-04 §3.3",
    )


def test_price_cuts_during_ramadan_follow_pp04():
    assert required_approver("A", D("-2"), "Fresh milk 1 L", on=RAMADAN) == (
        "director",
        "PP-04 §3.5",
    )


def test_a_shown_percent_never_lands_on_5_by_rounding():
    assert shown_pct(D("5.004")) == D("5.01")
    assert shown_pct(D("4.996")) == D("4.99")


COLA_3 = {
    "sku": "BEV-003",
    "product": "Cola 1 L",
    "tier": "C",
    "current_price": D("9.00"),
    "new_price": D("9.27"),
    "change_pct": D("3.00"),
    "clause": "PP-04 §3.3",
}
MILK_2 = {
    "sku": "DAI-001",
    "product": "Fresh milk 1 L",
    "tier": "A",
    "current_price": D("6.50"),
    "new_price": D("6.63"),
    "change_pct": D("2.00"),
    "approver": "director",
    "clause": "PP-04 §3.1",
}


def test_approving_during_ramadan_applies_pp07():
    north = authority(frozenset({G_NORTH}), False, GROUPS)
    director = authority(frozenset({G_DIRECTORS}), False, GROUPS)
    cola, milk = _proposal(**COLA_3), _proposal(**MILK_2)
    with pytest.raises(Forbidden, match="needs the pricing director"):
        check_decision(north, cola, approve=True, on=RAMADAN)
    check_decision(director, cola, approve=True, on=RAMADAN)
    with pytest.raises(Invalid) as refused:
        check_decision(director, milk, approve=True, on=RAMADAN)
    assert refused.value.clause == "PP-07 §2"
    for who in (north, director):
        check_decision(who, cola, approve=False, on=RAMADAN)
        check_decision(who, milk, approve=False, on=RAMADAN)


def test_a_stored_director_never_relaxes():
    """Drafted in Ramadan as PP-07 §3; approved in November, when the recomputed approver would be
    the manager: the stored director still holds."""
    north = authority(frozenset({G_NORTH}), False, GROUPS)
    cola = _proposal(**COLA_3 | {"approver": "director", "clause": "PP-07 §3"})
    with pytest.raises(Forbidden, match="needs the pricing director"):
        check_decision(north, cola, approve=True, on=date(2026, 11, 21))
