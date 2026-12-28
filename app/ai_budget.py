"""One owner and UTC admission day per paid wire attempt, including retries.

The provider must enforce the configured per-call ceilings across all routed
models. Reserve the full ceilings durably before sending. A timeout, abandoned
stream or crash never frees money whose disposition is unknown.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal, InvalidOperation

from . import store, tenancy

DENOMINATOR = 1_000_000_000
STOP = "De daglimiet voor AI biedt geen ruimte voor deze aanvraag."
INVALID = "De AI-limieten zijn niet veilig ingesteld. Controleer de maxima per aanvraag."


class BudgetExceeded(RuntimeError):
    """No provider call may start."""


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
    return Limits(_money(os.getenv("MATCH_DAILY_BUDGET_USD", "0.50"), setting=True),
                  _count(os.getenv("AI_DAILY_TOKEN_LIMIT", "500000")),
                  _count(os.getenv("SYSTEMONE_DAILY_LIMIT", "80")))


def _maximum(jev: bool) -> Limits:
    money = _money(os.getenv("SYSTEMONE_MAX_CALL_USD" if jev else "LLM_MAX_CALL_USD"), setting=True)
    tokens = 0 if jev else _count(os.getenv("LLM_MAX_CALL_TOKENS"))
    if not jev and tokens == 0:
        raise BudgetExceeded(INVALID)
    return Limits(money, tokens, int(jev))


def answer_room(request: str) -> int:
    """Tokens left for the answer: the ceiling per call covers the prompt as well.

    Zero when the prompt alone passes the ceiling however generously it is counted: that
    call would be paid, thrown away and stop the account for the day. Otherwise never
    less than a quarter of the ceiling, since the count is an estimate."""
    # shortcut: characters per token are guessed (4 likely, 6 at best), use a tokenizer if the margin gets tight
    ceiling = _maximum(False).tokens
    if len(request) // 6 >= ceiling:
        return 0
    return max(ceiling - len(request) // 4, ceiling // 4)


def configured(jev: bool = False) -> bool:
    try:
        cap, maximum = limits(), _maximum(jev)
        return cap.money >= maximum.money and (not cap.tokens or cap.tokens >= maximum.tokens)
    except BudgetExceeded:
        return False


def _today(con, owner: str, day: str) -> Limits:
    money = tokens = decisions = 0
    for row in con.execute(
        "SELECT kind, cost_usd, input_tokens, output_tokens FROM usage_log WHERE owner=? AND created_at>=?",
        (owner, day),
    ):
        money += _money(row["cost_usd"])
        if row["kind"] == "systemone":
            decisions += 1
        else:
            tokens += _count(row["input_tokens"]) + _count(row["output_tokens"])
    return Limits(money, tokens, decisions)


def _blocked(con, owner: str, day: str) -> bool:
    return bool(con.execute("SELECT 1 FROM user_meta WHERE owner=? AND key='ai_ceiling_breach' AND value>=?",
                            (owner, day)).fetchone())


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
        with store.connect() as con:
            if _blocked(con, owner, day):
                return True
            used = _today(con, owner, day)
        if jev:
            if os.getenv("SYSTEMONE_MAX_CALL_USD") is None:
                return used.money >= cap.money
            return used.money + _maximum(True).money > cap.money
        if os.getenv("LLM_MAX_CALL_USD") is not None or os.getenv("LLM_MAX_CALL_TOKENS") is not None:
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
        confirmed = complete and valid and price is not None
        before, after, counted = _tokens(raw, self.maximum.tokens)
        if not complete:
            before, after = max(before + after, self.maximum.tokens), 0
        charged = price if confirmed else max(price or 0, self.maximum.money)
        breach = charged > self.maximum.money or (not self.maximum.decisions and before + after > self.maximum.tokens)
        uncertain = not confirmed or (not self.maximum.decisions and not counted)
        with store.connect() as con:
            result = con.execute(
                "UPDATE usage_log SET session_id=?,input_tokens=?,output_tokens=?,cost_usd=? "
                "WHERE owner=? AND session_id=?",
                ("unconfirmed" if uncertain else None, before, after, charged / DENOMINATOR, self.owner, self.receipt),
            )
            if result.rowcount != 1:
                raise BudgetExceeded("Deze reservering is al verwerkt of verwijderd.")
            if breach:
                con.execute(
                    "INSERT OR REPLACE INTO user_meta(owner,key,value) VALUES(?,'ai_ceiling_breach',?)",
                    (self.owner, datetime.now(UTC).date().isoformat()),
                )
        if breach:
            raise BudgetExceeded("De AI-dienst heeft een maximum overschreden. Verder gebruik is geblokkeerd.")
        return Booked(input_tokens=before, output_tokens=after, cost_usd=charged / DENOMINATOR)


def reserve(agent: str, *, jev: bool = False) -> Reservation:
    owner = tenancy.user_id()
    cap, maximum = limits(), _maximum(jev)
    kind = "systemone" if jev else {
        "matcher": "matching", "onboarding": "onboarding", "writer": "consolidation",
        "interviewer": "interview", "job_gap": "insight", "job_prep": "insight",
        "career_coach": "insight", "admin-test": "admin-test",
    }.get(agent, "documents")
    receipt = "reserved:" + uuid.uuid4().hex
    with store.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        now = datetime.now(UTC)
        day = now.date().isoformat()
        spent = _today(con, owner, day)
        if (_blocked(con, owner, day) or spent.money + maximum.money > cap.money
                or (jev and spent.decisions >= cap.decisions)
                or (not jev and cap.tokens and spent.tokens + maximum.tokens > cap.tokens)):
            raise BudgetExceeded(STOP)
        con.execute(
            "INSERT INTO usage_log(owner,session_id,agent,kind,created_at,cost_usd,input_tokens,output_tokens)"
            " VALUES(?,?,?,?,?,?,?,0)",
            (owner, receipt, agent, kind, now.isoformat(), maximum.money / DENOMINATOR, maximum.tokens),
        )
    return Reservation(owner, receipt, maximum)


def record_result(usage: dict, kind: str, agent: str) -> None:
    """Non-HTTP adapters return plain usage. Our transports already booked it."""
    if not isinstance(usage, Booked):
        store.record_usage(None, kind, int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0),
                           float(usage.get("cost_usd") or 0), agent=agent)
