"""Domain logic of the quick start; the router only handles forms and pages."""

from __future__ import annotations

import json
import logging
import re

from . import geo, profile, ranking, reach, runtime, store, systemone
from .ai_budget import record_result
from .preference_models import Wishes
from .profile_sections import public_answer
from .scoring import eligibility, rules, signals, wishes
from .store.jobs import cached_recommendations
from .workflows import _budget_reached

log = logging.getLogger("jobcraft")

# A role someone asked for outweighs incidental keyword matches.
CHOSEN_ROLE_WEIGHT = 4.0
MAX_QUESTIONS = 3
SWIPE_COUNT = 5
ANSWERS_HEADING = profile.ANSWERS_HEADING
ROLES_HEADING = "Gewenste functies"
HOURS = eligibility.HOURS
TRAVEL_CHOICES = (0, 15, 30, 45, 60, 90)
SALARY_CHOICES = (2500, 3000, 3500, 4000, 5000, 6000)
LEVEL_WORDS = {"junior": ["junior", "trainee"], "medior": ["medior"], "senior": ["senior"]}
DEALBREAKERS = (
    ("no_phone_main", "Vooral bellen"),
    ("no_structural_evenings", "Vaste avonden of weekenden"),
    ("no_heavy_physical", "Zwaar lichamelijk werk"),
    ("day_work_only", "Werk dat niet overdag is"),
)


def hours_from_text(text: str) -> str:
    """The hours choice a CV states itself ("28 tot 32 uur"), or "" when it says none."""
    found = re.search(r"(?<!\d)(\d{1,2})\s*(?:tot|-|–)\s*(\d{1,2})\s*uur", text or "")
    if not found:
        return ""
    low, high = sorted((int(found.group(1)), int(found.group(2))))
    # The bucket that holds the most of the stated range.
    overlap = {key: min(high, top) - max(low, bottom) for key, (bottom, top) in HOURS.items() if bottom is not None and top is not None}
    best = max(overlap, key=overlap.__getitem__)
    return best if overlap[best] > 0 else ""


def split_terms(raw: str) -> list[str]:
    return list(dict.fromkeys(term.strip() for term in re.split(r"[,\n;]", raw) if term.strip()))[:15]


def _keywords(role: str) -> list[str]:
    """The whole role plus its distinctive words, so 'Projectleider water' finds both."""
    words = [
        word for word in re.findall(r"[\w-]+", role.lower())
        if len(word) >= 5 and word not in rules.GENERIC_ROLE_WORDS
    ]
    return list(dict.fromkeys([role.lower(), *words]))


def tracks_for(roles: list[str], existing: list[dict]) -> list[dict]:
    known = {track["name"].casefold(): track for track in existing}
    tracks: list[dict] = []
    used = {"overig", *(track["id"] for track in existing)}
    seen = set()
    for role in roles:
        if role.casefold() in seen:
            continue
        seen.add(role.casefold())
        kept = known.get(role.casefold())
        if kept:
            tracks.append(kept)
            continue
        base = re.sub(r"[^a-z0-9]+", "-", role.lower()).strip("-") or "functie"
        slug = base
        suffix = len(tracks) + 1
        while slug in used:
            slug = f"{base}-{suffix}"
            suffix += 1
        used.add(slug)
        tracks.append({"id": slug, "name": role, "weight": CHOSEN_ROLE_WEIGHT, "keywords": _keywords(role)})
    return tracks


def catalogue_count(preferences: dict) -> int:
    """How many new vacancies could fit these choices, including an unsaved home."""
    include = [term for track in preferences["tracks"] for term in rules.track_keywords(track)]
    veto = preferences["keywords"]["veto"]
    requested = preferences["wishes"]
    filters = preferences["hard_filters"]
    check_signals = any(filters.get(key) for key, _label in DEALBREAKERS)
    signal_digest = systemone.signals_digest(preferences=preferences) if check_signals else None
    home = preferences["home"]
    home_key = signals._home_key(home)

    def preview(job):
        text = job["search_text"] or ""
        if include and not any(rules.has_term(term, text) for term in include):
            return False
        if any(rules.has_term(term, text) for term in veto):
            return False
        if check_signals:
            current = job["typed_signals"] and ranking.signals_current(job, signal_digest)
            if rules.signal_adjust(job if current else {}, text, filters) < 0:
                return False
        if requested["contracts"]:
            offered = wishes.contract_types(text)
            if offered and not offered.intersection(requested["contracts"]):
                return False
        if requested["seniority"]:
            level = wishes.seniority_of(job["title"] or "")
            if level and level not in requested["seniority"]:
                return False
        if requested["remote"] != "any" and wishes.remote_adjust(text, requested["remote"])[0] < 0:
            return False
        if not (home["lat"] or home["lon"]):
            return True
        if job["travel_json"] and job["travel_key"] == store.travel_key(home_key, job):
            return not geo.too_far(geo.judge(json.loads(job["travel_json"]), home))
        return not geo.too_far(geo.assess(
            job["location"], job["lat"], job["lon"], job["description"], job["title"], home_settings=home,
        ))

    check_rows = (include or veto or check_signals or requested["contracts"] or requested["seniority"]
                  or requested["remote"] != "any" or home["lat"] or home["lon"])
    return store.count_catalogue(preferences, preview if check_rows else None)


def hours_choice(preferences: dict) -> str:
    hard = preferences["hard_filters"]
    bounds = hard["hours_min"], hard["hours_max"]
    if bounds == (8, 24):  # previously "Tot 24" also imposed an unlabelled minimum
        return "tot24"
    return next((key for key, pair in HOURS.items() if pair == bounds), "any")


def minutes_from(raw: object) -> int:
    return int(str(raw)) if re.fullmatch(r"[0-9]{1,3}", str(raw)) else 0


TRAVEL_MODES = tuple((value, label) for value, label, _ in reach.MODES)
DEFAULT_MODES = ("ebike", "ov")


def modes_from(values: list[str]) -> list[str]:
    modes = [value for value, _ in TRAVEL_MODES if value in values]
    return modes or list(DEFAULT_MODES)


def current_modes(home: dict) -> list[str]:
    return reach.saved_modes(home) or list(DEFAULT_MODES)


def longest_budget(home: dict) -> int:
    return reach.longest(home)


def proposed_home(place: str, minutes: int, modes: list[str]) -> dict | None:
    """Build the same travel settings for previews and saves, without writing either."""
    key = " ".join(place.split()).lower()
    if key not in geo.PLACES:
        return None
    lat, lon = geo.PLACES[key]
    modes = modes_from(modes)
    return {
        "label": geo.PLACE_LABELS[key],
        "lat": lat,
        "lon": lon,
        **reach.budgets(minutes, modes),
        "car_available": "auto" in modes,
    }


def home_from_form(form, previous: dict) -> dict | None:
    """The quick picker shows one maximum. Preserve individual limits until it changes."""
    minutes = minutes_from(form.get("minutes"))
    modes = modes_from(form.getlist("vervoer"))
    proposed = proposed_home(str(form.get("place") or ""), minutes, modes)
    if proposed and (("minutes" not in form and "vervoer" not in form)
                     or (minutes == longest_budget(previous) and set(modes) == set(current_modes(previous)))):
        return previous | {key: proposed[key] for key in ("label", "lat", "lon")}
    return proposed


def save_home(place: str, minutes: int, modes: list[str]) -> bool:
    home = proposed_home(place, minutes, modes)
    if not home:
        return False
    preferences = profile.read_preferences()
    if preferences["home"] != home:
        preferences["home"] = home
        profile.write_preferences(preferences)
        from .web_helpers import refresh_travel_for_page

        refresh_travel_for_page()
    return True


def _reachable(rows: list) -> list:
    """Resolve missing estimates before showing a card, including a resumed queue after a move."""
    home = geo.home()
    return [row for row in signals.prepare_travel(rows) if not geo.too_far(signals.travel_of(row, home))]


def pick_swipes() -> list[int]:
    """The best fits with different employers, plus a few further down for contrast."""
    candidates = store.list_jobs_page(store.WEB_WALK_LIMIT, 0, "new", sort="rank", within_travel=True,
                                      only_unvoted=True)
    rows = _reachable(candidates)
    top = max(SWIPE_COUNT - 3, 1)
    chosen: list = []
    seen: set[str] = set()

    def take(candidates, amount: int) -> None:
        for row in candidates:
            if len(chosen) >= amount:
                return
            company = (row["company"] or "").casefold()
            first_word = (row["title"] or "").casefold().split(" ")[0]
            if company in seen or first_word in seen or row in chosen:
                continue
            seen.update(item for item in (company, first_word) if item)
            chosen.append(row)

    take(rows, top)
    take(rows[len(rows) // 3 :], SWIPE_COUNT)
    if len(chosen) < SWIPE_COUNT:  # A small catalogue: variety matters less than having enough.
        seen.clear()
        take(rows, SWIPE_COUNT)
    return [row["id"] for row in chosen]


def swipe_queue() -> list[int]:
    try:
        ids = [int(item) for item in json.loads(store.meta_get("start_swipe") or "[]")]
        return [row["id"] for row in _reachable(cached_recommendations(ids))]
    except (TypeError, ValueError):
        return []


def exchanges_saved() -> list[dict]:
    try:
        return list(json.loads(store.meta_get("start_questions") or "[]"))
    except (TypeError, ValueError):
        return []


def question_prompt(exchanges: list[dict]) -> str:
    """Only confirmed public profile text, public wishes and public vacancy titles."""
    exchanges = [
        {"question": public_answer(item["question"]), "answer": public_answer(item["answer"] or "")}
        for item in exchanges
    ]
    votes = store.list_votes()
    titles = {
        "ja": [row["title"] for row in votes["up"]][:10],
        "nee": [row["title"] for row in votes["down"]][:10],
    }
    return (
        "## Profiel\n"
        f"{profile.read_public_excerpt(4000) or '(nog leeg)'}\n\n"
        "## Keuzes\n"
        f"{json.dumps(profile.public_preferences(profile.read_preferences()), ensure_ascii=False)}\n\n"
        "## Reacties op vacatures (alleen titels)\n"
        f"{json.dumps(titles, ensure_ascii=False)}\n\n"
        "## Eerdere vragen en antwoorden\n"
        f"{json.dumps(exchanges, ensure_ascii=False)}\n\n"
        "Stel nu de volgende vraag."
    )


def ask_next(exchanges: list[dict]) -> str:
    """Generate the next question, returning empty text when the AI is unavailable or the budget is spent."""
    manager = runtime.manager
    if manager is None or manager.client is None or _budget_reached():
        return ""
    try:
        text, usage = manager.generate(question_prompt(exchanges), agent="onboarding")
    except Exception as exc:
        log.warning("start question failed: %s", type(exc).__name__)
        return ""
    record_result(usage, "onboarding", "onboarding")
    question = " ".join(text.split())[:400]
    return question


def _words(raw: object) -> list[str]:
    return split_terms(str(raw or ""))


def save_roles(roles: list[str], changed: bool, note: str) -> None:
    """Keep the public profile in sync when the last selected role is removed."""
    text = ", ".join(roles) or "Staat nog open."
    sections = profile.split_sections(profile.read_profile())
    found = [part for part in sections if not part["private"] and not part["conversation"]
             and part["heading"].casefold() == ROLES_HEADING.casefold()]
    if not found:
        if roles or changed or not profile.profile_exists():
            profile.merge_sections({ROLES_HEADING: text}, note=note)
        return
    # Replace the public choices once. Keep private subsections from every copy.
    hidden = [profile.partition_body(part["text"], skip=(profile.ANSWERS_HEADING.casefold(),))[1] for part in found]
    body = "\n\n".join([text, *filter(None, hidden)])
    if len(found) == 1 and found[0]["text"] == body:
        return
    found[0]["text"] = body
    remaining = [part for part in sections if part is found[0] or part not in found]
    profile.write_profile(profile.join_sections(remaining), note=note)


def apply_choices(preferences: dict, form) -> tuple[list[str], bool]:
    """Write the choices from a form into preferences; returns the roles and whether they changed.

    Shared by the quick start and Wat ik zoek, so both always mean the same thing.
    """
    roles = _words(form.get("roles"))
    tracks = tracks_for(roles, preferences["tracks"])
    roles = [track["name"] for track in tracks]
    tracks_changed = [t["name"] for t in preferences["tracks"]] != roles
    preferences["tracks"] = tracks
    low, high = HOURS.get(str(form.get("hours") or "any"), HOURS["any"])
    filters = preferences["hard_filters"]
    filters.update(hours_min=low, hours_max=high)
    for key, _label in DEALBREAKERS:
        filters[key] = form.get(key) == "1"
    salary = str(form.get("salary") or "")
    preferences["wishes"] = Wishes.model_validate({
        "salary_min": salary or None,
        "remote": str(form.get("remote") or "any"),
        "contracts": [str(item) for item in form.getlist("contract")],
        "seniority": [str(item) for item in form.getlist("seniority")],
    }).model_dump()
    if "likes" in form:  # Wat ik zoek shows learned and typed words together, so it edits both
        _keep_weighted(preferences, "likes", ("keywords", "boost"), _words(form.get("likes")))
        _keep_weighted(preferences, "dislikes", ("keywords", "veto"), _words(form.get("veto")))
    else:  # the quick start only shows the typed words
        preferences["keywords"]["veto"] = _words(form.get("veto"))
    return roles, tracks_changed


def _keep_weighted(preferences: dict, tagged: str, plain: tuple[str, str], words: list[str]) -> None:
    """Words learned in interviews keep their weight; new words become plain keywords."""
    wanted = {word.lower(): word for word in words}
    preferences[tagged] = [item for item in preferences.get(tagged) or [] if str(item.get("tag") or "").lower() in wanted]
    known = {str(item.get("tag") or "").lower() for item in preferences[tagged]}
    group, key = plain
    preferences[group][key] = [word for low, word in wanted.items() if low not in known]


def choices_context(preferences: dict) -> dict:
    """What the wishes form needs to show the current choices."""
    return {
        "roles": ", ".join(track["name"] for track in preferences["tracks"]),
        "likes": ", ".join([str(item.get("tag")) for item in preferences.get("likes") or []] + preferences["keywords"]["boost"]),
        "veto": ", ".join([str(item.get("tag")) for item in preferences.get("dislikes") or []] + preferences["keywords"]["veto"]),
        "hours_choice": hours_choice(preferences),
        "salary_choices": SALARY_CHOICES,
        "dealbreakers": DEALBREAKERS,
        "count": catalogue_count(preferences),
    }
