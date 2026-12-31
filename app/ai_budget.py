"""One owner and UTC admission day per paid wire attempt, including retries.

The provider must enforce the configured per-call ceilings across all routed
models. Reserve the full ceilings durably before sending. A timeout, abandoned
stream or crash never frees money whose disposition is unknown.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from threading import Lock

from . import store, tenancy
from .config import env

DENOMINATOR = 1_000_000_000
STOP = "De daglimiet voor AI biedt geen ruimte voor deze aanvraag."
INVALID = "De AI-limieten zijn niet veilig ingesteld. Controleer de maxima per aanvraag."


class BudgetExceeded(RuntimeError):
    """No provider call may start."""


class AdmissionDenied(BudgetExceeded):
    """The ledger refused a quick assessment before any HTTP request."""


class RequestCancelled(Exception):
    """The job or profile changed before a provider attempt."""


_admission: ContextVar[Callable[[], bool] | None] = ContextVar("admission", default=None)


@contextmanager
def while_current(check: Callable[[], bool]) -> Iterator[None]:
    """Apply the caller's eligibility rule to every retry and fallback."""
    token = _admission.set(check)
    try:
        yield
    finally:
        _admission.reset(token)


class Booked(dict):
    """Usage already recorded at the transport, including an unconfirmed charge."""


def _money(value: object, *, setting: bool = False) -> int:
    try:
        price = Decimal(str(value))
        if not price.is_finite() or not 0 <= price <= 1_000_000:
            raise ValueError
        units = price * DENOMINATOR
        if setting and units != units.to_integral_value():
            raise ValueError
        return int(units.to_integral_value(rounding=ROUND_CEILING))
    except (InvalidOperation, ValueError, OverflowError):
        raise BudgetExceeded(INVALID) from None


def _count(value: object) -> int:
    if isinstance(value, bool) or not str(value).isascii() or not str(value).isdigit() or len(str(value)) > 12:
        raise BudgetExceeded(INVALID)
    return int(str(value))


@dataclass(frozen=True)
class Limits:
    money: int
    tokens: int
    decisions: int


def limits() -> Limits:
    return Limits(_money(env("MATCH_DAILY_BUDGET_USD"), setting=True),
                  _count(env("AI_DAILY_TOKEN_LIMIT")),
                  _count(env("SYSTEMONE_DAILY_LIMIT")))


def _maximum(jev: bool) -> Limits:
    money = _money(env("SYSTEMONE_MAX_CALL_USD" if jev else "LLM_MAX_CALL_USD"), setting=True)
    tokens = 0 if jev else _count(env("LLM_MAX_CALL_TOKENS"))
    if not jev and tokens == 0:
        raise BudgetExceeded(INVALID)
    return Limits(money, tokens, int(jev))


class RoundCost:
    def __init__(self):
        self.lock = Lock()
        self.money = 0


_round: ContextVar[RoundCost | None] = ContextVar("match_round", default=None)


@contextmanager
def round_cost():
    """Follow reservations in just this round, including captured worker contexts."""
    total = RoundCost()
    token = _round.set(total)
    try:
        yield total
    finally:
        _round.reset(token)


def _track(amount: int) -> None:
    if total := _round.get():
        with total.lock:
            total.money += amount


def answer_room(request: str) -> int:
    """Tokens left for the answer: the ceiling per call covers the prompt as well.

    Zero when the prompt leaves no room worth paying for: that call would be paid, thrown
    away and stop the account for the day."""
    # Estimate one token per three UTF-8 bytes, rounded up, plus framing overhead.
    room = _maximum(False).tokens - (len(request.encode()) + 2) // 3 - 64
    return room if room >= 256 else 0


def configured(jev: bool = False) -> bool:
    try:
        cap, maximum = limits(), _maximum(jev)
        return cap.money >= maximum.money and (not cap.tokens or cap.tokens >= maximum.tokens)
    except BudgetExceeded:
        return False


def _today(ledger: store.usage.Ledger, day: str) -> Limits:
    money = tokens = decisions = 0
    for row in ledger.attempts(day):
        money += _money(row["cost_usd"])
        if row["kind"] == "systemone":
            decisions += 1
        else:
            tokens += _count(row["input_tokens"]) + _count(row["output_tokens"])
    return Limits(money, tokens, decisions)


def display_limits() -> Limits:
    """Keep the settings page accessible when an invalid limit has stopped AI."""
    try:
        return limits()
    except BudgetExceeded:
        return Limits(0, 0, 0)


def budget_reached(*, jev: bool = False) -> bool:
    """UI hint. Only reserve() authorizes expenditure."""
    try:
        cap = limits()
        owner = tenancy.user_id()
        day = datetime.now(UTC).date().isoformat()
        with store.usage.ledger(owner) as ledger:
            if ledger.blocked(day):
                return True
            used = _today(ledger, day)
        if jev:
            if env("SYSTEMONE_MAX_CALL_USD") is None:
                return used.money >= cap.money
            return used.money + _maximum(True).money > cap.money
        if env("LLM_MAX_CALL_USD") is not None or env("LLM_MAX_CALL_TOKENS") is not None:
            required = _maximum(False)
            return (used.money + required.money > cap.money or
                    bool(cap.tokens and used.tokens + required.tokens > cap.tokens))
        return used.money >= cap.money or bool(cap.tokens and used.tokens >= cap.tokens)
    except BudgetExceeded:
        return True


def _observed(parse, *values) -> tuple[int | None, bool]:
    """A malformed field prevents a refund but must never mask another field's overrun."""
    known = []
    valid = True
    for value in values:
        if value is not None:
            try:
                known.append(parse(value))
            except BudgetExceeded:
                valid = False
    return max(known, default=None), valid


def _price(raw: dict) -> tuple[int | None, bool]:
    details = raw.get("cost_details")
    return _observed(_money, raw.get("cost_usd"), raw.get("cost"),
                     details.get("upstream_inference_cost") if isinstance(details, dict) else None)


def reported_price(raw: dict) -> int | None:
    return _price(raw)[0]


def _tokens(raw: dict, reserved: int) -> tuple[int, int, bool]:
    total, valid_total = _observed(_count, raw.get("total_tokens"))
    left, valid_left = _observed(_count, raw.get("prompt_tokens"), raw.get("input_tokens"))
    right, valid_right = _observed(_count, raw.get("completion_tokens"), raw.get("output_tokens"))
    if valid_total and valid_left and valid_right:
        if left is not None and right is not None:
            return left, max(right, (total or 0) - left), True
        if total and left is None and right is None:
            return total, 0, True
    return max(reserved, total or 0, (left or 0) + (right or 0)), 0, False


@dataclass(frozen=True)
class Reservation:
    owner: str
    receipt: str
    maximum: Limits

    def check_progress(self, raw: dict) -> None:
        """Block a streaming overrun as soon as reported, even before yielding the next token."""
        before, after, _ = _tokens(raw, 0)
        if (reported_price(raw) or 0) > self.maximum.money or before + after > self.maximum.tokens:
            self.settle(raw, complete=False)

    def settle(self, raw: dict | None, *, complete: bool = True) -> Booked:
        """Only return a verified difference. Retain the full unknown component."""
        raw = raw if isinstance(raw, dict) else {}
        price, valid = _price(raw)
        confirmed = price if complete and valid else None
        before, after, counted = _tokens(raw, self.maximum.tokens)
        if not complete:
            before, after = max(before + after, self.maximum.tokens), 0
        charged = confirmed if confirmed is not None else max(price or 0, self.maximum.money)
        breach = charged > self.maximum.money or (not self.maximum.decisions and before + after > self.maximum.tokens)
        uncertain = confirmed is None or (not self.maximum.decisions and not counted)
        if not store.usage.settle(
            self.owner, self.receipt, before, after, charged / DENOMINATOR,
            uncertain=uncertain, breach_day=datetime.now(UTC).date().isoformat() if breach else None,
        ):
            raise BudgetExceeded("Deze reservering is al verwerkt of verwijderd.")
        _track(charged - self.maximum.money)
        if breach:
            raise BudgetExceeded("De AI-dienst heeft een maximum overschreden. Verder gebruik is geblokkeerd.")
        return Booked(input_tokens=before, output_tokens=after, cost_usd=charged / DENOMINATOR)


def reserve(agent: str, *, jev: bool = False) -> Reservation:
    owner = tenancy.user_id()
    cap, maximum = limits(), _maximum(jev)
    kind = "systemone" if jev else {
        "matcher": "matching", "onboarding": "onboarding", "writer": "consolidation",
        "job_gap": "insight", "job_prep": "insight",
        "career_coach": "insight", "admin-test": "admin-test",
    }.get(agent, "documents")
    receipt = "reserved:" + uuid.uuid4().hex
    with store.usage.ledger(owner, writing=True) as ledger:
        # A vote or profile edit may have committed while BEGIN IMMEDIATE
        # waited. Admission predicates can only read during this transaction.
        check = _admission.get()
        if check and not check():
            raise RequestCancelled()
        now = datetime.now(UTC)
        day = now.date().isoformat()
        spent = _today(ledger, day)
        if (ledger.blocked(day) or spent.money + maximum.money > cap.money
                or (jev and spent.decisions >= cap.decisions)
                or (not jev and cap.tokens and spent.tokens + maximum.tokens > cap.tokens)):
            raise BudgetExceeded(STOP)
        ledger.reserve(receipt, agent, kind, now.isoformat(), maximum.money / DENOMINATOR, maximum.tokens)
    _track(maximum.money)
    return Reservation(owner, receipt, maximum)


def reserve_decision() -> Reservation:
    """Distinguish a pre-dispatch denial from a ceiling breach during settlement."""
    try:
        return reserve("jev", jev=True)
    except BudgetExceeded as exc:
        raise AdmissionDenied(str(exc)) from exc


def record_result(usage: dict, kind: str, agent: str) -> None:
    """Non-HTTP adapters return plain usage. Our transports already booked it."""
    if not isinstance(usage, Booked):
        store.record_usage(None, kind, int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0),
                           float(usage.get("cost_usd") or 0), agent=agent)
        if _round.get():
            _track(_money(usage.get("cost_usd") or 0))
