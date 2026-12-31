"""Profile text as people read it: safe, formatted, without interview bookkeeping."""


from app import profile_view


def test_markdown_becomes_readable_html_and_stays_safe():
    html = str(profile_view.render("**Label.** Tekst <b>los</b>\n\n1. Een\n2. Twee\n\n- Punt"))
    assert "<strong>Label.</strong>" in html and "&lt;b&gt;los&lt;/b&gt;" in html
    assert "<ol><li>Een</li><li>Twee</li></ol>" in html and "<ul><li>Punt</li></ul>" in html


def test_a_long_run_with_dots_becomes_its_own_list():
    html = str(profile_view.render("- Loopbaan: verkoper · gids · docent"))
    assert "Loopbaan:<ul><li>verkoper</li><li>gids</li><li>docent</li></ul>" in html


def test_interview_references_are_left_out():
    html = str(profile_view.render("- Buiten werken (vraag 8, 9 — love), niet zwaar."))
    assert "vraag" not in html and "Buiten werken, niet zwaar." in html


def test_a_teaser_skips_the_label_and_keeps_points_apart():
    text = "**Vastgelegde feiten.**\n\n- Opleiding: BBA\n- Loopbaan: a · b · c"
    assert profile_view.teaser(text) == "Opleiding: BBA; Loopbaan: a, b, c"
    assert profile_view.teaser("woord " * 80).endswith(" …")


def test_one_part_of_the_profile_can_be_changed_on_its_own(client):
    from app import profile, store

    profile.write_profile("## Kern\nOud feit.\n\n## Werkvoorkeuren\nBuiten werken.\n", "test")
    page = client.get("/profile?tab=cv").text
    assert 'action="/profile/sectie"' in page and "data-autogrow" in page
    answer = client.post("/profile/sectie", data={"heading": "Kern", "text": "Nieuw feit.\r\n- Een punt"}, follow_redirects=False)
    assert answer.status_code == 303
    sections = {item["heading"]: item["text"] for item in profile.split_sections(profile.read_profile())}
    assert sections["Kern"].strip() == "Nieuw feit.\n- Een punt"
    assert sections["Werkvoorkeuren"].strip() == "Buiten werken."
    assert any("aangepast: Kern" in (row["note"] or "") for row in store.list_profile_versions(5))
    assert client.post("/profile/sectie", data={"heading": "Bestaat niet", "text": "x"}).status_code == 404


PASTED = """# CV 2026 — vollediger tekst

Status: voorstel.

---

## Werkervaring
### JUN 2024 – HEDEN — Adviseur | Voorbeeldbedrijf, Utrecht

- Begeleidt klanten bij vragen over installatie,
  inclusief urgente storingen.

*Optionele zin.*

## Interesses
Natuur · Muziek · Culturen

# 1. Wat is toegevoegd

| Sectie | Bron |
|---|---|
| Over mij | dossier |

# 4. Nog te bevestigen

- Nummer +351 900 000 000?
"""


def test_a_pasted_cv_keeps_its_role_lines_tables_and_parts():
    from app import profile

    sections = profile.split_sections(PASTED)
    assert [item["heading"] for item in sections] == ["", "Werkervaring", "Interesses", "1. Wat is toegevoegd", "4. Nog te bevestigen"]
    assert "Status: voorstel." in sections[0]["text"] and "Wat is toegevoegd" not in sections[2]["text"]
    work = str(profile_view.render(sections[1]["text"]))
    assert '<h3 class="profile-sub">JUN 2024 – HEDEN — Adviseur | Voorbeeldbedrijf, Utrecht</h3>' in work
    assert "<li>Begeleidt klanten bij vragen over installatie, inclusief urgente storingen.</li>" in work
    assert "<em>Optionele zin.</em>" in work and "---" not in str(profile_view.render(sections[0]["text"]))
    table = str(profile_view.render(sections[3]["text"]))
    assert "<th>Sectie</th>" in table and "<td>dossier</td>" in table and "|" not in table


def test_writing_one_part_back_keeps_the_other_headings_as_they_were(tmp_path, monkeypatch):
    from app import profile

    monkeypatch.setattr(profile, "read_profile", lambda: PASTED)
    written = {}
    monkeypatch.setattr(profile, "write_profile", lambda text, note: written.update(text=text))
    profile.merge_sections({"Interesses": "Natuur"}, note="test")
    assert "\n# 1. Wat is toegevoegd\n" in written["text"] and "## Interesses\nNatuur" in written["text"]


def test_the_profile_warns_about_contact_details_notes_and_lost_parts():
    from app import profile_check

    before = "# Profiel\n\n## Kern\nFeit.\n\n## Zoekprofiel\nGroen.\n\n## Privé\n+31 6 12345678\n"
    titles = [item["title"] for item in profile_check.warnings(PASTED, before)]
    assert titles == [
        "Contactgegevens staan in je openbare profiel",
        "Werkaantekeningen worden gelezen als feiten over jou",
        "Bij je laatste wijziging zijn onderdelen weggevallen",
    ]
    assert profile_check.warnings(before, before) == []
    # A period or a pay range is no phone number: warn only where the button would take something out.
    periods = "## Werkervaring\n2014 - 2019 Roostermaker\nSalaris 2800 - 3400\n01-2014 - 03-2019 Planner\n"
    assert profile_check.warnings(periods, periods) == [] and profile_check.contact_apart(periods)[0] == periods
    for contact in ("06.12.34.56.78", "linkedin.com/in/voorbeeld", "naam@voorbeeld.test"):
        text = f"## Werkervaring\nBereikbaar via {contact}\n"
        assert profile_check.warnings(text, text) and profile_check.contact_apart(text)[0] != text


def test_every_background_task_has_a_name_an_administrator_can_read():
    from app import main, tasks  # noqa: F401  importing the app registers every handler
    from app.routers import pages

    # Only the app's own: other tests register throwaway kinds in the same process.
    own = {kind for kind, run in tasks._HANDLERS.items() if run.__module__.startswith("app.")}
    assert own and own <= set(pages.TASK_LABELS)


def test_profile_tabs_still_work_after_a_rejected_form(client):
    page = client.post("/profile/save", data={"content": "te kort"})
    assert 'href="/profile?tab=cv"' in page.text and 'href="?tab=' not in page.text
    moved = client.post("/profile/contact-apart", follow_redirects=False)
    assert moved.headers["location"] == "/profile?tab=cv&saved=contact#overzicht"  # the tab that shows the message


def test_notes_move_out_of_the_profile_and_lost_parts_come_back():
    from app import profile, profile_check

    apart, moved = profile_check.notes_apart(PASTED)
    sections = {item["heading"]: item["text"] for item in profile.split_sections(apart)}
    assert "1. Wat is toegevoegd" not in sections and "Open vragen" not in sections
    assert "### 1. Wat is toegevoegd" in moved and "+351" in moved
    assert "+351" not in profile.public_excerpt(apart, 20000)
    assert profile_check.lost(apart, PASTED) == []
    before = "## Kern\nFeit.\n\n## Zoekprofiel\nGroen.\n"
    back = profile_check.lost_back(apart, before)
    headings = [item["heading"] for item in profile.split_sections(back)]
    assert headings[-2:] == ["Kern", "Zoekprofiel"] and "Werkervaring" in headings
    assert profile_check.warnings(back, before) == []


def test_the_one_click_fixes_save_a_new_version(client, monkeypatch):
    from app import profile

    profile.write_profile("## Kern\nFeit.\n\n## Zoekprofiel\nGroen.\n", "test")
    client.post("/profile/save", data={"content": PASTED})
    from app import private_notes

    page = client.get("/profile?tab=cv").text
    assert 'action="/profile/onderdelen-terug"' in page and 'action="/profile/aantekeningen-apart"' in page
    client.post("/profile/aantekeningen-apart")
    assert 'action="/profile/onderdelen-terug"' in client.get("/profile?tab=cv").text  # still known after a small fix
    client.post("/profile/onderdelen-terug")
    assert "Bij je laatste wijziging" not in client.get("/profile?tab=cv").text
    text = profile.read_profile()
    assert "## Kern\nFeit." in text and "Nog te bevestigen" not in text and "+351" not in text
    assert "### 4. Nog te bevestigen" in private_notes.load()["text"]
    assert "Nog te bevestigen" in client.get("/profile?tab=notities").text


def test_the_page_names_what_keeps_profile_text_from_ai(client):
    from bs4 import BeautifulSoup

    from app import cv_model, profile
    from app.profile_sections import unread

    text = ("## Kern\nPlanner.\n- Privéklanten geadviseerd\n- Tien jaar\n\n## Werkervaring\n### 2019 — Adviseur privébankieren | ING\n- Sponsors\n\n"
            "## Werkvoorkeuren\nPostcode Loterij leek me leuk\n\n## Nevenactiviteiten\nBestuurslid.\n\n## Privé\nEigen notitie.\n\n## Schulden\nGeen.\n")
    assert unread(text) == [
        {"heading": "Kern", "whole": False, "line": "Privéklanten geadviseerd"},
        {"heading": "Werkervaring", "whole": False, "line": "privébankieren | ING"},  # a job line is cut at the word itself
        {"heading": "Werkvoorkeuren", "whole": False, "line": "Postcode Loterij leek me leuk"},
        {"heading": "Nevenactiviteiten", "whole": True, "line": "Postcode Loterij leek me leuk"},
    ]  # Privé and what sits under it are private by their own heading: nothing to explain
    assert [item["heading"] for item in unread("Intro\n# Werk\nPostcode Loterij\n## Privé\nx\n## Kern\nfeit")] == ["Werk", "Kern"]
    assert unread("## Kern\nPlanner.\n\n## Privé\nAdres: Dorpsstraat 1") == []

    roles = [{"title": "Teamleider", "organisation": "Bol", "place": "", "period": "2022", "points": ["Team van acht"]},
             {"title": "Accountmanager", "organisation": "Postcode Loterij", "place": "Delft", "period": "2019", "points": ["Sponsors"]}]
    cv_model.save(cv_model.from_read({"summary": "Planner.", "roles": roles}), "test")
    profile.write_profile(profile.read_profile() + "\n## Kern\nPostcode Loterij, accountmanager\n\n## Nevenactiviteiten\nBestuurslid.\n", "test")
    shown = profile.read_public_excerpt()
    assert "Postcode" not in shown and "Bestuurslid" not in shown  # nothing more is read than before
    page = BeautifulSoup(client.get("/profile?tab=cv").text, "html.parser").select_one("[data-unread]")
    assert [item.get_text().translate({0x2018: "'", 0x2019: "'"}) for item in page.select("li")] == [
        "Werkervaring: vanaf '2019 — Accountmanager | Postcode Loterij, Delft'", "Kern: vanaf 'Postcode Loterij, accountmanager'",
        "Nevenactiviteiten: het hele stuk, door 'Postcode Loterij, accountmanager' in een eerder stuk",
    ]
    assert page.select_one("a")["href"] == "/profile?tab=notities#bewerken"
    assert page.name == "details" and not page.has_attr("open")  # the lines themselves stay behind one click
    rewritten = profile.read_profile().replace("Postcode Loterij, accountmanager", "Accountmanager bij een loterij").replace("| Postcode Loterij", "| Loterij")
    profile.write_profile(rewritten, "test")
    assert "Accountmanager bij een loterij" in profile.read_public_excerpt() and "Bestuurslid" in profile.read_public_excerpt()
    assert not BeautifulSoup(client.get("/profile?tab=cv").text, "html.parser").select_one("[data-unread]")


def test_notes_are_never_overwritten_from_an_older_tab_or_cut_short(client):
    from app import private_notes, profile

    client.post("/profile/notities", data={"tekst": "Eerste versie", "original": ""})
    opened = private_notes.load()["updated_at"]
    private_notes.save("Getypt in een ander tabblad")
    stale = client.post("/profile/notities", data={"tekst": "Getypt in dit tabblad", "original": opened})
    assert private_notes.load()["text"] == "Getypt in een ander tabblad"  # nothing overwritten
    assert "Getypt in dit tabblad" in stale.text and "Getypt in een ander tabblad" in stale.text  # nothing lost
    assert "op een andere plek opgeslagen" in stale.text
    long = client.post("/profile/notities", data={"tekst": "x" * (private_notes.MAX_CHARS + 1)})
    assert "te lang" in long.text and private_notes.load()["text"] == "Getypt in een ander tabblad"
    # Moving working notes that do not fit leaves the profile as it was.
    private_notes.save("y" * (private_notes.MAX_CHARS - 10))
    profile.write_profile(PASTED, "test")
    moved = client.post("/profile/aantekeningen-apart", follow_redirects=False)
    assert "error=notes-full" in moved.headers["location"] and profile.read_profile().strip() == PASTED.strip()
    assert 'data-guard-typed' in client.get("/profile?tab=notities").text


def test_the_full_profile_editor_does_not_save_over_a_newer_edit(client):
    from app import profile

    text = "# Profiel\n\n## Kern\n" + "Feit over werk. " * 5 + "\n"
    profile.write_profile(text, "test")
    from bs4 import BeautifulSoup

    def soup(html):
        return BeautifulSoup(html, "html.parser")

    page = soup(client.get("/profile?tab=notities").text)
    original = page.select_one('form[action="/profile/save"] input[name="original"]')["value"]
    profile.write_profile(text + "\n## Talen\nNederlands\n", "elders")
    refused = client.post("/profile/save", data={"content": text + "\nMijn eigen regel.", "original": original})
    assert "intussen op een andere plek gewijzigd" in refused.text and "Mijn eigen regel." in refused.text
    assert "Mijn eigen regel." not in profile.read_profile()
    # Also when the text is too short: no other refusal may hand out the current revision unnoticed.
    assert "intussen op een andere plek gewijzigd" in client.post("/profile/save", data={"content": "kort", "original": original}).text
    again = soup(refused.text).select_one('form[action="/profile/save"] input[name="original"]')["value"]
    client.post("/profile/save", data={"content": text + "\nMijn eigen regel.", "original": again})
    assert "Mijn eigen regel." not in profile.read_profile()
    reviewed = soup(refused.text).select_one('form[action="/profile/save"] input[name="reviewed"]')["value"]
    client.post("/profile/save", data={"content": text + "\nMijn eigen regel.", "original": again, "reviewed": reviewed})
    assert "Mijn eigen regel." in profile.read_profile()


def test_parts_put_back_stay_readable_and_never_land_under_prive():
    from app import profile, profile_check

    now = "# Profiel\n\n## Kern\nFeit.\n\n# Privé\nGeheim.\n"
    before = "# Profiel\n\n## Kern\nFeit.\n\n## Talen\nNederlands\n\n# Privé\nGeheim.\n"
    back = profile_check.lost_back(now, before)
    excerpt = profile.public_excerpt(back, 2000)
    assert "Nederlands" in excerpt and "Geheim" not in excerpt and profile_check.lost(back, before) == []


def test_putting_parts_back_never_uncovers_a_hidden_part():
    from app import profile, profile_check

    current = "## Kern\nx\nPrivé\nsecret\n\n## Schulden\nGEHEIM\n"
    previous = current + "\n## Talen\n- Nederlands\n"
    assert "GEHEIM" not in profile.public_excerpt(current, 5000)
    back = profile_check.lost_back(current, previous)
    assert "- Nederlands" in back and "GEHEIM" not in profile.public_excerpt(back, 5000)
    # With a private part of its own heading the parts still land above it, where they can be seen.
    plain = "## Kern\nx\n\n# Privé\nsecret\n"
    was = "## Kern\nx\n\n## Talen\n- Nederlands\n\n# Privé\nsecret\n"
    assert "Nederlands" in profile.public_excerpt(profile_check.lost_back(plain, was), 5000)
