"""Private material stays local during profile editing, recovery and Word reuse."""

import pytest
from docx import Document
from test_jobs_page import soup

from app import cv_templates, document_contact, private_notes, profile, profile_check


@pytest.mark.parametrize("level", [1, 2, 3])
def test_private_and_conversation_headings(level):
    marker = "#" * level
    text = f"{marker} Werk en privé\nLOKAAL\n# Werk\nActief"
    assert "LOKAAL" not in profile.public_excerpt(text)
    assert "Actief" in profile.public_excerpt(text)
    profile.write_profile(
        f"{marker} **uit het gesprek:**\nAlleen voor matching\n# Werk\nActief", "test"
    )
    assert "Alleen voor matching" in profile.read_public_excerpt()
    assert "Alleen voor matching" not in profile.read_document_excerpt()
    assert "Actief" in profile.read_document_excerpt()


@pytest.mark.parametrize("break_char", ["\n", "\t"])
def test_original_word_layout_rechecks_each_logical_line(break_char):
    word = Document()
    word.add_paragraph("Werkgever" + break_char + "Privé\nLOKAAL")
    with pytest.raises(ValueError, match="Privé"):
        cv_templates.require_public(word)


def test_removing_notes_or_inserting_roles_preserves_dependent_siblings(client):
    original = "## Kern\nJa\n## Aantekeningen\nPlan\nPrivé:\nLokaal\n## Schulden\nGEHEIM"
    profile.write_profile(original, "test")
    profile.merge_sections({"Gewenste functies": "Planner"})
    assert "GEHEIM" not in profile.read_public_excerpt()
    assert "Planner" in profile.read_public_excerpt()
    profile.write_profile(original, "test")
    client.post("/profile/aantekeningen-apart")
    assert "GEHEIM" in profile.read_profile() and "Plan" in private_notes.load()["text"]
    assert "GEHEIM" not in profile.read_document_excerpt()


def test_contact_move_keeps_private_lines_and_does_not_confirm_other_suggestions(client):
    hidden = "### Privé\nsecret@example.invalid\n06 12345678"
    assert not profile_check.warnings("## Kern\nWerk\n" + hidden, previous="")
    profile.write_profile("## Kern\nWerk\nnew@example.invalid\n" + hidden, "test")
    document_contact.suggest({"name": "Oud Contact", "email": "other@example.invalid"})
    client.post("/profile/contact-apart")
    assert hidden in profile.read_profile()
    assert "new@example.invalid" not in profile.read_profile()
    assert {k: v for k, v in document_contact.for_document().items() if v} == {
        "email": "new@example.invalid"
    }


def test_overlong_notes_do_not_erase_a_move_or_a_manual_draft(client):
    text = "a" * private_notes.MAX_CHARS
    private_notes.save(text)
    original = "## Aantekeningen\nNog een zin"
    profile.write_profile(original, "test")
    page = client.post("/profile/aantekeningen-apart")
    assert profile.read_profile().strip() == original
    assert private_notes.load()["text"] == text
    assert "50.000" in page.text
    page = soup(client.post("/profile/notities", data={"tekst": text + "b"}))
    assert page.select_one("#notes-text").text == text + "b"
    assert private_notes.load()["text"] == text


@pytest.mark.parametrize(("path", "field"), [("notities", "tekst"), ("save", "content")])
def test_concurrent_profile_edits_preserve_the_newer_save_and_show_the_stale_draft(
    client, path, field
):
    profile.write_profile("## Werk\nActief", "test")
    page = soup(client.get("/profile?tab=notities"))
    target = "/profile/" + path
    original = page.select_one(f'form[action="{target}"] input[name="original"]')["value"]
    saved, draft = "Eerste " * 12, "Nieuw " * 12
    client.post(target, data={field: saved, "original": original})
    response = client.post(target, data={field: draft, "original": original})
    assert draft.strip() in response.text and "intussen" in response.text
    form = soup(response).select_one(f'[data-guard-typed] form[action="{target}"]')
    assert form.has_attr("data-unsaved")
    assert form.select_one("input[type=checkbox][required]")
    assert saved.strip() in form.select_one("pre").text
    response = client.post(
        target, data={field: draft, "original": form.select_one("input[name=original]")["value"]}
    )
    assert "intussen" in response.text
    assert (
        private_notes.load()["text"] if path == "notities" else profile.read_profile()
    ).strip() == saved.strip()


def test_contact_filter_shows_ambiguous_work_facts_locally_only(client):
    from app import application_plan

    facts = [
        "2015 BA Bedrijfskunde, Erasmus Universiteit",
        "- Sinds 2021 HR-manager van een team van 8",
        "- Telefoon en e-mail afgehandeld voor klanten",
        "- Adres- en klantgegevens beheerd in SAP",
    ]
    profile.write_profile(
        "## Werkervaring\n- Omzet steeg 12% in het eerste jaar\n" + "\n".join(facts), "test"
    )
    page = soup(client.get("/profile?tab=cv"))
    shown = page.select_one("[data-contact-filter]")
    assert shown and all(fact in shown.text for fact in facts[:3])
    assert shown.select_one("summary .chev[aria-hidden=true]") and "disclosure" in shown["class"]
    # "Adres" is already excluded further upstream, at the profile boundary.
    assert "Adres- en klantgegevens" in page.select_one("[data-unread]").text
    assert "Omzet steeg 12%" in application_plan.person_source()
    assert "Adres- en klantgegevens" not in application_plan.person_source()
    assert "Omzet steeg" not in shown.text


def test_contact_filter_stays_conservative_on_ambiguous_identity():
    from app import cv_text

    text = cv_text.redact(
        "Telefoon en geboortedatum 1 mei 1980 te Assen\nSam, 1985 - 2011 BA Haarlem\n"
        "Lange steeg 12\nuurloon in overleg\n1234 ab Teststad"
    )
    for secret in ["1980", "2011 BA", "steeg 12", "1234 ab"]:
        assert secret not in text
    assert "uurloon" in text


def test_corrected_cv_is_reviewed_before_dispatch_and_short_input_survives(client, monkeypatch):
    from app import cv_ai, cv_model

    calls = []
    monkeypatch.setattr(cv_ai, "request", lambda kind, **kw: calls.append(kw["text"]) or "")
    data = {"actie": "delen", "base": cv_model.profile_digest(), "contact_token": "fixture"}
    url = "/profile/cv/inlezen"
    page = soup(client.post(url, data={**data, "tekst": "Te kort"}))
    assert page.select_one("#cv-preview").text == "Te kort"
    assert page.select_one("input[name=contact_token]")["value"] == "fixture"
    source = "Ervaring met logistiek. " * 8 + "\n2015 BA Bedrijfskunde"
    page = soup(client.post(url, data={**data, "tekst": source}))
    assert not calls and "2015 BA" in page.select_one("[data-contact-filter]").text
    safe = page.select_one("#cv-preview").text
    assert "2015 BA" not in safe
    client.post(url, data={**data, "tekst": safe})
    assert calls == [safe]


def test_initial_short_paste_and_changed_profile_leave_editable_cv_text(client, monkeypatch):
    from app import cv_ai, cv_model

    monkeypatch.setattr(cv_ai, "request", lambda *a, **kw: pytest.fail("unreviewed text queued"))
    url = "/profile/cv/inlezen"
    page = soup(client.post(url, data={"tekst": "Te kort"}))
    assert page.select_one("#cv-preview").text == "Te kort"
    assert page.select_one("button[value=controle]")
    assert not page.select_one("button[value=delen]")
    text = "Ik organiseer workshops over logistiek. " * 4
    old = cv_model.profile_digest()
    profile.write_profile("## Werkervaring\nActief", "test")
    page = soup(client.post(url, data={"actie": "delen", "tekst": text, "base": old}))
    assert page.select_one("#cv-preview").text == text
    assert page.select_one("input[name=base]")["value"] == cv_model.profile_digest()
    assert "intussen gewijzigd" in page.text


@pytest.mark.parametrize(
    "heading", ["Werk–privé", "Open—vragen", "Werk•privé", "Persoonlijke\u00a0gegevens"]
)
def test_non_ascii_heading_boundaries(heading):
    assert "GEHEIM" not in profile.public_excerpt(f"## {heading}\nGEHEIM")


@pytest.mark.parametrize("marker", ["# ", "  # ", "  ### ", "##\t"])
def test_conversation_children_stay_out_of_documents_and_contact_moves(marker):
    profile.write_profile(
        f"## Kern\nJa\n{marker}**Uit het gesprek:**\n## Vraag 1\nGEHEIM\nother@example.invalid\n# Werk\nActief"
        if marker.strip() == "#"
        else f"## Kern\nJa\n{marker}**Uit het gesprek:**\n#### Vraag 1\nGEHEIM\nother@example.invalid\n# Werk\nActief",
        "test",
    )
    assert "GEHEIM" in profile.read_public_excerpt()
    assert "GEHEIM" not in profile.read_document_excerpt()
    assert "Actief" in profile.read_document_excerpt()
    assert "other@example.invalid" in profile_check.contact_apart(profile.read_profile())[0]


def test_original_word_layout_rejects_conversation_text():
    word = Document()
    word.add_paragraph("**Uit het gesprek:**\nGEHEIM")
    with pytest.raises(ValueError, match="gesprek"):
        cv_templates.require_public(word)


def test_cv_rebuild_never_flattens_conversation_or_confirms_guessed_title(client):
    from test_cv import READ

    from app import cv_model

    cv_model.save(cv_model.from_read(READ), note="test")
    profile.write_profile(
        "## Verkoop Binnendienst\nnew@example.invalid\n## Vaardigheden\nExcel\npublic@example.invalid\n### Uit het gesprek\nGEHEIM\nother@example.invalid",
        "test",
    )
    client.post("/profile/contact-apart")
    assert "GEHEIM" not in profile.read_document_excerpt()
    assert "GEHEIM" in profile.read_profile() and "other@example.invalid" in profile.read_profile()
    assert not document_contact.for_document()["name"]
    assert document_contact.for_document()["email"] == "new@example.invalid"


def test_cv_review_and_dispatch_agree_on_postcodes_and_preserve_refused_import(client, monkeypatch):
    from app import cv_ai

    url = "/profile/cv/inlezen"
    text = (
        "new@example.invalid\n1234 ab\r\n2345 cd teststad\n"
        + "Ik organiseer workshops over logistiek. " * 4
    )
    page = soup(client.post(url, data={"tekst": text}))
    data = {field["name"]: field["value"] for field in page.select("input[name]")}
    safe = page.select_one("#cv-preview").text
    assert "1234" not in safe and "2345" not in safe
    calls = []

    def submit(*args, **kw):
        calls.append(kw["contact"])
        return "Daglimiet" if len(calls) == 1 else ""

    monkeypatch.setattr(cv_ai, "request", submit)
    corrected = safe + " Mijn aanvulling"
    page = soup(client.post(url, data={**data, "actie": "delen", "tekst": corrected}))
    assert page.select_one("#cv-preview").text == corrected and "Daglimiet" in page.text
    data = {field["name"]: field["value"] for field in page.select("input[name]")}
    client.post(url, data={**data, "actie": "delen", "tekst": corrected})
    assert len(calls) == 2 and all(c["email"] == "new@example.invalid" for c in calls)


def test_private_subheading_owns_recognized_children():
    text = "## Kern\n### Werk en privé\n#### Werkervaring\nGEHEIM\n### Werk\nZichtbaar"
    assert "GEHEIM" not in profile.public_excerpt(text)
    assert "Zichtbaar" in profile.public_excerpt(text)


@pytest.mark.parametrize("heading", ["Werk en privé", "Uit het gesprek"])
def test_real_word_import_keeps_hidden_text_out_of_cv_review(client, heading):
    import io

    from app import cv_ai

    document = Document()
    document.add_heading("Werkervaring", level=2)
    document.add_paragraph("Ik organiseer workshops over logistiek. " * 4)
    document.add_paragraph("2015 BA Bedrijfskunde")
    document.add_paragraph("Werkte sinds 2024 in Amsterdam")
    document.add_heading(heading, level=2)
    document.add_paragraph("GEHEIM")
    out = io.BytesIO()
    document.save(out)
    page = soup(
        client.post(
            "/start/cv", files={"cv": ("test.docx", out.getvalue())}, data={"terug": "account"}
        )
    )
    assert "GEHEIM" not in page.text
    assert "2015 BA" in page.select_one("[data-contact-filter]").text
    safe = cv_ai.source_text("bestand", raw=out.getvalue(), filename="test.docx")
    assert "GEHEIM" not in safe and "2024 in Amsterdam" in safe


def test_contact_moves_role_changes_and_restoration_cannot_flatten_a_hidden_boundary():
    from app import onboarding

    text = "## Gewenste functies\nBakker\npublic@example.invalid\n### Werk en privé\nWerk\nGEHEIM"
    edited, _ = profile_check.contact_apart(text)
    assert "### Werk en privé" in edited
    assert "GEHEIM" not in profile.public_excerpt(edited)
    for heading in ("Werk en privé", "Uit het gesprek"):
        profile.write_profile(text.replace("Werk en privé", heading), "test")
        onboarding.save_roles(["Planner"], True, "test")
        assert (
            "GEHEIM" in profile.read_profile() and "GEHEIM" not in profile.read_document_excerpt()
        )

    previous = "# Uit het gesprek\n## Vraag 1\nGEHEIM\n# Werk\nActief"
    edited = profile_check.lost_back("# Uit het gesprek\n# Werk\nActief", previous)
    assert "GEHEIM" in edited
    assert "GEHEIM" not in profile.public_excerpt(edited, skip=(profile.ANSWERS_HEADING,))


def test_table_heading_and_split_postcode_keep_boundaries():
    import io

    from app import cv_text

    doc = Document()
    doc.add_paragraph("Werkervaring\nPlannen van workshops en trainingen")
    table = doc.add_table(rows=2, cols=1)
    table.cell(0, 0).paragraphs[0].style = "Heading 2"
    table.cell(0, 0).paragraphs[0].text = "Werk en privé"
    table.cell(1, 0).text = "GEHEIM"
    out = io.BytesIO()
    doc.save(out)
    assert "GEHEIM" not in profile.public_excerpt(cv_text.extract_text(out.getvalue(), "cv.docx"))
    for split in ["1234\nAB Amsterdam", "1234\r\nab Utrecht"]:
        assert "1234" not in cv_text.redact(split)
        assert cv_text.filtered_lines(split)


@pytest.mark.parametrize("heading", ["Privé", "Uit het gesprek"])
@pytest.mark.parametrize("nested", [False, True])
def test_consolidation_keeps_hidden_children_separate_from_omitted_public_cv(heading, nested):
    from app import cv_model, profile_sections

    current = "## Werkervaring\nAdviseur\n### Privé\nVerborgen notitie"
    profile.write_profile(current, "test")
    proposal = f"# {heading}\n## Werkervaring\nVerborgen onderdeel"
    if nested:
        proposal = f"## Werkervaring\n### {heading}\nVerborgen onderdeel"
    kept = profile_sections.keeping(proposal, current, cv_model.SECTIONS)
    assert "Verborgen notitie" not in kept
    profile.save_draft(kept, profile.read_preferences())
    _, draft = profile.pending_draft()
    assert draft["profile_md"].count("Verborgen notitie") == 1
    assert draft["profile_md"].count("Verborgen onderdeel") == 1
    excerpt = profile.public_excerpt(draft["profile_md"], skip=(profile.ANSWERS_HEADING,))
    assert "Adviseur" in excerpt and "Verborgen" not in excerpt
    profile.accept_draft(draft["draft_key"])
    assert cv_model._profile_sections()["Werkervaring"] == "Adviseur"


WORK = ("## Werkervaring\n- Postcode Loterij, accountmanager\n- Teamleider bij Bol\n"
        "- Privéchauffeur bij familie X\n- Privéleraar\n- Privéleraar voor mijn zoon met dyslexie\n"
        "Privé/werk telefoon: 0612345678\n## Nevenactiviteiten\nBestuurslid\n"
        "## Privé\nAlleen lokaal\n## Open vragen\nNog te doen\n")


def _work_form(client):
    form = soup(client.get("/profile?tab=cv")).select_one("#werkregels form")
    labels = {label.get_text(strip=True): label.select_one("input")["value"]
              for label in form.select("label") if label.select_one('input[name="line"]')}
    return form, labels, {"original": form.select_one('[name="original"]')["value"], "confirm": "yes"}


def test_only_selected_work_lines_reach_matching_and_document_sources(client):
    from app import application_plan, cv_model, store
    from app.scoring.digests import public_profile_digest

    profile.write_profile(WORK, "test")
    before = public_profile_digest()
    form, choices, data = _work_form(client)
    assert "Teamleider bij Bol" in form.text and "Nevenactiviteiten" in form.text
    assert "Alleen lokaal" not in form.text and "Nog te doen" not in form.text
    assert "0612345678" in form.text and not any("0612345678" in name for name in choices)
    assert not form.select("input[checked]") and "Postcode" not in profile.read_public_excerpt()
    selected = ["Postcode Loterij, accountmanager", "Privéleraar", "Bestuurslid"]
    response = client.post("/profile/werkregels", data={**data, "line": [choices["Werk: " + s] for s in selected]})
    assert "Werkregels toegevoegd" in response.text and public_profile_digest() != before
    for public in (profile.read_public_excerpt(), profile.read_document_excerpt(), application_plan.person_source()):
        assert all(text in public for text in selected)
        for hidden in ("Teamleider", "Privéchauffeur", "dyslexie", "0612345678", "Alleen lokaal", "Nog te doen"):
            assert hidden not in public
    assert not cv_model._profile_sections()["Werkervaring"]  # never invent a CV role
    assert WORK.split("\n", 1)[1] in profile.read_profile()
    assert store.list_profile_versions(1)
    assert "Werk: Privéleraar" not in _work_form(client)[1]  # no duplicate copies

    # Delete one public copy using the existing editor. The original remains protected.
    edited = profile.read_profile().replace("Werk: Privéleraar\n", "")
    client.post("/profile/save", data={"content": edited})
    assert "Privéleraar" not in profile.read_public_excerpt()
    assert "Privéleraar" in profile.read_profile()


def test_visibility_decisions_cannot_be_forged_or_replayed_after_an_edit(client):
    from app.routers.preference_forms import revision

    profile.write_profile(WORK, "test")
    _, choices, data = _work_form(client)
    data["line"] = choices["Werk: Privéchauffeur bij familie X"]
    for change in ({"original": ""}, {"original": revision(["different-owner", WORK])},
                   {"line": "0-5"}, {"line": "made up"}, {"line": ""}, {"confirm": ""}):
        reply = client.post("/profile/werkregels", data=data | change, follow_redirects=False)
        assert "error=" in reply.headers["location"] and profile.read_profile() == WORK
    newer = WORK.replace("Privéchauffeur bij familie X", "Dit is nu privé")
    profile.write_profile(newer, "andere tab")
    reply = client.post("/profile/werkregels", data=data)
    assert "Er is niets gedeeld" in reply.text and profile.read_profile() == newer


def test_visibility_copy_does_not_change_subheadings_conversation_or_private_siblings(client):
    text = ("## Werkervaring\n- Privéchauffeur\n### Werk en privé\nGescheiden, twee kinderen, schulden.\n"
            "## Uit het gesprek\n**Antwoord:** Privé verborgen\n## Privé\nNotitie\n## Anders\nVerborgen\n")
    profile.write_profile(text, "test")
    form, choices, data = _work_form(client)
    assert "Gescheiden" in form.text and not any("Gescheiden" in name or "verborgen" in name.lower() for name in choices)
    client.post("/profile/werkregels", data={**data, "line": choices["Werk: Privéchauffeur"]})
    for public in (profile.read_public_excerpt(), profile.read_document_excerpt()):
        assert "Privéchauffeur" in public
        assert "Gescheiden" not in public and "verborgen" not in public.lower()


def test_public_work_copy_of_a_formatted_heading_is_a_single_line(client):
    profile.write_profile("## Werkervaring\r\n### 2020 — Manager | Postcode Loterij\r\n- Niet delen\r\n", "test")
    _, choices, data = _work_form(client)
    client.post("/profile/werkregels", data={**data, "line": choices["Werk: 2020 — Manager — Postcode Loterij"]})
    assert "Werk: 2020 — Manager — Postcode Loterij" in profile.read_document_excerpt()
    assert "Niet delen" not in profile.read_document_excerpt()


def test_one_copy_never_unmasks_indented_answers_and_spillover(client):
    text = "## Werkervaring\n- Postcode Loterij\n- Teamleider\n## Aanvullend\n  **Antwoord:** Prima Privé niet publiceren\n- Schulden\n"
    profile.write_profile(text, "test")
    _, choices, data = _work_form(client)
    before = profile.read_public_excerpt()
    assert not any("Schulden" in name or "Antwoord" in name for name in choices)
    client.post("/profile/werkregels", data={**data, "line": choices["Werk: Teamleider"]})
    assert profile.read_public_excerpt() == before + "\n\n## Verder\nWerk: Teamleider"
    assert "Schulden" not in profile.read_document_excerpt()


def test_nested_interview_cannot_be_promoted_even_with_a_crafted_choice(client):
    text = "## Werkervaring\n- Postcode Loterij\n### Uit het gesprek\n- privé antwoord\n"
    profile.write_profile(text, "test")
    _, choices, data = _work_form(client)
    assert list(choices) == ["Werk: Postcode Loterij"]
    client.post("/profile/werkregels", data={**data, "line": "0-2"})
    assert profile.read_profile() == text


def test_work_line_survives_cv_edits_without_becoming_a_role(client):
    from app import cv_model

    roles = [{"title": "Projectleider", "organisation": "ABC", "period": "2019", "place": "",
              "points": ["Taken", "Postcode Loterij, manager", "Verborgen details"]}]
    cv_model.save(cv_model.from_read({"summary": "Planner.", "roles": roles}), "test")
    _, choices, data = _work_form(client)
    client.post("/profile/werkregels", data={**data, "line": choices["Werk: Postcode Loterij, manager"]})
    cv = cv_model.load()
    assert [role["title"] for role in cv["roles"]] == ["Projectleider"]
    cv["roles"][0]["title"] = "Teamleider"
    cv_model.save(cv, "test")
    assert [role["title"] for role in cv_model.load()["roles"]] == ["Teamleider"]
    public = profile.read_document_excerpt()
    assert "Teamleider" in public and "Postcode Loterij, manager" in public and "Verborgen details" not in public


@pytest.mark.parametrize("heading", ["Uit het gesprek", "Werk en privé"])
def test_ambiguous_sibling_cannot_end_a_protected_subtree(client, heading):
    original = f"## Werkervaring\n- Postcode Loterij\n### {heading}\n### Vraag 1\nGescheiden en schulden\n"
    profile.write_profile(original, "test")
    _, choices, data = _work_form(client)
    assert not any("schulden" in name for name in choices)
    client.post("/profile/werkregels", data={**data, "line": "0-3"})
    assert profile.read_profile() == original


@pytest.mark.parametrize("tail", ["## Interesses\nFietsen", "### Uit het gesprek\nAlleen voor matching",
                                  "## Verder\n### Uit het gesprek\nAlleen voor matching",
                                  "## Verder\nWerk: Manager | Postcode Loterij"])
def test_shared_work_fact_never_overrides_cv_extras_or_joins_an_interview(client, tail):
    from app import cv_model

    original = f"## Werkervaring\n- Postcode Loterij\n- Teamleider\n## Aanvullend\n- VCA certificaat\n{tail}\n"
    profile.write_profile(original, "test")
    before = cv_model._profile_sections()
    for name in ("Postcode Loterij", "Teamleider"):
        _, choices, data = _work_form(client)
        client.post("/profile/werkregels", data={**data, "line": choices["Werk: " + name]})
    assert cv_model._profile_sections() == before
    visible = profile.read_document_excerpt()
    assert "Alleen voor matching" not in visible and "VCA certificaat" in visible
    assert "Werk: Postcode Loterij" in visible and "Werk: Teamleider" in visible


def test_full_width_column_delimiter_cannot_hide_a_new_copy_or_its_neighbour(client):
    profile.write_profile("## Werkervaring\n- Manager \uff5c Postcode Loterij\n- Teamleider\n", "test")
    _, choices, data = _work_form(client)
    assert list(choices) == ["Werk: Manager — Postcode Loterij", "Werk: Teamleider"]
    client.post("/profile/werkregels", data={**data, "line": list(choices.values())})
    for public in (profile.read_public_excerpt(), profile.read_document_excerpt()):
        assert all(line in public for line in choices)
