"""The shape of a tailored CV and letter, and the checks every version must pass.

The checks run without AI. A model can write something believable that was never true, so
numbers and names are compared with what the person and the vacancy actually said.
"""

from __future__ import annotations

import json
import re
import unicodedata

from pydantic import BaseModel, ConfigDict, Field

# The standard asks 170 to 270 words. A little either side is no reason to pay for a rewrite,
# but 300 words is a letter a recruiter stops reading.
LETTER_MIN_WORDS = 150
LETTER_MAX_WORDS = 290

BANNED = (
    "hierbij solliciteer",
    "met veel interesse",
    "met grote interesse",
    "gedreven",
    "passie",
    "uitdaging",
    "teamplayer",
    "duizendpoot",
    "ik ben ervan overtuigd",
    "resultaatgericht",
    "in een wereld waarin",
    "naadloos",
    "graag kom ik",
    "niet alleen … maar ook",
    "dynamisch",
    "hands-on mentaliteit",
    "i am writing to",
    "passionate",
)
STYLE_RULE = (
    "Vermijd deze clichés en hun verbuigingen: " + ", ".join(f'“{term}”' for term in BANNED)
    + ". Gebruik geen gedachtestreepjes in lopende tekst."
)
# Capitalised in the middle of a sentence without being a name someone could invent.
_COMMON_CAPITALS = {
    "ik", "nederlands", "engels", "duits", "frans", "januari", "februari", "maart", "april",
    "mei", "juni", "juli", "augustus", "september", "oktober", "november", "december",
    "maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag",
    "nederland", "europese", "europa", "i", "cv", "ai",
}
_OPENERS = {
    "aan", "als", "bij", "dat", "de", "deze", "die", "dit", "door", "een", "het", "in", "met",
    "mijn", "na", "om", "op", "samen", "sinds", "toen", "uw", "van", "voor", "wij", "zo",
    "as", "at", "from", "my", "our", "the", "we", "with", "your",
}


class CvRole(BaseModel):
    """A selected role in a generated document. Its keys are part of the persisted version format."""

    model_config = ConfigDict(extra="forbid")
    role: str = Field(min_length=1, max_length=120)
    organisation: str = Field(max_length=120)
    period: str = Field(max_length=60)
    bullets: list[str] = Field(max_length=7)


class CvEducation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=160)
    organisation: str = Field(max_length=120)
    period: str = Field(max_length=60)


class CvContent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    headline: str = Field(min_length=2, max_length=110)
    profile: str = Field(min_length=60, max_length=800)
    highlights: list[str] = Field(min_length=2, max_length=5)
    experience: list[CvRole] = Field(max_length=12)
    education: list[CvEducation] = Field(max_length=8)
    skills: list[str] = Field(max_length=20)
    languages: list[str] = Field(max_length=8)


class LetterContent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    salutation: str = Field(min_length=2, max_length=90)
    paragraphs: list[str] = Field(min_length=2, max_length=6)


class CriticReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    score: int = Field(ge=0, le=100)
    first_impression: str
    strongest: str
    unsupported: list[str] = Field(max_length=10)
    fixes: list[str] = Field(max_length=8)


# What to tell someone whose own edit does not fit the shape above.
SAVE_PROBLEM = {
    "resume": "Dit kon niet worden opgeslagen. Een cv heeft een kop, een profiel van 60 tot 800 tekens en 2 tot 5 regels onder Voor deze rol. Vul de functienaam in of kies Rol weglaten. Elke regel bij Opleiding begint met de naam van de opleiding.",
    "motivatie": "Dit kon niet worden opgeslagen. Een brief heeft een aanhef en 2 tot 6 alinea's.",
}


def _lines(raw: object) -> list[str]:
    return [line.strip() for line in str(raw or "").splitlines() if line.strip()]


def edited_content(kind: str, original: dict, form) -> dict:
    """Parse a revision against the exact saved version the user opened."""
    if kind == "resume":
        if int(form.get("rollen") or 0) != len(original.get("experience", [])):
            raise ValueError("Ongeldig aantal functies")
        return CvContent.model_validate(edited_cv(form)).model_dump()
    return LetterContent(
        salutation=str(form.get("aanhef") or "").strip(),
        paragraphs=[
            part.strip()
            for part in str(form.get("tekst") or "").replace("\r\n", "\n").split("\n\n")
            if part.strip()
        ],
    ).model_dump()


def edited_cv(form) -> dict:
    """The CV as someone changed it by hand, from the fields of the edit form."""
    roles = []
    count = int(form.get("rollen") or 0)
    if not 0 <= count <= 12:
        raise ValueError("Ongeldig aantal functies")
    for index in range(count):
        if form.get(f"weglaten_{index}") == "1":
            continue
        roles.append(
            {
                "role": str(form.get(f"rol_{index}") or "").strip(),
                "organisation": str(form.get(f"organisatie_{index}") or "").strip(),
                "period": str(form.get(f"periode_{index}") or "").strip(),
                "bullets": _lines(form.get(f"punten_{index}")),
            }
        )
    education = []
    for line in _lines(form.get("opleiding")):
        parts = [part.strip() for part in line.split("|")]
        education.append({"title": parts[0], "organisation": parts[1] if len(parts) > 1 else "", "period": parts[2] if len(parts) > 2 else ""})
    return {
        "headline": str(form.get("kop") or "").strip(),
        "profile": str(form.get("profiel") or "").replace("\r\n", "\n").strip(),
        "highlights": _lines(form.get("hoogtepunten")),
        "experience": roles,
        "education": education,
        "skills": _lines(form.get("vaardigheden")),
        "languages": _lines(form.get("talen")),
    }


def is_structured_cv(content: dict) -> bool:
    return "experience" in content


def is_structured_letter(content: dict) -> bool:
    return "salutation" in content


def cv_lines(content: dict) -> list[str]:
    lines = [content.get("headline", ""), content.get("profile", ""), *content.get("highlights", [])]
    for role in content.get("experience", []):
        lines.extend([f"{role['role']}, {role['organisation']}, {role['period']}", *role["bullets"]])
    for item in content.get("education", []):
        lines.append(f"{item['title']}, {item['organisation']}, {item['period']}")
    lines.extend(content.get("skills", []))
    lines.extend(content.get("languages", []))
    return [line for line in lines if line]


def letter_lines(content: dict) -> list[str]:
    return [content.get("salutation", ""), *content.get("paragraphs", [])]


def _plain(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text or "")
    return "".join(char for char in normalized if not unicodedata.combining(char)).casefold()


def _numbers(text: str) -> set[str]:
    return {re.sub(r"[.,](?=\d{3}\b)", "", item) for item in re.findall(r"\d+(?:[.,]\d+)*", text)}


def _names(text: str, *, include_first: bool) -> set[str]:
    """Include standalone skills and the first word of a qualification on final review."""
    found = set()
    for sentence in re.split(r"(?<=[.!?:;])\s+|\n", text):
        words = re.findall(r"[^\W\d_][\w'’&-]*", sentence)
        for index, word in enumerate(words):
            if not index and (not include_first or _plain(word) in _OPENERS):
                continue
            if word[0].isupper() and _plain(word) not in _COMMON_CAPITALS and len(word) > 1:
                found.add(word)
    return found


def unsupported_facts(lines: list[str], source: str, *, include_first: bool = True) -> list[str]:
    """Numbers and names in the text that appear nowhere in what we were given."""
    plain_source = _plain(source)
    known_numbers = _numbers(source)
    problems = []
    for number in sorted(_numbers(" ".join(lines))):
        if number not in known_numbers:
            problems.append(f"Het getal {number} staat niet in je gegevens of de vacature.")
    # Words the source writes without a capital are ordinary words, not people or employers.
    ordinary = _plain(" ".join(word for word in re.findall(r"[^\W\d_][\w'’-]*", source) if word[0].islower()))
    for name in sorted(_names("\n".join(lines), include_first=include_first)):
        if not _stands_in(_plain(name), plain_source, ordinary):
            problems.append(f"De naam of term \"{name}\" staat niet in je gegevens of de vacature.")
    return problems


def _stands_in(name: str, plain_source: str, ordinary: str = "") -> bool:
    """As a word of its own, give or take a Dutch ending ("Amsterdam" in "Amsterdamse").

    Not as letters inside another word: "Ann" is in "channel", "Roos" in "rooster" and "Jan"
    in "januari", and an invented colleague by such a name must not pass for a known one."""
    if re.search(rf"(?<!\w){re.escape(name)}(?:e|en|s|se|'s|’s)?(?![^\W\d])", plain_source):
        return True
    # A longer term may open an ordinary compound: "Excel" in "excelsheets", "Scrum" in
    # "scrummaster". Never a capitalised word: "Marie" is not known because of "Mariette".
    return len(name) >= 5 and re.search(rf"(?<!\w){re.escape(name)}", ordinary) is not None


def roles_changed(content: dict, source: str) -> list[str]:
    """Employers and titles must be copied, never polished into something else."""
    plain_source = _plain(source)
    problems = []
    for role in content.get("experience", []):
        for field in ("role", "organisation"):
            value = (role.get(field) or "").strip()
            if value and _plain(value) not in plain_source:
                problems.append(f"\"{value}\" staat niet zo in je cv.")
    return problems


_LANGUAGE_LEVEL = re.compile(
    r"^[^\W\d_]+\s*[—–]\s*(?:vloeiend|moedertaal|goed|basis(?:niveau)?|gevorderd|"
    r"fluent|native|advanced|intermediate|basic|[abc][12])\.?$", re.I,
)


def style_problems(lines: list[str]) -> list[str]:
    plain = _plain(" ".join(lines))
    # At the start of a word: "passie" is a cliché, "compassievol" and "passief" are not.
    problems = []
    for phrase in BANNED:
        pattern = re.escape(phrase).replace("…", r"(?:[^.!?]*|\.{3})")
        if re.search(rf"(?<![a-z]){pattern}(?!f|ve\b)", plain):
            problems.append(f'Cliché: "{phrase}".')
    # A range and a language/level pair are labels, not asides in prose.
    prose = "\n".join(line for line in lines if not _LANGUAGE_LEVEL.fullmatch(line.strip()))
    prose = re.sub(r"(?<=\d)\s*[—–]\s*(?=\d|heden\b|present\b)", " ", prose, flags=re.I)
    if "—" in prose or re.search(r"[^\W\d_],? – [^\W\d_]", prose):
        problems.append("Gedachtestreepjes lezen als AI; schrijf gewone zinnen.")
    return problems


def letter_length_problem(content: dict) -> str:
    words = len(" ".join(content.get("paragraphs", [])).split())
    if words < LETTER_MIN_WORDS:
        return f"De brief is met {words} woorden te kort; mik op 170 tot 270 woorden."
    if words > LETTER_MAX_WORDS:
        return f"De brief is met {words} woorden te lang; mik op 170 tot 270 woorden."
    return ""


def letter_evidence(content: dict, source: str, employer: str, *, final: bool = True) -> list[str]:
    """The employer's words can confirm the addressee, never the applicant's results."""
    lines = letter_lines(content)
    problems = []
    problems += unsupported_facts(lines, source + "\n" + employer, include_first=False)
    for sentence in re.split(r"(?<=[.!?])\s+|\n", "\n".join(content["paragraphs"])):
        # A number without clear attribution is a claim to check. A greeting
        # or an application to the named employer is not past experience.
        personal = (
            final and re.search(r"\b(ik|mijn|wij|we|i|my|our)\b", sentence, re.I)
            and not re.fullmatch(r"(?:ik solliciteer bij|i (?:apply|am applying) to) [\w&.-]+[.!]?", sentence, re.I)
        )
        if personal or re.search(r"\d|\b(was|waren|gaf|gaven|ben geweest|werkte|stuurde|ervaring|leidinggegeven|behaalde|managed|led|worked|were)\b", sentence, re.I):
            for problem in unsupported_facts([sentence], source, include_first=final):
                own = problem.replace("je gegevens of de vacature", "je eigen gegevens")
                if problem not in problems and own not in problems:
                    problems.append(own)
    return problems


def hard_problems(kind: str, content: dict, source: str, employer: str = "", *, final: bool = True) -> list[str]:
    """The broader name and first-person checks are warnings only, never a reason to pay."""
    if kind == "resume":
        lines = cv_lines(content)
        # Titles, employers and periods are copied as they are: a dash there is the person's own, and no rewrite may change it.
        copied = {f"{item.get('role') or item.get('title')}, {item['organisation']}, {item['period']}"
                  for item in [*content.get("experience", []), *content.get("education", [])]}
        prose = [line for line in lines if line not in copied]
        return style_problems(prose) + unsupported_facts(lines, source, include_first=final) + roles_changed(content, source)
    problems = style_problems(letter_lines(content)) + letter_evidence(content, source, employer, final=final)
    if problem := letter_length_problem(content):
        problems.append(problem)
    return problems


_QUOTED = re.compile("[\"'\u2018\u201c]([^\"'\u2019\u201d]{2,80})[\"'\u2019\u201d]")


def check_points(review: dict) -> list[str]:
    """What to check before sending, each point once: two notes about the same quote are one."""
    seen: set[str] = set()
    points = []
    for item in [*(review.get("warnings") or []), *(review.get("unsupported") or [])]:
        quoted = _QUOTED.findall(item)
        key = (quoted[0] if quoted else item).casefold().strip()
        if key not in seen:
            seen.add(key)
            points.append(item)
    return points


def still_doubted(review: dict, content: dict) -> list[str]:
    """A rewrite pays for no new critical read, so a doubted phrase that is still there stays listed."""
    text = json.dumps(content, ensure_ascii=False).casefold()
    return [
        item for item in review.get("unsupported") or []
        if any(quote.casefold() in text for quote in _QUOTED.findall(item))
    ]
