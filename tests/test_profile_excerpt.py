from __future__ import annotations

import pytest

from app.profile import public_excerpt, split_sections

MD = """# Profiel Owner

## Kern
Kern feit.

## Werkvoorkeuren
Buiten en mensen.

## Open vragen
Onzeker.

## Privé (niet openbaar gebruiken)
Gevoelig detail.

## Zoekprofiel
Groen en buiten.
"""


def test_split_sections_keeps_preamble_and_headings():
    sections = split_sections(MD)
    headings = [section["heading"] for section in sections]
    assert headings == [
        "",
        "Kern",
        "Werkvoorkeuren",
        "Open vragen",
        "Privé (niet openbaar gebruiken)",
        "Zoekprofiel",
    ]
    assert "Profiel Owner" in sections[0]["text"]


def test_public_excerpt_excludes_private_and_open_questions():
    text = public_excerpt(MD, 6000)
    assert "Kern feit" in text
    assert "Buiten en mensen" in text
    assert "Groen en buiten" in text
    assert "Gevoelig detail" not in text
    assert "Onzeker" not in text


def test_public_excerpt_respects_character_budget():
    markdown = "# Profiel\n\n## Kern\n" + "a" * 1000 + "\n\n## Zoekprofiel\n" + "b" * 1000
    text = public_excerpt(markdown, 700)
    assert "b" * 100 not in text
    assert "afgekapt" in text
    assert len(text) < 900


def test_private_sections_stay_out_however_the_heading_is_typed():
    markdown = (
        "# Profiel\n\n## Kern\nKern feit.\n\n### Privé\nGeheim onder een kopje.\n\n### Verder\nOpenbaar onder een kopje.\n\n"
        "## Prive\nGeheim zonder accent.\n\n## privé:\nGeheim klein geschreven.\n\n## Open Vragen\nGeheim open.\n\n"
        "## Zoekprofiel\nGroen en buiten.\n"
    )
    text = public_excerpt(markdown, 6000)
    assert "Geheim" not in text
    assert "Kern feit" in text and "Openbaar onder een kopje" in text and "Groen en buiten" in text


def test_document_excerpt_keeps_small_sections_next_to_a_long_one():
    markdown = "# Profiel\n\n## Werkervaring\n" + "Lang stuk tekst. " * 900 + "\n\n## Opleiding\nMbo 4.\n\n## Vaardigheden\nExcel.\n"
    assert "Mbo 4" not in public_excerpt(markdown, 6000)  # the matching excerpt is unchanged
    text = public_excerpt(markdown, 6000, fill=True)
    assert "Lang stuk tekst." in text and "Mbo 4." in text and "Excel." in text
    assert "afgekapt" in text and len(text) < 6200


def test_personal_details_and_unknown_siblings_are_private_but_clinic_is_work():
    for marker in ("## ", "### ", ""):
        text = public_excerpt(
            "## Werkervaring\nPrivékliniek Utrecht\nVerpleegkundige\n"
            f"{marker}Persoonsgegevens\nVoorbeeldstraat 8\n1234 AB\n01-01-1980\n"
            f"{marker}Schulden\nGeheim\n## Opleiding\nHBO\n"
        )
        assert "Verpleegkundige" in text and "Privékliniek" in text and "HBO" in text
        assert not any(word in text for word in ("Voorbeeldstraat", "1234", "1980", "Geheim", "Schulden"))
    assert not public_excerpt("## Privéadres\nWeg 12\n## Schulden\nGeheim")


def test_an_ordinary_mention_of_a_private_word_keeps_the_text():
    from app.profile_sections import public_answer

    answer = "Ik zoek een goede balans tussen werk en privé, het liefst 32 uur dicht bij huis."
    assert public_answer(answer) == answer
    talk = public_excerpt(f"## Uit het gesprek\n**Wat zoek je?**\n{answer}\n**En verder?**\nTien jaar roostermaker.")
    assert "32 uur" in talk and "roostermaker" in talk
    assert public_answer("Ik werkte bij de Postcode Loterij als accountmanager").endswith("accountmanager")
    work = public_excerpt(
        "## Werkervaring\n- Postcode Loterij, accountmanager\n- Privéchauffeur bij familie X\nPrivéchauffeur\n"
        "2019–2022 — Accountmanager | Postcode Loterij, Amsterdam\n- Teamleider bij Bol\n## Nevenactiviteiten\nBestuur."
    )
    assert all(word in work for word in ("accountmanager", "Privéchauffeur bij", "Amsterdam", "Teamleider", "Bestuur"))


@pytest.mark.parametrize("label", [
    "Adres Voorbeeldstraat 8", "Postcode 1234 AB", "Privé:", "- Adres: Voorbeeldstraat 8", "Privéadres", "**Postcode**",
    "Privételefoon: 06 1", "Privénotities", "Privé-notities: ziek", "Privéproblemen: schulden",
    "Postcode en woonplaats: 1234 AB Utrecht", "Adres- en contactgegevens: Voorbeeldstraat 8",
    "Postcode Utrecht 1234 AB", "Privéschulden", "Privé- en gezinssituatie", "Privémobiel 06 1", "Adres-gegevens Voorbeeldstraat 8",
    "Privé en zakelijk adres: Voorbeeldstraat 8", "Privé/werk telefoon: 1234", "Privé en werk", "Privé - zakelijk",
    "Postcode Loterij gewonnen, adres Voorbeeldstraat 8", "Privéleraar en adres Voorbeeldstraat 8",
    "Privépraktijk psycholoog", "Privéles voor mijn zoon", "Privéklant bij een bank",
])
def test_a_private_label_still_hides_the_rest_of_its_section(label):
    text = public_excerpt(f"## Werkervaring\nPlanner\n{label}\nGEHEIM\n## Opleiding\nHBO")
    assert "Planner" in text and "HBO" in text
    assert not any(word in text for word in ("GEHEIM", "Voorbeeldstraat", "1234"))


@pytest.mark.parametrize("answer", [
    "Belangrijk. mijn adres: Dorpsstraat 1", "Belangrijk Postcode 1234 AB", "Belangrijk ## privé geheim",
    "Belangrijk, mijn adres is Dorpsstraat 1", "Belangrijk. mijn geboortedatum is 1234", "Belangrijk, mijn woonadres is geheim",
    "Belangrijk. mijn privésituatie: geheim", "Belangrijk, dit is privé, geheim", "Belangrijk. mijn contactgegevens zijn 1234",
    "Belangrijk, ik heb open vragen over geheim", "Belangrijk netwerk privé: geheim", "Belangrijk thuiswerk privé heb ik geheim",
    "Belangrijk werk privé ben ik geheim", "Belangrijk werk en privé heb ik geheim", "Belangrijk werk - privé: geheim",
])
def test_a_marked_private_word_inside_an_answer_still_ends_the_public_part(answer):
    from app.profile_sections import public_answer

    assert public_answer(answer).startswith("Belangrijk") and len(public_answer(answer)) < 26
    assert "Belangrijk" in public_excerpt(f"## Uit het gesprek\n**Vraag?**\n{answer}")
    assert not any(word in public_excerpt(f"## Uit het gesprek\n**Vraag?**\n{answer}") for word in ("Dorpsstraat", "1234", "geheim"))
