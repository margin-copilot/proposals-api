"""Who may draft and approve (D-012, PP-01 §2, PP-04 §3, PP-07), from the token's groups and from
facts proposals-api read itself. Pure logic, no I/O."""

import uuid
from dataclasses import dataclass, fields
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from margin_copilot_shared.contracts import Proposal

REGIONS = ("N", "C", "S")
CENT = Decimal("0.01")
# PP-04 §3.4: repriced weekly to follow market cost; §2.2 and §3.1–3.3 don't apply to them.
FRESH_PRODUCE = ("tomatoes", "potatoes", "onions", "oranges")
LIMITS = {Decimal(n) for n in (0, 3, 4, 5, 8, 10)}  # where an approver or a cap changes
# Tier: (the manager may apply up to, nobody above), PP-04 §3.1–3.3. None: no such limit.
TIER_LIMITS: dict[str, tuple[Decimal | None, Decimal | None]] = {
    "A": (None, Decimal(3)),
    "B": (Decimal(4), Decimal(10)),
    "C": (Decimal(8), None),
}
TIER_CLAUSES = {"A": "PP-04 §3.1", "B": "PP-04 §3.2", "C": "PP-04 §3.3"}
# ponytail: callers pass the UTC date. Morocco keeps UTC during Ramadan, so it is the local date
# inside the window; a zone-aware date if the window ever moves outside it.
RAMADAN_2026: tuple[date, date] = (date(2026, 2, 18), date(2026, 3, 19))  # PP-07 §1
RAMADAN_CAP = Decimal(5)  # PP-07 §3


class ProposalProblem(Exception):
    """A request proposals-api refuses; `status` and the message become the error response."""

    status = 400

    def __init__(self, message: str, clause: str | None = None, matches: tuple[str, ...] = ()):
        super().__init__(message)
        self.message, self.clause, self.matches = message, clause, matches


class Forbidden(ProposalProblem):
    status = 403


class NotFound(ProposalProblem):
    status = 404


class Ambiguous(ProposalProblem):
    status = 409


class Conflict(ProposalProblem):
    status = 409


class Invalid(ProposalProblem):
    status = 422


@dataclass(frozen=True)
class RegionGroups:
    north: str
    center: str
    south: str
    directors: str


def parse_region_groups(raw: str) -> RegionGroups:
    """`north:<id>,center:<id>,south:<id>,directors:<id>`. One ID shared by two keys would widen
    access (directors = north makes every North manager a director), so all four must differ."""
    keys = [field.name for field in fields(RegionGroups)]
    pairs = [item.split(":", 1) for item in raw.split(",") if item.strip()]
    if any(len(pair) != 2 for pair in pairs) or sorted(k.strip() for k, _ in pairs) != sorted(keys):
        raise ValueError(f"REGION_GROUPS needs exactly {', '.join(keys)}")
    ids = {key.strip(): str(uuid.UUID(value.strip())) for key, value in pairs}
    if len(set(ids.values())) != len(keys):
        raise ValueError("REGION_GROUPS needs four distinct group IDs")
    return RegionGroups(**ids)


@dataclass(frozen=True)
class Authority:
    director: bool
    region: str | None  # a manager's one region; None for the director, who acts in all


def authority(groups: frozenset[str], overage: bool, region_groups: RegionGroups) -> Authority:
    if overage:
        raise Forbidden("no pricing role in your token")
    canonical = set()
    for group in groups:
        try:
            canonical.add(str(uuid.UUID(group)))
        except ValueError:
            continue
    if region_groups.directors in canonical:
        return Authority(director=True, region=None)
    regions = [
        code
        for code, group in zip(
            REGIONS, (region_groups.north, region_groups.center, region_groups.south), strict=True
        )
        if group in canonical
    ]
    if len(regions) != 1:
        raise Forbidden("no pricing role in your token")
    return Authority(director=False, region=regions[0])


def may_access(a: Authority, region: str) -> bool:
    return a.director or a.region == region


def change_pct(current: Decimal, new: Decimal) -> Decimal:
    return (new - current) / current * 100  # exact: rules compare this, never a rounded figure


def price_after(current: Decimal, pct: Decimal) -> Decimal:
    return (current * (1 + pct / 100)).quantize(CENT, rounding=ROUND_HALF_UP)


def shown_pct(pct: Decimal) -> Decimal:
    """Two decimals for people. Rounding never lands on a limit the exact value isn't on, so the
    figure can't contradict the approver (+4.004% shows +4.01%, +3.996% shows +3.99%)."""
    shown = pct.quantize(CENT, rounding=ROUND_HALF_UP)
    if shown != pct and abs(shown) in LIMITS:
        shown += CENT if pct > shown else -CENT
    return shown


def is_fresh_produce(product_name: str) -> bool:
    words = product_name.split()
    return bool(words) and words[0].casefold() in FRESH_PRODUCE


def in_ramadan(on: date) -> bool:
    return RAMADAN_2026[0] <= on <= RAMADAN_2026[1]


def is_dates(product_name: str) -> bool:
    return "dates" in product_name.casefold().split()


def required_approver(tier: str, pct: Decimal, product: str, *, on: date) -> tuple[str, str]:
    """(approver, clause) for an increase or cut of `pct` decided on `on`. Stricter than PP-04
    where its checks need data we don't read yet: every cut needs the director (§3.5's margin
    floor), and so does every fresh-produce increase (§3.4's price index ≤ 105), without the tier
    caps §3.4 lifts. During Ramadan, PP-07 comes before both for increases."""
    if pct == 0:
        raise Invalid("That's no change from the current price.")
    if pct < 0:
        return "director", "PP-04 §3.5"
    if in_ramadan(on):
        if tier == "A":
            raise Invalid(
                "PP-07 §2 allows no Tier A increase during Ramadan (18 Feb to 19 Mar 2026), "
                "even with the pricing director.",
                clause="PP-07 §2",
            )
        if tier == "C" or is_dates(product):
            if pct > RAMADAN_CAP:
                raise Invalid(
                    "PP-07 §3 caps Tier C and dates increases at 5% during Ramadan; "
                    f"this would be {shown_pct(pct):+.2f}%.",
                    clause="PP-07 §3",
                )
            return "director", "PP-07 §3"
    if is_fresh_produce(product):
        return "director", "PP-04 §3.4"
    if tier not in TIER_LIMITS:
        raise ValueError(f"unknown tier {tier!r}")
    (manager, cap), clause = TIER_LIMITS[tier], TIER_CLAUSES[tier]
    if cap is not None and pct > cap:
        raise Invalid(_capped(clause, tier, cap, pct), clause=clause)
    return ("manager" if manager is not None and pct <= manager else "director"), clause


def verdict_for(
    a: Authority, tier: str, pct: Decimal, product: str, *, on: date
) -> tuple[str, str | None, str]:
    """(verdict, approver, clause) for the percent asked, not a rounded price's: `allowed` means
    this caller may apply it, `needs_director` that it's within the cap but over their limit."""
    try:
        approver, clause = required_approver(tier, pct, product, on=on)
    except Invalid as capped:
        return "not_allowed", None, capped.clause
    return (
        ("allowed" if approver == "manager" or a.director else "needs_director"),
        approver,
        clause,
    )


def _capped(clause: str, tier: str, cap: Decimal, pct: Decimal) -> str:
    return f"{clause} caps Tier {tier} increases at {cap}%; this would be {shown_pct(pct):+.2f}%."


def check_decision(a: Authority, proposal: Proposal, approve: bool, *, on: date) -> None:
    """An approval is checked again on its own date (PP-07 can start after the draft), and the
    stricter approver wins: a stored director is never relaxed. Rejecting needs only the region."""
    if not may_access(a, proposal.region):
        raise Forbidden("region not allowed")
    if not approve:
        return
    pct = change_pct(proposal.current_price, proposal.new_price)
    approver, _ = required_approver(proposal.tier, pct, proposal.product, on=on)
    if "director" in (approver, proposal.approver) and not a.director:
        raise Forbidden("needs the pricing director")
