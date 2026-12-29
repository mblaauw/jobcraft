"""Shared validation for profile and onboarding choices, including the live count."""

from __future__ import annotations

import hashlib
import json

from fastapi import HTTPException
from pydantic import ValidationError

from .. import geo, onboarding


def revision(data: dict | list) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def apply_choices(preferences: dict, form) -> tuple[list[str], bool]:
    try:
        return onboarding.apply_choices(preferences, form)
    except ValidationError as exc:
        raise HTTPException(
            status_code=400, detail="Controleer je salaris, thuiswerkvoorkeur, soort contract en niveau."
        ) from exc


def profile_home(form, previous: dict) -> tuple[dict, str]:
    """Resolve the same proposed location and budgets for the preview and both save routes."""
    original = form.get("original_home")
    if original and original != revision(previous):
        return previous, "home_changed"
    place = " ".join(str(form.get("place") or "").split())
    label = geo.PLACE_LABELS.get(place.lower(), place or "Nog niet ingesteld")
    coords = geo.PLACES.get(place.lower())
    if not coords and place:
        lat = str(form.get("lat") or "").strip()
        lon = str(form.get("lon") or "").strip()
        if lat or lon:
            try:
                coords = (float(lat), float(lon))
            except ValueError:
                coords = None
            if coords is None or not geo.valid_coordinates(*coords):
                raise HTTPException(status_code=400, detail="Vul geldige breedte- en lengtecoördinaten in.")
        # Advanced inputs may still contain the coordinates of the old place.
        if not coords or (label.casefold() != previous["label"].casefold()
                          and coords == (previous["lat"], previous["lon"])):
            return previous, "place"

    def minutes(key: str, maximum: int) -> int:
        try:
            return geo.budget(int(str(form.get(key, previous[key]))), maximum)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Vul hele minuten in voor je reisbereik.") from exc

    bike, transit, car = minutes("bike_minutes", 180), minutes("transit_minutes", 240), minutes("car_minutes", 180)
    return {
        "label": label,
        "lat": coords[0] if coords else 0.0,
        "lon": coords[1] if coords else 0.0,
        "bike_minutes": bike,
        "bike_kind": "fiets" if form.get("bike_kind", previous["bike_kind"]) == "fiets" else "ebike",
        "transit_minutes": transit,
        "car_minutes": car,
        "car_available": car > 0,
        "unlimited": not (car or bike or transit),
    }, ""
