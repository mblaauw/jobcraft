"""The same control means the same thing in the same place on every screen."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup

from app import config

SCREENS = {
    "_judge.html": ("ja", "nee"),  # Vandaag: vijf voor vandaag
    "jobs_swipe.html": ("up", "down"),  # Vacatures: één voor één
    "start_swipe.html": ("ja", "nee"),  # Snelle start
}


def test_yes_comes_before_no_with_the_same_words_everywhere():
    for name, (yes, no) in SCREENS.items():
        html = (config.BASE_DIR / "app" / "templates" / name).read_text()
        buttons = re.findall(r'<button[^>]*value="(\w+)"[^>]*>(?:\{\{[^}]*\}\})?([^<]*)</button>', html)
        answers = {value: label.strip() for value, label in buttons}
        assert [value for value, _ in buttons if value in (yes, no)] == [yes, no], name
        assert (answers[yes], answers[no]) == ("Interessant", "Minder passend"), name


def test_only_the_deepest_menu_item_marks_the_page_you_are_on(client):
    from test_auth_events import _bootstrap_password, _full_app_client

    admin = _full_app_client("admin", _bootstrap_password("admin"))
    for path, label in (("/admin/ai", "AI"), ("/admin", "Overzicht"), ("/admin/instellingen", "Instellingen")):
        page = BeautifulSoup(admin.get(path).text, "html.parser")
        current = [link.get_text(strip=True) for link in page.select('.rail-nav a[aria-current="page"]')]
        assert current == [label], (path, current)
        if path == "/admin/ai":
            assert page.select_one('.status-tabs [aria-current="page"]').get_text(strip=True) == "Modellen"


def test_stylesheet_uses_fewer_raw_pixel_lines_than_audited_baseline():
    css = (config.BASE_DIR / "app/static/app.css").read_text()
    assert sum("px" in line for line in css.splitlines()) < 507
