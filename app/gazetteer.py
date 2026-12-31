"""The list of Dutch places: where they are, which have a station, and their districts."""

from __future__ import annotations

import csv
import math
import re
from pathlib import Path


def labelled_place(label: str, places: dict) -> str:
    """Preserve the town in a flattened 'Goes, Zeeland' followed by more prose."""
    if re.match(r"(?:een|heel)\s", label):
        return ""  # 'een locatie in Zeeland' and 'heel Zeeland' are not villages
    locality = re.split(r"[, (/]+zeeland\b", label, maxsplit=1)
    return locality[0] if len(locality) == 2 and locality[0] in places else label


def load_gazetteer(path: Path) -> tuple[dict, set, dict, dict]:
    """Load completely before publishing; missing data leaves manual coordinates usable."""
    places: dict[str, tuple[float, float]] = {}
    rail: set[str] = set()
    districts: dict[str, set[str]] = {}
    labels: dict[str, str] = {}
    try:
        handle = path.open(newline="", encoding="utf-8")
    except FileNotFoundError:
        return places, rail, districts, labels
    with handle:
        for row in csv.DictReader(handle):
            name = (row.get("name") or "").strip().lower()
            if not name:
                continue
            city = (row.get("city") or "").strip().lower()
            if city:
                districts.setdefault(city, set()).add(name)
                continue
            lat, lon = float(row["lat"]), float(row["lon"])
            if not valid_coordinates(lat, lon) or name in places:
                raise ValueError(f"Invalid or duplicate gazetteer place: {name}")
            places[name] = (lat, lon)
            labels[name] = (row.get("label") or "").strip() or name.title()
            if row.get("rail") == "1":
                rail.add(name)
    if not set(districts) <= set(places):
        raise ValueError("Gazetteer district refers to an unknown city")
    return places, rail, districts, labels


def valid_coordinates(lat: float, lon: float) -> bool:
    # 0,0 is what a feed sends when it has no place: a point in the sea, never a workplace.
    return (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180
            and (lat, lon) != (0, 0))


def _core_places(path: Path) -> set[str]:
    """Hand-kept towns. Worldwide text needs these: the full list also holds villages
    named Zurich and America, which must not make a foreign vacancy look Dutch."""
    try:
        with path.open(newline="", encoding="utf-8") as handle:
            return {
                row["name"].strip().lower()
                for row in csv.DictReader(handle)
                if not (row.get("origin") or "").strip() and not (row.get("city") or "").strip()
            }
    except FileNotFoundError:
        return set()
