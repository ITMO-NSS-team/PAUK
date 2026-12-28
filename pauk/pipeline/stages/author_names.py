"""Russian and English name parts for authors.

OpenAlex serves a single romanized display name ("Nikolay O. Nikitin",
sometimes Cyrillic or mixed) as name_raw. This stage splits it, and every
known spelling variant, into surname/first name/second name (patronymic) in
Russian and English, and composes name_ru and name_en (one flat "surname first
name second name" string per language, matching gui/nodes.py's author_label()).

1. Catalog match, for identity and the academic degree only. A CSV of
   official ITMO staff records (columns: name_ru, surname, name, patronymic,
   degree) is matched against the display name and variants in a shared
   folded-transliteration space that survives romanization differences
   (Alexey/Aleksei) and initials ("N. O. Nikitin"). A match fills the degree.
   Keys that fit more than one catalog row are dropped, so a namesake never
   inherits someone else's official record.

2. LLM name split. Each person needing a fresh attempt is sent to an LLM
   (self.config.llm_model) with name_raw, name_variants and every catalog row
   sharing a folded surname token, a broader net than the strict match so the
   model can disambiguate namesakes. The reply is checked for types and for
   catalog matches that contradict the source, then name guards run before the four
   mandatory name parts are checked: _guard_invented_second_name drops a
   patronymic invented from a bare initial; _guard_misclassified_second_name
   folds a second_name that does not look like a patronymic back into
   first_name (e.g. Spanish "Pedro Luis González"); _guard_broken_transliteration
   fixes or drops a *_ru field that is not in Cyrillic. A completeness check
   also rejects shortening an unambiguous full part to initials in either
   or both languages. An incomplete reply gets
   one corrective retry. A catalog conflict gets a retry without the catalog,
   even if the usual retry was already spent. An exhausted or failed call falls back to
   reverse transliteration (to_cyrillic) for name_ru only, is marked FAILED and
   is retried on the next run without overwriting an earlier complete split.
   This runs for external persons too; the graph carries their split.

A catalog match is also an identity statement: one row is one employee, so two
person records resolving to the same row are one researcher. The dedup stage
folds on that (see staff_id and rule 4 in dedup.py), which is why the matching
is reachable before naming runs.

The catalog contains personal data and is never committed; the stage refuses to
run when the file is missing. Default location: data/static/russian_names.csv,
overridable via PAUK_RUSSIAN_NAMES_FILE.
"""

from __future__ import annotations

import csv
import difflib
import logging
import re
import threading
import unicodedata
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path

from pauk.models import Person
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.sources.llm import (
    BadRequestGuard,
    ChatCompletionsClient,
    LlmClient,
    kill_running_clis,
    llm_client,
    require_http_credentials,
    resume_clis,
)
from pauk.storage import LlmLogStore

from .base import EnrichmentStage

logger = logging.getLogger(__name__)

CATALOG_FILENAME = "russian_names.csv"


def catalog_path(config) -> Path:
    """Where the staff catalog lives for this configuration."""
    return Path(config.russian_names_file or config.static_dir / CATALOG_FILENAME)



_CYR_TO_LAT = {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "g",
    "д": "d",
    "е": "e",
    "ё": "e",
    "ж": "zh",
    "з": "z",
    "и": "i",
    "й": "i",
    "к": "k",
    "л": "l",
    "м": "m",
    "н": "n",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "у": "u",
    "ф": "f",
    "х": "h",
    "ц": "ts",
    "ч": "ch",
    "ш": "sh",
    "щ": "sch",
    "ъ": "",
    "ы": "i",
    "ь": "",
    "э": "e",
    "ю": "iu",
    "я": "ia",
}
_FOLD_RULES = (
    ("shch", "sch"),
    ("kh", "h"),
    ("x", "ks"),
    ("yo", "e"),
    ("yu", "iu"),
    ("ya", "ia"),
    ("j", "i"),
    ("y", "i"),
    ("nder", "ndr"),
    ("ine", "in"),
    ("eter", "etr"),
)

_HOMOGLYPHS = {
    "А": "A",
    "В": "B",
    "С": "C",
    "Е": "E",
    "Н": "H",
    "К": "K",
    "М": "M",
    "О": "O",
    "Р": "P",
    "Т": "T",
    "Х": "X",
    "а": "a",
    "е": "e",
    "о": "o",
    "р": "p",
    "с": "c",
    "х": "x",
    "у": "y",
}
_HOMOGLYPHS_TO_CYRILLIC = {latin: cyrillic for cyrillic, latin in _HOMOGLYPHS.items()}


def _is_cyrillic(char: str) -> bool:
    return "Ѐ" <= char <= "ӿ"


def _alphabet_vote(text: str) -> int:
    """+1 when the text reads as Latin, -1 as Cyrillic, 0 when undecided.

    Homoglyphs cast no vote: they are the characters in question, and in
    "А. А. Маrmalyuk" they outnumber the letters that settle the spelling.
    """
    latin = sum(
        1
        for char in text
        if char.isalpha() and not _is_cyrillic(char) and char not in _HOMOGLYPHS_TO_CYRILLIC
    )
    cyrillic = sum(1 for char in text if _is_cyrillic(char) and char not in _HOMOGLYPHS)
    return (latin > cyrillic) - (cyrillic > latin)


def _unmix_alphabets(value: str) -> str:
    """Move homoglyphs into the alphabet their own word is written in.

    The vote is per word rather than per name: "Maria Алексеевна Yaroslavova"
    has a Cyrillic word between two Latin ones, and a whole-name vote would
    rewrite the patronymic into a mixture. A word of only initials has no vote
    and follows the name.
    """
    whole = _alphabet_vote(value)
    words = []
    for word in value.split(" "):
        vote = _alphabet_vote(word) or whole
        table = _HOMOGLYPHS if vote > 0 else _HOMOGLYPHS_TO_CYRILLIC if vote < 0 else {}
        words.append("".join(table.get(char, char) for char in word))
    return " ".join(words)


def _fold(value: str) -> str:
    # Punctuation separates name parts rather than belonging to them: OpenAlex
    # serves "Ivanov, Ilya" beside "Ilya Ivanov", and a comma left in the
    # folded key keeps the two apart.
    folded = " ".join(
        _unmix_alphabets(value).replace(".", " ").replace(",", " ").split()
    ).casefold()
    folded = "".join(_CYR_TO_LAT.get(ch, ch) for ch in folded)
    for src, dst in _FOLD_RULES:
        folded = folded.replace(src, dst)
    # A lone Latin "c" spells к in a romanized Russian name (Victoria,
    # Nicolay); in "ch" it is ч and in "sch" щ, so both keep their spelling.
    folded = re.sub(r"c(?!h)", "k", folded)
    return re.sub(r"i{2,}", "i", folded)



_REVERSE_RULES: tuple[tuple[str, str], ...] = (
    ("shch", "щ"),
    ("sch", "щ"),
    ("yo", "ё"),
    ("jo", "ё"),
    # A y/i closing a diphthong before a consonant is й (Zaytsev, Voytenko,
    # Seyfullin). Before a vowel it is not (Nikolayev stays Николаев), and
    # plain "ai" only closes one before "ts"; otherwise Mikhail becomes Михайл.
    (r"ay(?=[bcdfghjklmnpqrstvwxz])", "ай"),
    (r"ey(?=[bcdfghjklmnpqrstvwxz])", "ей"),
    (r"oy(?=[bcdfghjklmnpqrstvwxz])", "ой"),
    (r"ai(?=ts)", "ай"),
    (r"ei(?=ts)", "ей"),
    ("zh", "ж"),
    ("kh", "х"),
    ("ts", "ц"),
    ("ch", "ч"),
    ("sh", "ш"),
    # ya spells ья only after the consonants where a soft sign dominates
    # (Ulyanov, Lukyanov, Kasyanov, Tretyakov, Dyakonov). After the others
    # it is plain я (Kudryavtsev, Ryabov, Myasnikov), and yu after any
    # consonant is plain ю (Kolyubin, Klyuev).
    (r"(?<=[dklnstz])ya", "ья"),
    ("yu", "ю"),
    ("ju", "ю"),
    ("ya", "я"),
    ("ja", "я"),
    (r"^iu", "ю"),
    (r"iy$", "ий"),
    (r"ij$", "ий"),
    (r"yy$", "ый"),
    (r"yj$", "ый"),
    # A closing "yi" is the ый ending (Rudyi, Bezrodnyi); inside a word the
    # same pair is a soft sign (Ilyina).
    (r"yi$", "ый"),
    (r"(?<=[bcdfghklmnpqrstvwxz])yi", "ьи"),
    (r"iia$", "ия"),
    (r"ii$", "ий"),
    (r"aia$", "ая"),
    (r"ia$", "ия"),
    (r"ei$", "ей"),
    (r"ai$", "ай"),
    (r"(?<=[bcdfghklmnpqrstvwxz])y$", "ий"),
    # Two-char lookbehind keeps two-letter names ("Li") out of this rule.
    (r"(?<=\w[bcdfghklmnpqrstvwxz])i$", "ий"),
    # "y" joining two vowels is a hiatus filler, not a letter of its own
    # (Nikolayev, Sergeyev); after a consonant before "e" it is a soft sign
    # (Vasilyev, Grigoryev).
    (r"(?<=[bcdfghklmnpqrstvwxz])y(?=e)", "ь"),
    (r"(?<=[aeiou])y(?=[aeiou])", ""),
    # Leading "ye" is е (Yevgeny, Yelena); leading ya/yu are already gone.
    (r"^ye", "е"),
    (r"y$", "й"),
    ("x", "кс"),
)

# Common given names whose per-character transliteration comes out wrong
# ("Ilya" -> "Илия", "Olga" -> "Олга", "Alexander" -> "Александер"). Keyed
# by the folded romanized form, so every spelling variant (Ilya/Ilia/Ilja,
# Pyotr/Petr, Tatiana/Tatyana) lands on one entry. These are common first
# names, not personal data, so they can live in the repository.
_GIVEN_NAMES = {
    "ilia": "Илья",
    "olga": "Ольга",
    "igor": "Игорь",
    "daria": "Дарья",
    "tatiana": "Татьяна",
    "petr": "Пётр",
    "piotr": "Пётр",
    "fedor": "Фёдор",
    "semen": "Семён",
    "liubov": "Любовь",
    "ielena": "Елена",
    "iakov": "Яков",
    "aleksander": "Александр",
    "aleksandr": "Александр",
    "eugene": "Евгений",
    "viacheslav": "Вячеслав",
    "liudmila": "Людмила",
    "eduard": "Эдуард",
    "artem": "Артём",
    "olesia": "Олеся",
    "nikita": "Никита",
    "lev": "Лев",
}

_SINGLE = {
    "a": "а",
    "b": "б",
    "c": "к",
    "d": "д",
    "e": "е",
    "f": "ф",
    "g": "г",
    "h": "х",
    "i": "и",
    "j": "й",
    "k": "к",
    "l": "л",
    "m": "м",
    "n": "н",
    "o": "о",
    "p": "п",
    "q": "к",
    "r": "р",
    "s": "с",
    "t": "т",
    "u": "у",
    "v": "в",
    "w": "в",
    "y": "ы",
    "z": "з",
    "'": "ь",
    "’": "ь",
}


def _word_to_cyrillic(word: str) -> str:
    lower = word.casefold()
    for pattern, replacement in _REVERSE_RULES:
        # "Yuri" -> "юri" -> "юrий": a rule may fire on a partially
        # converted string, so lookbehinds list Latin consonants only.
        lower = re.sub(pattern, replacement, lower)
    converted = "".join(_SINGLE.get(ch, ch) for ch in lower)
    # "S.S." is initials, not a word that merely starts with a capital.
    if word.isupper():
        return converted.upper()
    if word[:1].isupper():
        converted = converted[:1].upper() + converted[1:]
    return converted


def _part_to_cyrillic(part: str) -> str:
    known = _GIVEN_NAMES.get(_fold(part))
    if known is not None:
        return known if part[:1].isupper() else known.casefold()
    if "." in part:
        # "I.Yu." is two initials glued together, and each one is
        # capitalized on its own - converting the whole thing as one word
        # would leave "И.ю.".
        return ".".join(_word_to_cyrillic(piece) if piece else "" for piece in part.split("."))
    return _word_to_cyrillic(part)


def to_cyrillic(name: str) -> str:
    """Reverse-transliterate a romanized Russian name, word by word."""
    return " ".join(
        "-".join(_part_to_cyrillic(part) for part in word.split("-")) for word in name.split()
    )




def _record_id(row: dict) -> str:
    """Stable identity of one catalog record, in the folded name space."""
    return "|".join(_fold(row.get(field) or "") for field in ("surname", "name", "patronymic"))


class RussianNamesCatalog:
    """Official staff records indexed by folded romanized name keys."""

    def __init__(self, rows: list[dict]) -> None:
        rows = self._fold_repeated(rows)
        self.rows = rows
        keyed: dict[str, list[dict]] = {}
        spelled_out: set[str] = set()
        for row in rows:
            for key, spells_the_name_out in self._keyed_forms(row).items():
                keyed.setdefault(key, []).append(row)
                if spells_the_name_out:
                    spelled_out.add(key)
        # Two rows behind one key = namesakes: matching would hand one
        # person the other's official record, so the key is unusable for
        # match()/staff_id() below, so it is kept out of by_key entirely.
        self.by_key = {key: rows[0] for key, rows in keyed.items() if len(rows) == 1}
        # The same keys, kept for the panel to ask about: the rules cannot
        # choose between two namesakes, somebody at the university can.
        # Spelled-out forms only: "A. Kuznetsov" stands for every Kuznetsov
        # on an A, including ones this catalog does not list.
        self.namesakes_by_key = {
            key: rows for key, rows in keyed.items()
            if len(rows) > 1 and key in spelled_out
        }
        # Identity is claimed only from forms that spell the given name out.
        # "A. Duhanov" is good enough to fill a card, but it stands for every
        # Duhanov whose given name starts with an A, including ones the catalog
        # does not list, so folding person records on it would merge namesakes.
        self.identity_by_key = {key: row for key, row in self.by_key.items() if key in spelled_out}
        # Unlike by_key, namesakes are the point here: _name_split_candidates
        # wants every row sharing a surname, so nothing is dropped.
        by_surname: dict[str, list[dict]] = {}
        for row in rows:
            by_surname.setdefault(_fold(row.get("surname") or ""), []).append(row)
        self.by_surname = by_surname

    @staticmethod
    def _fold_repeated(rows: list[dict]) -> list[dict]:
        """One row per employee, however many times the file lists them.

        Two rows naming one employee would read as namesakes and their shared
        key would be dropped, so repeated rows are merged instead, the fuller
        value of each field winning (a record with the degree beats one without).
        """
        merged: dict[tuple[str, str, str], dict] = {}
        for row in rows:
            key = (
                _fold(row.get("surname") or ""),
                _fold(row.get("name") or ""),
                _fold(row.get("patronymic") or ""),
            )
            kept = merged.get(key)
            if kept is None:
                merged[key] = dict(row)
                continue
            for field, value in row.items():
                if (value or "").strip() and not (kept.get(field) or "").strip():
                    kept[field] = value
        return list(merged.values())

    @classmethod
    def load(cls, path: Path) -> RussianNamesCatalog:
        if not path.exists():
            raise FileNotFoundError(
                f"russian names catalog not found: {path}; the file is kept out of "
                "the repository (personal data); place it there or point "
                "PAUK_RUSSIAN_NAMES_FILE at it"
            )
        with path.open(encoding="utf-8-sig", newline="") as fh:
            rows = [row for row in csv.DictReader(fh) if (row.get("surname") or "").strip()]
        return cls(rows)

    @classmethod
    def load_if_present(cls, path: Path) -> RussianNamesCatalog | None:
        """The catalog when it is on disk, None when it is not.

        Naming requires the catalog and calls load(); dedup treats it as one
        signal among several and must work without the file.
        """
        return cls.load(path) if path.exists() else None

    @staticmethod
    def _initials(name: str, folded: str) -> set[str]:
        """Every folded form the initial of this name part can arrive as.

        A Cyrillic letter does not always fold to a single character, so an
        initial has two readings: "Ю" folds to "iu" and matches a citation
        spelling "Yu.", while "Y." folds to "i" and needs the first character
        alone. Both are keyed.
        """
        return {form for form in (folded[:1], _fold(name[:1]) if name else "") if form}

    @classmethod
    def _keyed_forms(cls, row: dict) -> dict[str, bool]:
        """Every folded form of one record -> does it spell the given name out.

        The initials forms are listed last on purpose: when a record's given
        name is a single letter, its spelled-out form equals its initials form
        and the later, stricter value wins.
        """
        first_name = (row.get("name") or "").strip()
        patronymic_name = (row.get("patronymic") or "").strip()
        first = _fold(first_name)
        surname = _fold(row.get("surname") or "")
        patronymic = _fold(patronymic_name)
        if not first or not surname:
            return {}
        spelled = len(first) > 1
        first_initials = cls._initials(first_name, first)
        forms = {f"{first} {surname}": spelled, f"{surname} {first}": spelled}
        if patronymic:
            forms[f"{first} {patronymic} {surname}"] = spelled
            forms[f"{surname} {first} {patronymic}"] = spelled
            for patronymic_initial in cls._initials(patronymic_name, patronymic):
                forms[f"{first} {patronymic_initial} {surname}"] = spelled
                for first_initial in first_initials:
                    forms[f"{first_initial} {patronymic_initial} {surname}"] = False
                    forms[f"{surname} {first_initial} {patronymic_initial}"] = False
        for first_initial in first_initials:
            forms[f"{first_initial} {surname}"] = False
            forms[f"{surname} {first_initial}"] = False
        return forms

    def staff_id(self, person: Person) -> str | None:
        """The staff record this person certainly is, if the catalog says so.

        Unlike match(), which accepts an initials-only hit, this only answers on
        a form that spells the given name out (dedup folds persons on it), and
        only when no other spelling of the person argues against the record.
        """
        for name in (person.name_raw, *person.name_variants):
            if not name:
                continue
            row = self.identity_by_key.get(_fold(name))
            if row is not None:
                return None if self._contradicts(person, row) else _record_id(row)
        return None

    def namesakes(self, person: Person) -> list[dict]:
        """The catalog records this person's name cannot be told apart from.

        Empty when the name resolves to one record, to none, or is written down
        to initials (the candidates are then not a closed set).

        The first spelling that hits is the answer, so a person is asked about
        once.
        """
        for name in (person.name_raw, *person.name_variants):
            if not name:
                continue
            rows = self.namesakes_by_key.get(_fold(name))
            if rows:
                return rows
        return []

    @staticmethod
    def _contradicts(person: Person, row: dict) -> bool:
        """A variant cannot override a conflicting given name or patronymic in the display name."""
        parts = _catalog_source_name_parts(person.name_raw or "", [row])
        return catalog_patronymic_conflicts(parts, row) or not catalog_given_name_matches(
            person.name_raw, person.name_variants, row, raw_parts=parts,
        )

    def match(self, person: Person) -> dict | None:
        """The official record to name this person from, if there is one.

        Looser than staff_id: an initials-only hit is enough to fill a card,
        since an error shows a wrong patronymic rather than merging employees.
        A record the display name contradicts is still refused (e.g. "Дмитриев
        Алексей Андреевич" under "A. D. Dmitriev").
        """
        for name in (person.name_raw, *person.name_variants):
            if not name:
                continue
            row = self.by_key.get(_fold(name))
            if row is not None:
                return None if self._contradicts(person, row) else row
        return None



NAME_SPLIT_PROMPT = """You are extracting an author's name for an ITMO research publication,
split into surname / first name / second name (patronymic), separately in Russian and
in English.

Raw name as given by the data source (OpenAlex) - may be Latin script, Cyrillic, or mixed:
  {name_raw}

Other known spellings of the same person (sometimes one of these spells the name out more fully):
  {variants}

Candidate records from the official ITMO staff directory sharing the same surname
(a candidate may be a namesake - not necessarily the same person):
{candidates}

Task: extract the person's surname, first name and second name (patronymic), separately in
Russian and in English.

STRICT rules - follow exactly, do not deviate:
1. Check the candidate list FIRST, before anything else. If a candidate is plausibly this
   same person (surname and full given name or given initial match, and the patronymic does
   not contradict it), set matched_candidate to its index and copy its surname/name/patronymic verbatim
   into the *_ru fields - the directory is ground truth. Do not retype, correct, or
   rephrase them.
2. If several candidates could plausibly be this person and you cannot tell which, set
   matched_candidate to null. Never guess between namesakes.
3. Extraction only, never invention of MISSING information:
   - If a name part is spelled out in full somewhere in the input, extract it in full
     in BOTH languages. A shorter spelling among the variants must not override it.
     Transcribing a known full name into the other script is not inventing an expansion.
     For example, Alexey Mihajlovich Kashevnik plus a variant "Кашевник А. М."
     requires first_name_ru="Алексей" and second_name_ru="Михайлович", not "А"/"М".
     Likewise a known "Андреевич" requires a full second_name_en, not "A".
   - If a name part appears ONLY as a bare initial (e.g. "I." in "I. Ivanov"), extract
     exactly that: a single letter, WITHOUT a period. Do not expand an initial into a full
     name you are not certain of - not even a "standard" or "common" expansion, and not from
     anything you may know about a real person of that name. A bare initial with no matching
     candidate stays a bare initial.
   - If a name part does not appear anywhere in the input and no matched candidate resolves
     it, leave it null. Do not guess a plausible-sounding value.
   - Concrete failure to avoid: given "Valentine G. Nenajdenko" with no matching candidate,
     the correct second_name_en is "G" (the bare initial, kept as-is) - NOT "Gennadievich" or
     any other expansion, even though that happens to be a common Russian patronymic starting
     with G. Knowing that "G." commonly stands for some real patronymic is not the same as
     this specific input telling you which one - if you find yourself supplying a value the
     input itself does not spell out, stop and use null (or the bare initial) instead.
4. surname_ru and first_name_ru (and second_name_ru when a patronymic is known) must ALWAYS
   be filled, in Cyrillic, for every person - Russian, foreign, anyone. This is a practical
   Russian transcription of whatever name you extracted in rule 3, not a judgement about the
   person's nationality: "Salvy Russo" still gets a surname_ru/first_name_ru (a natural
   Russian transcription, e.g. "Руссо"/"Сальви"). Use the conventional Russian transcription
   a Russian text would actually use, not a mechanical letter-by-letter mapping.
5. second_name (the patronymic) means specifically that: a name derived from the father's
   given name, the way Russian and some other Slavic/Orthodox naming traditions use it. It is
   NOT a generic "whatever word sits in the middle" slot. Many naming traditions have no
   patronymic at all but do have more than one given name - Spanish "Pedro Luis González"
   (two given names, one surname, no patronymic), Portuguese, many Western double given names.
   When a name has multiple given-name-position words and none of them is recognizably a
   patronymic, put all of them in first_name/first_name_ru as one space-separated string and
   leave second_name_ru/second_name_en null - do not force a plausible-looking word into the
   patronymic slot just because of its position.
6. second_name_ru/second_name_en does not exist for everyone even among names that do use
   patronymics. Leave both null rather than inventing one - this is the one pair of fields
   allowed to legitimately stay empty, and rule 3's ban on invention applies to it most of
   all. Before writing a non-null second_name, check yourself: is this exact value spelled
   out somewhere in the raw name or the known variants, or copied verbatim from a matched
   candidate? If the honest answer is no, it must be null - "it's a plausible patronymic" is
   not a yes.
7. English spelling should be the natural/common form a person would actually use, not a
   mechanical letter-by-letter conversion - unless a matched candidate gives you the Russian
   form to transliterate, in which case transliterate that.

Reply with STRICT valid JSON only, no markdown, no text outside the JSON:
{{"matched_candidate": null,
  "surname_ru": null, "first_name_ru": null, "second_name_ru": null,
  "surname_en": null, "first_name_en": null, "second_name_en": null,
  "reason": "one short sentence"}}
"""


_DOTTED_INITIALS = {
    "kh", "shch", "yo", "jo", "yu", "ju", "ya", "ja",
    *(part for part in _CYR_TO_LAT.values() if len(part) > 1),
}


def _is_source_initial(value: str) -> bool:
    return _is_bare_initial(value) or (
        value.endswith(".") and value[:-1].casefold() in _DOTTED_INITIALS
    )


def source_name_parts(name: str) -> tuple[str, list[str]]:
    """Split citation spellings while keeping periods on initials such as Yu."""
    if "," in name:
        surname, _, given_names = name.partition(",")
        return _fold(surname), re.findall(r"[^\s.,]+\.?", given_names)

    tokens = re.findall(r"[^\s.]+\.?", name)
    if not tokens:
        return "", []
    if len(tokens) > 1 and all(map(_is_source_initial, tokens[1:])):
        return _fold(tokens[0]), tokens[1:]
    return _fold(tokens[-1]), tokens[:-1]


def _is_full_surname_first(folded_name: str, row: dict) -> bool:
    """Recognize a comma-free surname-first full name using the exact catalog key."""
    parts = [_fold(row.get(field) or "") for field in ("surname", "name", "patronymic")]
    return all(parts) and folded_name == " ".join(parts)


def _catalog_source_name_parts(name: str, candidates: list[dict]) -> tuple[str, list[str]]:
    folded = _fold(name)
    for row in candidates:
        if _is_full_surname_first(folded, row):
            return _fold(row["surname"]), row["name"].split()
    return source_name_parts(name)


def catalog_patronymic_conflicts(parts: tuple[str, list[str]], row: dict) -> bool:
    """Check a display spelling with one given name and one middle name or initial."""
    surname, names = parts
    patronymic = _fold(row.get("patronymic") or "")
    if not patronymic or len(names) != 2 or surname != _fold(row.get("surname") or ""):
        return False
    if len(_fold(row.get("name") or "").split()) != 1:
        return False
    middle = _fold(names[1])
    return not patronymic.startswith(middle) if _is_source_initial(names[1]) else middle != patronymic


def catalog_given_name_matches(
    name_raw: str | None, variants: list[str], row: dict, *,
    raw_parts: tuple[str, list[str]] | None = None,
) -> bool:
    """Check that the spelling supports this surname and given name together."""
    surname = _fold(row.get("surname") or "")
    given_name = (row.get("name") or "").strip()
    given_tokens = _fold(given_name).split()
    if not surname or not given_tokens:
        return False

    def matches(tokens: list[str]) -> bool:
        if not tokens:
            return False
        if _is_source_initial(tokens[0]):
            return _fold(tokens[0]) in RussianNamesCatalog._initials(given_name, given_tokens[0])
        return [_fold(token) for token in tokens[:len(given_tokens)]] == given_tokens

    raw_surname, raw_given = raw_parts or _catalog_source_name_parts(name_raw or "", [row])
    if raw_surname == surname and raw_given:
        return matches(raw_given)
    for variant in variants:
        variant_surname, variant_given = _catalog_source_name_parts(variant, [row])
        if variant_surname == surname and matches(variant_given):
            return True
    return False


def _name_split_candidates(catalog: RussianNamesCatalog, person: Person) -> list[dict]:
    """Every catalog row sharing a folded surname with any known spelling of this person.

    A deliberately broad net (unlike the strict match() used for identity and
    degree): the LLM does the namesake disambiguation that match() declines.
    Uses catalog.by_surname to avoid scanning thousands of rows per person.
    """
    surnames = set()
    for name in (person.name_raw, *person.name_variants):
        if not name:
            continue
        folded = _fold(name)
        row = catalog.by_key.get(folded)
        exact_rows = (row,) if row is not None else catalog.namesakes_by_key.get(folded, ())
        exact_surnames = {
            _fold(candidate["surname"]) for candidate in exact_rows
            if _is_full_surname_first(folded, candidate)
        }
        surnames.update(exact_surnames or (source_name_parts(name)[0],))
    seen: set[tuple] = set()
    candidates: list[dict] = []
    # Sorted so the candidate indices matched_candidate refers to are stable
    # across runs regardless of set iteration order.
    for surname in sorted(surnames):
        for row in catalog.by_surname.get(surname, ()):
            key = (row.get("surname"), row.get("name"), row.get("patronymic"))
            if key not in seen:
                seen.add(key)
                candidates.append(row)
    return candidates


def _build_name_split_prompt(person: Person, candidates: list[dict]) -> str:
    candidates_text = (
        "\n".join(
            f"{i}. surname={c.get('surname')!r} name={c.get('name')!r} "
            f"patronymic={c.get('patronymic') or ''!r} name_ru={c.get('name_ru') or ''!r}"
            for i, c in enumerate(candidates)
        )
        or "(no candidates with this surname in the directory)"
    )
    # Same _unmix_alphabets pass as matching, so the model is not handed a
    # stray Cyrillic homoglyph inside a Latin name ("I. А. Zelinskaya").
    variants = ", ".join(_unmix_alphabets(v) for v in person.name_variants) or "(none)"
    return NAME_SPLIT_PROMPT.format(
        name_raw=_unmix_alphabets(person.name_raw or ""),
        variants=variants,
        candidates=candidates_text,
    )


def _is_bare_initial(value: object) -> bool:
    """A name part that reduces to a single letter, with or without a trailing period.

    Rule 3 asks the model to omit the period, but real replies often carry one
    ("N.", "E."), so both forms count as an initial the model refused to expand.
    """
    if not isinstance(value, str):
        return False
    stripped = value.strip().rstrip(".")
    return len(stripped) == 1 and stripped.isalpha()


_TRACEABLE_RATIO = 0.90


def _plausibly_in_source(value: str, haystack_tokens: list[str]) -> bool:
    """Whether a folded value is close enough to some word in the source to be a transliteration of it.

    Full-string containment misses edges _fold does not resolve: Cyrillic "ь"
    folds to nothing while the English spelling adds an "i" ("Анатольевна" folds
    to "anatolevna", "Anatolievna" to "anatolievna"). A per-word similarity ratio
    tolerates that drift while requiring resemblance to one specific word, so a
    short coincidental match (an invented "Fedorenko" vs the source's "Fedorov")
    does not pass.

    The 0.90 threshold comes from measured ratios: genuine drift pairs
    (Анатольевна/Anatolievna, Юрьевич/Yurievich) score 0.94-1.0, the closest
    invented near-miss only 0.75. It sits near the genuine floor, favouring
    catching invented values over occasionally nulling a genuine patronymic.
    """
    stem = _fold(value)
    if not stem:
        return False
    return any(
        difflib.SequenceMatcher(None, stem, token).ratio() >= _TRACEABLE_RATIO
        for token in haystack_tokens
    )


def _guard_invented_second_name(person: Person, parsed: dict, candidates: list[dict]) -> dict:
    """Null a second_name (patronymic) the model invented from a bare initial, in place.

    Models break the prompt's ban on this fairly often (e.g. turning
    "Valentine G. Nenajdenko" into second_name_en "Gennadievich"). A directory
    match (matched_candidate) is trusted; anything else must be traceable to the
    input, which includes the candidate rows shown to the model: the model may
    copy a real patronymic from a candidate while leaving matched_candidate null.
    """
    if parsed.get("matched_candidate") is not None:
        return parsed
    haystack_tokens = [
        _fold(token)
        for name in (person.name_raw, *person.name_variants,
                     *(row.get(key) for row in candidates for key in ("surname", "name", "patronymic")))
        if name
        for token in name.replace(",", " ").split()
    ]
    for field in ("second_name_ru", "second_name_en"):
        value = parsed.get(field)
        if not value or _is_bare_initial(value) or _plausibly_in_source(value, haystack_tokens):
            continue
        parsed[field] = None
        parsed["reason"] = (
            f"{parsed.get('reason') or ''} [dropped invented {field}={value!r}: "
            "not in source text, no directory match]"
        ).strip()
    return parsed


def _guard_broken_transliteration(parsed: dict) -> dict:
    """Fix or null a *_ru field that isn't actually in Cyrillic, in place.

    Two failures show up as a Latin letter in a *_ru field:
    - A bare initial ("I", "A") is allowed by rule 3 when only an initial is
      known; it is converted with to_cyrillic, not discarded.
    - An unusual Latin character (e.g. Polish "ł") defeats the model mid-word
      ("Małgorzata" comes back as "Маłgorzata"). Rule 4 requires full Cyrillic,
      and a partly Latin field is worse than an empty one.
    """
    for field in ("surname_ru", "first_name_ru", "second_name_ru"):
        value = parsed.get(field)
        if not value or not any(char.isalpha() and not _is_cyrillic(char) for char in value):
            continue
        if _is_bare_initial(value):
            parsed[field] = to_cyrillic(value)
            continue
        parsed[field] = None
        parsed["reason"] = (
            f"{parsed.get('reason') or ''} [dropped broken {field}={value!r}: not fully Cyrillic]"
        ).strip()
    return parsed


# The suffix proves nothing (Бабич, Ходасевич are surnames), but a word in the
# patronymic slot without it is likely a second given name forced there.
_PATRONYMIC_LIKE_RU = re.compile(
    r"(ович|евич|ьевич|иевич|овна|евна|ьевна|иевна|инична|ична|славна|^ильич)$", re.IGNORECASE
)
_PATRONYMIC_LIKE_EN = re.compile(
    r"(ovich|evich|yevich|iyevich|ovna|evna|yevna|iyevna|inichna|slavna|^il[y'’]?ich)$", re.IGNORECASE
)


def _guard_misclassified_second_name(parsed: dict) -> dict:
    """Fold a second_name back into first_name, in place, if it does not look like a patronymic.

    _guard_invented_second_name misses this case because the word is in the
    source, just extracted into the wrong field. A directory match is trusted
    (it can return an unusual but real patronymic); otherwise a non-initial
    value without a patronymic-shaped ending is moved to first_name.
    """
    if parsed.get("matched_candidate") is not None:
        return parsed
    for second_field, first_field, pattern in (
        ("second_name_ru", "first_name_ru", _PATRONYMIC_LIKE_RU),
        ("second_name_en", "first_name_en", _PATRONYMIC_LIKE_EN),
    ):
        value = parsed.get(second_field)
        if not value or _is_bare_initial(value) or pattern.search(value):
            continue
        parsed[first_field] = f"{parsed.get(first_field) or ''} {value}".strip()
        parsed[second_field] = None
        parsed["reason"] = (
            f"{parsed.get('reason') or ''} [{second_field}={value!r} doesn't look like a "
            f"patronymic, folded into {first_field}]"
        ).strip()
    return parsed


REQUIRED_NAME_FIELDS = ("surname_ru", "first_name_ru", "surname_en", "first_name_en")
_NAME_FIELDS = (*REQUIRED_NAME_FIELDS, "second_name_ru", "second_name_en")
_SEMANTIC_ATTEMPTS = 2


def _normalize_name_split_response(parsed: dict, candidate_count: int) -> dict:
    """Return a normalized copy after validating the response's basic shape.

    Required-field completeness is checked after the deterministic guards:
    the second-name classifier can legitimately move a value into first_name,
    while the transliteration guard can invalidate a required Russian field.
    """
    if not isinstance(parsed, dict):
        raise ValueError(f"name split response must be an object, got {type(parsed).__name__}")
    normalized = dict(parsed)
    for field in _NAME_FIELDS:
        value = normalized.get(field)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError(f"{field} must be a string or null")
        normalized[field] = value.strip() or None

    reason = normalized.get("reason")
    if reason is not None:
        if not isinstance(reason, str):
            raise ValueError("reason must be a string or null")
        normalized["reason"] = reason.strip() or None

    matched_candidate = normalized.get("matched_candidate")
    if matched_candidate is not None:
        if isinstance(matched_candidate, bool) or not isinstance(matched_candidate, int):
            raise ValueError("matched_candidate must be an integer or null")
        if not 0 <= matched_candidate < candidate_count:
            raise ValueError(
                f"matched_candidate index {matched_candidate} is outside the {candidate_count} candidates"
            )
    return normalized


def _is_latin_letter(char: str) -> bool:
    return char.isalpha() and "LATIN" in unicodedata.name(char, "")


def required_name_field_issues(values: Mapping[str, object]) -> dict[str, str]:
    """Return every violation of the completed author-name contract."""
    issues = {}
    for field in REQUIRED_NAME_FIELDS:
        value = values.get(field)
        if not isinstance(value, str) or not value.strip():
            issues[field] = "must be a non-empty string"
            continue
        letters = [char for char in value if char.isalpha()]
        if not letters:
            issues[field] = "must contain at least one letter"
            continue
        belongs_to_alphabet = _is_cyrillic if field.endswith("_ru") else _is_latin_letter
        if any(not belongs_to_alphabet(char) for char in letters):
            alphabet = "Cyrillic" if field.endswith("_ru") else "Latin"
            issues[field] = f"must contain only {alphabet} letters"
    return issues


def _validate_required_name_fields(parsed: dict) -> None:
    """Enforce the invariant represented by a completed author_names state."""
    issues = required_name_field_issues(parsed)
    if issues:
        details = "; ".join(f"{field}: {reason}" for field, reason in issues.items())
        raise ValueError(f"invalid required name fields: {details}")


_ROMANIZED_INITIALS = {"zh", "kh", "sh", "shch", "sch", "ch", "ts", "yu", "ya", "yo", "ye", "ju", "ja", "iu", "ia"}


def _name_words(value: str, *, keep_compounds: bool = False) -> list[str]:
    if not keep_compounds:
        value = value.replace("-", " ")
    return re.findall(r"['’]?[^\W\d_]+(?:[-'’][^\W\d_]+)*", value)


def _full_word(word: str) -> bool:
    return len(_fold(word)) > 2 and not _is_bare_initial(word) and word.casefold() not in _ROMANIZED_INITIALS


def _full_part_from_source(part: str, parsed: dict, spellings: list[str]) -> str | None:
    """Find a unique source spelling for an initial or an omitted patronymic."""
    values = [parsed.get(f"{part}_{lang}") for lang in ("ru", "en")]
    omitted = part == "second_name" and not any(values)
    if not omitted and not any(_is_bare_initial(value) for value in values):
        return None
    initials = {_fold(value) for value in values if value}
    if not all(initials) or any(
        not _is_bare_initial(value) and value.rstrip(".").casefold() not in _ROMANIZED_INITIALS
        for value in values if value
    ):
        return None

    sources = []
    for spelling in spellings:
        clean = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", spelling)
        sources.append({_fold(word): word for word in _name_words(clean, keep_compounds=True)})
    required = {}
    for other in ("surname", "first_name", "second_name"):
        if other == part:
            continue
        forms = [
            {_fold(word) for word in _name_words(value, keep_compounds=True)}
            for lang in ("ru", "en")
            if (value := parsed.get(f"{other}_{lang}")) and not _is_bare_initial(value)
        ]
        if any(form and form <= source.keys() for form in forms for source in sources):
            required[other] = forms
    identity = "first_name" if part == "surname" else "surname"
    # Without a middle initial, both other parts must match in the same spelling.
    if identity not in required or (omitted and "first_name" not in required):
        return None

    used = set().union(*(form for forms in required.values() for form in forms))
    matches = {}
    for source in sources:
        if not all(any(form and form <= source.keys() for form in forms) for forms in required.values()):
            continue
        if part == "surname" and any(_is_bare_initial(word) for word in source.values()):
            continue
        for token, word in source.items():
            if token in used or not all(token.startswith(initial) for initial in initials):
                continue
            if not _full_word(word):
                continue
            patronymic = bool(_PATRONYMIC_LIKE_RU.search(word) or _PATRONYMIC_LIKE_EN.search(word))
            if part != "surname" and patronymic != (part == "second_name"):
                continue
            key = token.replace("'", "").replace("’", "")
            if part == "second_name":
                # Normalize the soft sign in variants such as Vitalievich and Vital'evich.
                key = re.sub(r"i(evich|evna)$", r"\1", key)
            matches[key] = word
    return next(iter(matches.values())) if len(matches) == 1 else None


def _validate_unshortened_name_parts(person: Person, parsed: dict, candidates: list[dict]) -> None:
    """Reject abbreviated counterparts of full, source-backed name parts.

    A failed check uses the existing semantic retry instead of writing
    a guessed transliteration into the person's record.
    """
    def abbreviated(value: str | None) -> bool:
        return not value or any(_is_bare_initial(word) for word in _name_words(value))

    def full_anchor(value: str | None) -> bool:
        # A Russian initial may need several Latin letters. These ambiguous
        # short forms prove neither fullness nor truncation: Yu can also be
        # a complete given name, and Wu/Oo legitimately become one Cyrillic
        # letter. Exclude them as anchors, not as output values.
        tokens = _name_words(value or "")
        return bool(tokens) and all(_full_word(word) for word in tokens)

    def would_erase_patronymic(lang: str) -> bool:
        """A previous split can flag data loss, but cannot supply a value to the model."""
        return (
            full_anchor(getattr(person, f"second_name_{lang}"))
            and _fold(getattr(person, f"surname_{lang}") or "") == _fold(parsed[f"surname_{lang}"])
            and _fold(getattr(person, f"first_name_{lang}") or "") == _fold(parsed[f"first_name_{lang}"])
        )

    spellings = [name for name in (person.name_raw, *person.name_variants) if name]
    source_tokens = [_fold(word) for spelling in spellings for word in _name_words(spelling)]
    selected_index = parsed.get("matched_candidate")
    selected = candidates[selected_index] if selected_index is not None else {}
    issues = []
    for part, catalog_key in (("surname", "surname"), ("first_name", "name"), ("second_name", "patronymic")):
        anchor = selected.get(catalog_key)
        if not full_anchor(anchor):
            anchor = next((
                value for lang in ("ru", "en")
                if (value := parsed.get(f"{part}_{lang}"))
                and full_anchor(value)
                and all(_plausibly_in_source(word, source_tokens) for word in _name_words(value))
            ), None)
        if not anchor:
            anchor = _full_part_from_source(part, parsed, spellings)
        if not anchor:
            if (
                part == "second_name" and selected_index is None
                and not parsed.get("second_name_ru") and not parsed.get("second_name_en")
                and any(would_erase_patronymic(lang) for lang in ("ru", "en"))
            ):
                issues.append("both patronymic fields would be erased; check the input again without guessing")
            continue
        for lang in ("ru", "en"):
            field = f"{part}_{lang}"
            if abbreviated(parsed.get(field)):
                issues.append(f"{field} must preserve the known full {part} {anchor!r}, not initials or null")
    if issues:
        raise ValueError("shortened known name parts: " + "; ".join(issues))


def _validate_name_split_response(
    person: Person, parsed: dict, candidates: list[dict], *, catalog_in_prompt: bool,
) -> tuple[dict, bool]:
    normalized = _normalize_name_split_response(parsed, len(candidates) if catalog_in_prompt else 0)
    compatible = _compatible_catalog_rows(person, normalized, candidates)
    before_second_names = (normalized.get("second_name_ru"), normalized.get("second_name_en"))
    normalized = _guard_invented_second_name(person, normalized, compatible if catalog_in_prompt else [])
    normalized = _guard_misclassified_second_name(normalized)
    normalized = _guard_broken_transliteration(normalized)
    _validate_required_name_fields(normalized)
    _validate_unshortened_name_parts(person, normalized, candidates)
    corrected = (normalized.get("second_name_ru"), normalized.get("second_name_en")) != before_second_names
    return normalized, corrected


class _CatalogMatchError(ValueError):
    """The model attached a catalog name unsupported by the source."""


def _compatible_catalog_rows(person: Person, parsed: dict, candidates: list[dict]) -> list[dict]:
    """Reject explicit matches and unmarked copies of incompatible catalog names."""
    matched = parsed.get("matched_candidate")
    response_names = {
        (_fold(parsed.get(f"surname_{language}") or ""),
         _fold(parsed.get(f"first_name_{language}") or ""))
        for language in ("ru", "en")
    }
    raw_parts = _catalog_source_name_parts(person.name_raw or "", candidates)
    compatible = []
    for index, row in enumerate(candidates):
        catalog_name = (_fold(row.get("surname") or ""), _fold(row.get("name") or ""))
        given_matches = catalog_given_name_matches(person.name_raw, person.name_variants, row, raw_parts=raw_parts)
        if given_matches and not catalog_patronymic_conflicts(raw_parts, row):
            if index == matched and any(
                actual and actual != expected
                for response_name in response_names
                for actual, expected in zip(response_name, catalog_name, strict=True)
            ):
                raise _CatalogMatchError("The returned surname or given name disagrees with the selected catalog record")
            compatible.append(row)
            continue
        copied = all(catalog_name) and catalog_name in response_names
        if copied and given_matches:
            copied = any(
                _fold(parsed.get(f"second_name_{language}") or "") == _fold(row["patronymic"])
                for language in ("ru", "en")
            )
        if index == matched or copied:
            raise _CatalogMatchError("The catalog name parts do not agree with the source")
    return compatible


def _semantic_retry_prompt(prompt: str, error: str) -> str:
    return (
        f"{prompt}\n\n"
        f"Your previous JSON reply was rejected because {error}. "
        "Return the complete JSON object again, with every required field filled and correctly typed."
    )


class AuthorNamesStage(EnrichmentStage):
    name = "author_names"
    progress_label = "Authors: splitting names into RU/EN parts (LLM)"

    def _request_name_split(
        self,
        client: LlmClient,
        llm_log: LlmLogStore,
        person: Person,
        candidates: list[dict],
        prompt: str,
    ) -> tuple[dict | None, bool, str | None]:
        request_prompt = prompt
        catalog_in_prompt = True
        last_error = None
        for response_attempt in range(1, _SEMANTIC_ATTEMPTS + 2):
            with llm_log.capture_failure(
                client, group=self.prepared.group, prompt=request_prompt,
                context={"person_id": person.id, "response_attempt": response_attempt},
            ):
                raw_parsed = client.chat_json(request_prompt)
            corrected = False
            validated = None
            retry_without_catalog = False
            if raw_parsed is None:
                last_error = getattr(client, "last_error", None) or "no response"
            else:
                try:
                    validated, corrected = _validate_name_split_response(
                        person, raw_parsed, candidates, catalog_in_prompt=catalog_in_prompt,
                    )
                except _CatalogMatchError as exc:
                    retry_without_catalog = catalog_in_prompt
                    last_error = str(exc)
                except ValueError as exc:
                    last_error = str(exc)
                else:
                    last_error = None

            llm_log.record(
                group=self.prepared.group,
                model=client.model,
                prompt=request_prompt,
                raw_response=client.last_response,
                parsed=raw_parsed,
                usage=client.last_usage,
                error=last_error,
                context={"person_id": person.id, "response_attempt": response_attempt},
            )
            if validated is not None:
                return validated, corrected, None
            logger.warning(
                "author_names: %s response attempt %d rejected: %s",
                person.id,
                response_attempt,
                last_error,
            )
            if raw_parsed is None or (response_attempt >= _SEMANTIC_ATTEMPTS and not retry_without_catalog):
                break
            if retry_without_catalog:
                catalog_in_prompt = False
            retry_base = prompt if catalog_in_prompt else _build_name_split_prompt(person, [])
            request_prompt = _semantic_retry_prompt(retry_base, last_error or "the response was invalid")
        return None, False, last_error

    def run(self) -> dict[str, int]:
        catalog = RussianNamesCatalog.load(catalog_path(self.config))
        people = list(self.prepared.read_models("persons", Person))
        candidates = [
            person
            for person in people
            if self.selected("persons", person.id)
            and self.needs_attempt(person.processing.get(self.name))
        ]
        if not candidates:
            return {
                "author_names": 0,
                "names_matched_candidate": 0,
                "names_second_name_corrected": 0,
                "names_failed": 0,
            }

        llm_log = LlmLogStore(self.prepared.db, "llm_logs_author_names")
        local = threading.local()
        bad_requests = BadRequestGuard()

        def client_for_thread() -> LlmClient:
            # One client per worker: chat_json() leaves the response, usage and
            # error on the instance, so a shared one would mix up threads' answers.
            if not hasattr(local, "client"):
                local.client = llm_client(
                    self.config.provider_for("author_names"),
                    timeout=self.config.request_timeout,
                    api_key=self.config.openrouter_api_key,
                    openrouter_model=self.config.llm_model,
                    proxy_url=self.config.openrouter_proxy_url,
                    **self.config.cloudru_options,
                )
                if isinstance(local.client, ChatCompletionsClient):
                    local.client.bad_request_guard = bad_requests
            require_http_credentials(local.client)
            return local.client

        def ask(person: Person) -> tuple[Person, dict | None, bool, str | None]:
            person_candidates = _name_split_candidates(catalog, person)
            prompt = _build_name_split_prompt(person, person_candidates)
            parsed, second_name_corrected, llm_error = self._request_name_split(
                client_for_thread(), llm_log, person, person_candidates, prompt
            )
            return person, parsed, second_name_corrected, llm_error

        if any(person.name_raw for person in candidates):
            client_for_thread()

        changed = matched = dropped = failed = 0
        asked = []
        for person in candidates:
            state = person.processing.get(self.name)
            if not person.name_raw:
                person.processing[self.name] = self._state(
                    state, ProcessingStatus.COMPLETED_EMPTY, 0
                )
                self.prepared.upsert_models("persons", [person])
                changed += 1
                continue

            # A free, deterministic lookup for the one field the LLM never
            # produces: an exact/initials catalog match names one employee,
            # unlike the broader net ask() builds, which includes namesakes.
            row = catalog.match(person)
            if row is not None:
                person.degree = person.degree or (row.get("degree") or "").strip() or None
            asked.append(person)

        workers = max(1, self.config.author_names_concurrency)

        def answers() -> Iterator[tuple[Person, dict | None, bool, str | None]]:
            if workers == 1:
                yield from (ask(person) for person in asked)
                return
            # A block at a time rather than one pool over every author, so an
            # interrupt waits only for calls in flight and memory stays flat.
            for start in range(0, len(asked), workers * 8):
                block = asked[start:start + workers * 8]
                try:
                    with ThreadPoolExecutor(max_workers=min(workers, len(block))) as pool:
                        futures = [pool.submit(ask, person) for person in block]
                        try:
                            for future in as_completed(futures):
                                yield future.result()
                        except BaseException:
                            pool.shutdown(wait=False, cancel_futures=True)
                            kill_running_clis()
                            raise
                finally:
                    resume_clis()

        stream = answers()
        try:
            for person, parsed, second_name_corrected, llm_error in self.progress(
                stream, total=len(asked)
            ):
                state = person.processing.get(self.name)
                if parsed is None:
                    # Word order is not reliable enough to store, so the parts stay
                    # as an earlier run left them. Retried next run (FAILED).
                    person.name_ru = person.name_ru or to_cyrillic(person.name_raw)
                    person.name_en = person.name_en or person.name_raw
                    person.processing[self.name] = self._state(
                        state, ProcessingStatus.FAILED, 0, error=llm_error or "llm request failed"
                    )
                    self.prepared.upsert_models("persons", [person])
                    failed += 1
                    changed += 1
                    continue

                if second_name_corrected:
                    dropped += 1

                person.surname_ru = parsed.get("surname_ru") or None
                person.first_name_ru = parsed.get("first_name_ru") or None
                person.second_name_ru = parsed.get("second_name_ru") or None
                person.surname_en = parsed.get("surname_en") or None
                person.first_name_en = parsed.get("first_name_en") or None
                person.second_name_en = parsed.get("second_name_en") or None
                person.name_ru = " ".join(
                    part
                    for part in (person.surname_ru, person.first_name_ru, person.second_name_ru)
                    if part
                )
                person.name_en = " ".join(
                    part
                    for part in (person.surname_en, person.first_name_en, person.second_name_en)
                    if part
                )
                if parsed.get("matched_candidate") is not None:
                    matched += 1

                person.processing[self.name] = self._state(state, ProcessingStatus.COMPLETED, 1)
                self.prepared.upsert_models("persons", [person])
                changed += 1
        finally:
            stream.close()

        logger.info(
            "author_names: %d processed, %d matched a directory candidate, "
            "%d second_name corrected (invented or misclassified), %d failed",
            changed,
            matched,
            dropped,
            failed,
        )
        return {
            "author_names": changed,
            "names_matched_candidate": matched,
            "names_second_name_corrected": dropped,
            "names_failed": failed,
        }

    @staticmethod
    def _state(
        previous: ProcessingState | None,
        status: ProcessingStatus,
        result_count: int,
        error: str | None = None,
    ) -> ProcessingState:
        return ProcessingState(
            status=status,
            attempts=(previous.attempts if previous else 0) + 1,
            finished_at=datetime.now(UTC),
            result_count=result_count,
            error=error,
        )
