"""Wishes the deterministic ranker handles: changing one is free and instant.

These never reach a prompt or a verdict digest. A vacancy that does not mention
something is never penalised for it.
"""

from __future__ import annotations

import re

_NUMBER = r"(?:\d{1,3}(?:[.,]\d{3})+|\d{3,6})(?!\d)"
_EUR_AMOUNT = re.compile(rf"eur(?:o)?\s*({_NUMBER})(?:[.,]\d{{2}})?")
_EURO_AMOUNT = re.compile(rf"€\s*({_NUMBER})(?:[.,]\d{{2}})?")
_SUFFIX_AMOUNT = re.compile(rf"\b({_NUMBER})(?:[.,]\d{{2}})?\s+eur(?:o)?\b")
_FROM_ONLY = re.compile(r"(?:vanaf|minimaal|ten minste|starting (?:at|from))\s*$")
_FULL_REMOTE = re.compile(r"\b(?:volledig (?:remote|thuis)|100% (?:remote|thuis)|fully remote|remote[- ]first)\b")
_HYBRID = re.compile(r"\b(?:hybride?|deels thuis|thuiswerk\w*|gedeeltelijk thuis|remote|vanuit huis|work from home)\b")
_ONSITE = re.compile(r"\b(?:geen thuiswerk\w*|(?:alleen|volledig|100%) op (?:kantoor|locatie)|on[- ]?site)\b")
_CONTRACTS = {
    "vast": re.compile(r"\b(?:vast (?:contract|dienstverband)|vaste (?:aanstelling|baan|contract)|permanent (?:contract|position))\b"),
    "tijdelijk": re.compile(r"\b(?:tijdelijk\w*|jaarcontract|bepaalde tijd|detachering|fixed[- ]term|temporary)\b"),
    "freelance": re.compile(r"\b(?:freelance\w*|zzp\w*|interim\w*|contractor)\b"),
    "stage": re.compile(r"\b(?:stage\w*|bijbaan|traineeship)\b"),
}
_SENIORITY = {
    "senior": re.compile(r"\b(?:senior|sr\.?|lead|principal)\b"),
    "medior": re.compile(r"\b(?:medior)\b"),
    "junior": re.compile(r"\b(?:junior|jr\.?|starter|trainee)\b"),
}
YEAR_TO_MONTH = 12.96  # Dutch yearly pay usually includes holiday pay and a thirteenth month
# "€ 3.000 - 4.000" and "€ 3000 tot 4000": the upper amount often has no euro sign of its own.
_RANGE_END = re.compile(
    rf"\s*(?:,-)?\s*(?:bruto\s+)?(?:-|–|tot en met|tot maximaal|tot|t/m|en maximaal|en)\s*({_NUMBER})(?!%)"
)
# A training budget or a bonus is money, but not what the job pays a month.
_ALLOWANCE = r"(?:\w*budget|\w*bonus|(?:reiskosten|thuiswerk|onkosten|internet|telefoon)\w*vergoeding)"
_ALLOWANCE_HINT = re.compile("budget|bonus|vergoeding|waarde", re.I)
_NOT_PAY_BEFORE = re.compile(
    # Only when the amount belongs to that word: "opleidingsbudget van € 2.000", "bonus: € 500".
    # Not "onze bonusregeling en een salaris van € 3.500".
    rf"(?:{_ALLOWANCE}|ter waarde van)"
    r"(?:\s+(?:van|tot|is|bedraagt|maximaal|minimaal|max\.?|wel|ter|waarde|à))*\s*[:=(]?\s*$",
    re.I,
)
_NOT_PAY_AFTER = re.compile(rf"(?:,-)?\s+(?:aan\s+|als\s+)?{_ALLOWANCE}\b", re.I)
_PER_YEAR_AFTER = re.compile(r"(?:[.,]\d{2}|,-)?\s*(?:bruto\s+|netto\s+)?(?:per jaar|p/j|jaarlijks|eenmalig)")

_HOUR_VALUE = r"\d{1,2}(?:[.,]\d{1,2})?"
# "en" only expresses a range after "tussen". In "schaal 11 en 36 uur" only 36 is a duration.
HOURS = re.compile(
    rf"\b(?:(?:tussen|between)\s+({_HOUR_VALUE})\s+(?:en|and)\s+|"
    rf"minimaal\s+({_HOUR_VALUE})\s*uur\s+(?:en|tot)\s+maximaal\s+|"
    rf"({_HOUR_VALUE})\s*(?:-|–|tot|to|à)\s*)?({_HOUR_VALUE})\s*(?:uur|uren|hours)\b", re.I
)
# New source rows can carry a normalized range, so old rows and their indexed
# filters do not need a rewrite when we learn additional ways to state a week.
_SOURCE_HOURS = re.compile(
    rf"\b(?:(?:tussen|between)\s+({_HOUR_VALUE})\s*(?:uur\s+)?(?:en|and)\s+|"
    rf"minimaal\s+({_HOUR_VALUE})\s*uur\s+(?:en|tot)\s+maximaal\s+|"
    rf"({_HOUR_VALUE})\s*(?:uur\s*)?(?:[-–—\u2011\u2212]|tot(?: en met)?|to|à|t/m)\s*)?"
    rf"({_HOUR_VALUE})\s*(?:uur|uren|hours|hrs?|[uh])\b", re.I
)
_WEEK_AFTER = re.compile(r"\s*(?:per\s+(?:werk)?week|p\.?\s?/?\s?w\b|/\s*week|in de week|per wk)", re.I)
_STATED_WEEK = re.compile(_WEEK_AFTER.pattern + r"\b", re.I)
_CLOCK_BEFORE = re.compile(r"\b(?:werktijden|openingstijden|om)\s*:?\s*$", re.I)
_CLOCK_RANGE = re.compile(r"\b(?:van|tussen|from|between)\s+$", re.I)
# "bij 36 uur" and "op basis van 36 uur" say what a salary is counted on, not what the job is.
_NOT_JOB_HOURS_BEFORE = re.compile(
    r"(?:binnen|within|na|elke|iedere|every|om de|per|bij|basis van|o\.b\.v\.|gebaseerd op)\s+(?:een\s+)?$", re.I
)
_NOT_JOB_HOURS_AFTER = re.compile(
    r"\s*(?:per\s+(?:dag|etmaal|maand|jaar)|bereikbaar|beschikbaar|service|reactie|open|van tevoren|vooraf|training|opleiding|cursus)",
    re.I,
)


def is_pay_context(text: str, start: int, end: int) -> bool:
    """Keep the same rule for salary facts, score adjustments and hard exclusions."""
    before = text[max(0, start - 60) : start]
    return not ((_ALLOWANCE_HINT.search(before) and _NOT_PAY_BEFORE.search(before))
                or _NOT_PAY_AFTER.match(text, end))


def monthly_salary(text: str, *, include_starting: bool = False, normalized: bool = False) -> float | None:
    """Top monthly pay. A starting figure alone doesn't establish an upper limit."""
    text = (text or "") if normalized else (text or "").lower()
    if "€" not in text and "eur" not in text:
        return None
    best = None
    # A literal prefix lets the regex engine skip directly to € in long listings.
    matches = list(_EURO_AMOUNT.finditer(text))
    if "eur" in text:
        # A regex beginning with a word boundary scans every character even
        # for ordinary words ending in -eur. Find the literal, then check it.
        for match in _EUR_AMOUNT.finditer(text):
            prior = text[match.start() - 1] if match.start() else ""
            if not prior.isalnum() and prior != "_":
                matches.append(match)
        if " eur" in text:
            matches.extend(_SUFFIX_AMOUNT.finditer(text))
    for match in matches:
        before = text[max(0, match.start() - 60) : match.start()]
        if not is_pay_context(text, match.start(), match.end()):
            continue
        amounts = [match.group(1)]
        upper = _RANGE_END.match(text, match.end())
        if upper:
            amounts.append(upper.group(1))
        elif not include_starting and _FROM_ONLY.search(before):
            continue
        yearly_small = bool(_PER_YEAR_AFTER.match(text, (upper or match).end()))
        for raw in amounts:
            amount = float(re.sub(r"[.,]", "", raw))
            if 20000 <= amount <= 300000:
                amount /= YEAR_TO_MONTH
            elif yearly_small:
                continue  # "€ 2.000 per jaar" is an allowance
            if 1500 <= amount <= 20000:
                best = max(best or 0.0, amount)
    return best


def _hours(match: re.Match) -> list[float]:
    return [float(number.replace(",", ".")) for number in match.groups() if number]


def working_hours(text: str, *, extended: bool = False) -> re.Match | None:
    """The hours of the job itself: the first figure said to be per week, else the first that
    can be. Not "binnen 24 uur reactie", "24 uur per dag bereikbaar" or "bij 36 uur"."""
    lower = text.lower()
    if not extended and "uur" not in lower and "uren" not in lower and "hours" not in lower:
        return None
    possible = None
    for match in (_SOURCE_HOURS if extended else HOURS).finditer(text):
        after = text[match.end() : match.end() + 24]
        before = text[max(0, match.start() - 48) : match.start()]
        highest = max(_hours(match))
        if not 1 <= highest <= 60 or _NOT_JOB_HOURS_BEFORE.search(before) or _NOT_JOB_HOURS_AFTER.match(after):
            continue
        if re.search(r"\d[:.]\s*$", before):  # 09:30 uur
            continue
        weekly = bool(_WEEK_AFTER.match(after)) or "werkweek" in before.lower()
        contract = re.search(r"\b(?:contract|arbeidsovereenkomst|aanstelling|dienstverband|werkweek)\s*(?:van|voor)?\s*$", before, re.I)
        clock = match[1] or _CLOCK_BEFORE.search(before) or (match[3] and _CLOCK_RANGE.search(before))
        if extended and match.group()[-1].lower() in ("u", "h"):
            clock = True  # A bare "om 17u" is a time of day.
        if not weekly and not contract and highest <= 24 and clock:
            continue  # "Werktijden van 9 tot 17 uur" says nothing about weekly hours.
        if not weekly and re.search(r"\.\d{2}\b", match.group()):  # 09.30 uur
            continue
        if highest > 40 and not weekly:
            continue  # "45 uur per week" is a working week; a bare "56 uur" is something else
        if weekly:
            return match
        possible = possible or match
    return possible


def stated_week(value: object) -> str:
    """Schema.org workHours can also describe shifts. Require a weekly duration."""
    if not isinstance(value, str):
        return ""
    match = working_hours(value, extended=True)
    if not match or not _STATED_WEEK.match(value, match.end()):
        return ""
    numbers = sorted(_hours(match))
    if numbers[0] < 1:
        return ""
    return ("-".join(f"{n:g}" for n in dict.fromkeys(numbers)) + " uur").replace(".", ",")


def hours_range(text: str, *, extended: bool = False) -> tuple[float, float] | None:
    """(fewest, most) hours a week the vacancy offers."""
    match = working_hours(text, extended=extended)
    if not match:
        return None
    numbers = sorted(_hours(match))
    return numbers[0], numbers[-1]


def contract_types(text: str) -> set[str]:
    return {name for name, pattern in _CONTRACTS.items() if pattern.search(text)}


def seniority_of(title: str) -> str | None:
    lowered = (title or "").lower()
    return next((name for name, pattern in _SENIORITY.items() if pattern.search(lowered)), None)


def adjust(text: str, title: str, wishes: dict | None) -> tuple[float, list[str]]:
    pay = monthly_salary(text) if (wishes or {}).get("salary_min") else None
    return score_wishes(text, title, wishes, pay)


def score_wishes(text: str, title: str, wishes: dict | None, pay: float | None) -> tuple[float, list[str]]:
    wishes = wishes or {}
    delta = 0.0
    notes: list[str] = []

    minimum = wishes.get("salary_min")
    if minimum:
        if pay is not None and pay < minimum:
            delta -= 12.0
            notes.append("salaris onder je wens")
        elif pay is not None:
            delta += 3.0
            notes.append("salaris past")

    remote_delta, remote_notes = remote_adjust(text, wishes.get("remote") or "any")
    delta += remote_delta
    notes.extend(remote_notes)

    wanted = set(wishes.get("contracts") or [])
    offered = contract_types(text) if wanted else set()
    if offered:
        if offered & wanted:
            delta += 3.0
        else:
            delta -= 6.0
            notes.append("ander soort contract")

    levels = set(wishes.get("seniority") or [])
    level = seniority_of(title) if levels else None
    if level:
        if level in levels:
            delta += 4.0
        else:
            delta -= 8.0
            notes.append(f"niveau {level}")
    return delta, notes


def remote_kind(text: str) -> str:
    if _ONSITE.search(text):
        return "Op locatie"
    if _FULL_REMOTE.search(text):
        return "Volledig thuis"
    return "Deels thuis" if _HYBRID.search(text) else ""


def remote_adjust(text: str, remote: str) -> tuple[float, list[str]]:
    delta = 0.0
    notes: list[str] = []
    if remote == "onsite":
        if _FULL_REMOTE.search(text):
            delta -= 8.0
            notes.append("volledig thuiswerk")
        elif _ONSITE.search(text):
            delta += 6.0
            notes.append("op locatie")
    elif remote in ("remote", "hybrid"):
        if _ONSITE.search(text):
            delta -= 8.0
            notes.append("geen thuiswerk")
        elif _FULL_REMOTE.search(text):
            delta += 6.0
            notes.append("volledig thuis mogelijk")
        elif _HYBRID.search(text):
            delta += 6.0 if remote == "hybrid" else 2.0
            notes.append("deels thuis mogelijk")
    return delta, notes
