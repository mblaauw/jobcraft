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
