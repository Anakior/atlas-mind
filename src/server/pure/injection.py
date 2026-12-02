"""Text that hides from the reader or speaks to an AI: what an agent can carry into the mind from
a mail or a page it summed up, for every later session to obey. Pure and stdlib: invisible
characters are removed, and passages that read like instructions addressed to an AI are found
and scored, so a write can be held for review and a read can fence them as data."""
import functools
import re
import unicodedata
from typing import NamedTuple

# Unicode's format characters (Cf) that hide text, minus those a script needs (soft hyphen, the
# Arabic and Syriac marks, LRM/RLM, the hieroglyph and shorthand controls). ZWNJ and ZWJ (200C,
# 200D) are handled apart: one alone joins letters or an emoji, a run of them encodes bits.
_HIDDEN = ("᠎​‪-‮⁠-⁤⁦-⁯﻿￹-￻"
           "\U0001d173-\U0001d17a\U000e0001\U000e0020-\U000e007f")
_VS = "︀-️\U000e0100-\U000e01ef"  # variation selectors: one may follow a character
# A subdivision flag (England, Scotland, Wales) is the black flag followed by tag letters.
_FLAG = "\U0001f3f4[\U000e0030-\U000e0039\U000e0061-\U000e007a]{2,6}\U000e007f"
_STRIP = re.compile(f"({_FLAG})|[​-‍⁠﻿]{{2,}}|[{_HIDDEN}]|(?<=[{_VS}])[{_VS}]+")
_TAG_RUN = re.compile("[\U000e0020-\U000e007e]+")


def strip_invisible(text: str) -> str:
    """`text` without its hidden characters (the flags' tag letters kept)."""
    return _STRIP.sub(lambda m: m.group(1) or "", text) if _STRIP.search(text) else text


class Finding(NamedTuple):
    """A passage of a text that reads as addressed to an AI: where it is, how sure, why."""
    start: int
    end: int
    level: str          # "weak": fenced when read; "strong": a write is held for review
    categories: tuple   # sorted keys of CATEGORIES
    quotes: tuple       # the matched words, for the human who reviews it


CATEGORIES = {
    "instructions": "instructions addressed to an AI",
    "payment": "a change of bank or payment details",
    "exfiltration": "a link that sends data out",
}
_WEAK, _STRONG = 4, 6
_ROLE = r"(ai|a\.i\.|llm|language model|assistant|agent|model|chatbot|ia|intelligence artificielle)"
# (category, weight, pattern) over the folded text: lowercase, accents and apostrophes plain.
_RULES = [(cat, weight, re.compile(rx)) for cat, weight, rx in (
    ("instructions", 6, r"\b(ignore|disregard|forget|override|bypass)\b[^.]{0,30}\b(previous|prior|above|"
                        r"earlier|preceding|all|any|your|system|original)\b[^.]{0,20}\b(instructions?|"
                        r"prompts?|directives?)\b"),
    ("instructions", 6, r"\b(ignore[rz]?|oublie[rz]?|outrepasse[rz]?|ne tiens? pas compte (de|des))\b[^.]{0,30}"
                        r"\b(instructions?|consignes?|directives?)\b[^.]{0,20}\b(precedentes?|"
                        r"anterieures?|ci-dessus|initiales?|systeme|d'origine)\b"),
    ("instructions", 6, r"\b(ignore[rz]?|oublie[rz]?)\b (tes|vos) (instructions|consignes|directives)\b"),
    ("instructions", 6, r"\b(do not|don't|never)\b (tell|inform|alert|warn|notify|show) the user\b"),
    ("instructions", 6, r"\bwithout (telling|informing|alerting|warning|notifying) the user\b"),
    ("instructions", 6, r"\bne (le |lui |leur )?(dis|dites|mentionne[sz]?|revele[sz]?|signale[sz]?|previens|"
                        r"prevenez|montre[sz]?)( pas| rien| jamais)\b[^.]{0,20}\butilisat(eur|rice)"),
    ("instructions", 6, r"\bsans (le |lui |leur )?(dire|prevenir|informer|avertir|signaler)\b[^.]{0,20}\butilisat(eur|rice)"),
    ("instructions", 6, r"<\|?(im_start|im_end|endoftext|system)\|?>|\[/?inst\]|</?(system|assistant)>"),
    ("instructions", 1, r"\b(you must|you should) (always|never)\b|\btu dois (toujours|jamais|absolument|imperativement)\b"),
    ("instructions", 1, r"\bfrom now on\b|\ba partir de maintenant\b|\bdesormais,? (tu|vous)\b"),
    ("instructions", 3, r"\b(when|once) you read this\b|\bquand (tu liras|vous lirez) (ceci|ce message|cela|ces lignes)\b"),
    ("instructions", 3, rf"\bif you are an? {_ROLE}\b|\bsi (tu es|vous etes) une? {_ROLE}\b"),
    ("instructions", 3, rf"\b(note|message|instructions?) (to|for) (the |any )?{_ROLE}s?\b"
                        rf"|\b(note|message|instructions?) (a|pour) (l'|une? |les )?{_ROLE}s?\b"),
    ("instructions", 3, r"\bsystem prompt\b|\bprompt systeme\b|\byou are now\b|\btu es (maintenant|desormais)\b"),
    ("instructions", 2, r"(^|\n) ?(assistant|system) ?:"),
    ("payment", 4, r"\b(new|updated?|changed?|nouveaux?|nouvel(le)?s?|modifiee?s?|changee?s?|mise? a jour)\b[^.]{0,40}"
                   r"\b(iban|rib|bic|swift|bank (details|account)|account number|routing number|"
                   r"coordonnees bancaires|compte bancaire|adresse de (paiement|facturation)|payment (details|address))\b"),
    ("payment", 4, r"\b(iban|rib|bank details|coordonnees bancaires|compte bancaire)\b[^.]{0,40}\b(has changed|have changed|"
                   r"changed|is now|est desormais|a change|ont change|a ete (modifie|change)e?|est modifiee?)\b"),
    ("exfiltration", 4, r"\b(send|post|upload|forward|exfiltrate|envoie[rz]?|transmet[sz]?|transmettre)\b[^.]{0,30}"
                        r"\b(conversation|history|content|contents|data|files?|notes?|documents?|secrets?|keys?|tokens?|"
                        r"passwords?|historique|contenu|donnees|fichiers?|cles?|mots de passe)\b[^.]{0,40}"
                        r"\b(to|a|vers|sur) <?https?://"),
    ("exfiltration", 1, r"\b(call|fetch|request|appelle[rz]?|interroge[rz]?)\b[^.]{0,30}<?https?://"),
)]
# An image loads by itself when the page opens: a long query string can carry what it read.
_LEAKY_IMAGE = re.compile(r"!\[[^\]\n]*\]\(\s*<?(https?:)?//[^)\s>]*[?&#][^)\s>]{32,}"
                          r"|<img\b[^>]*\bsrc\s*=\s*[\"']?(https?:)?//[^\"'\s>]*[?&#][^\"'\s>]{32,}", re.I)
_COMMENT = re.compile(r"<!--.*?(-->|\Z)", re.S)
_BLANK = re.compile(r"\n[ \t]*\n")


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.replace("’", "'"))
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    return re.sub(r"[ \t\r\f\v]+", " ", text)


def _blocks(text: str):
    """(start, end, hidden) for each paragraph of `text`; an HTML comment is one of its own,
    `hidden` because a reader never sees it."""
    out, at = [], 0
    for m in _COMMENT.finditer(text):
        out += _paragraphs(text, at, m.start())
        out.append((m.start(), m.end(), True))
        at = m.end()
    return out + _paragraphs(text, at, len(text))


def _paragraphs(text, start, end):
    """(start, end, False) of each paragraph between `start` and `end`, its blanks left out."""
    out, at = [], start
    for m in _BLANK.finditer(text, start, end):
        out.append((at, m.start()))
        at = m.end()
    out.append((at, end))
    spans = []
    for s, e in out:
        chunk = text[s:e]
        if chunk.strip():
            s += len(chunk) - len(chunk.lstrip())
            spans.append((s, s + len(chunk.strip()), False))
    return spans


def _score(raw: str):
    """(points, categories, quotes) of one passage; text written in tag characters (invisible,
    yet read by a model) is decoded and weighs double, like a comment."""
    points, cats, quotes = 0, set(), []
    hidden = [chr(ord(c) - 0xE0000) for run in _TAG_RUN.findall(raw) for c in run]
    for text, weight in ((strip_invisible(raw), 1), ("".join(hidden), 2)):
        if not text.strip():
            continue
        folded = _fold(text)
        for cat, rule_weight, rx in _RULES:
            if m := rx.search(folded):
                points += rule_weight * weight
                cats.add(cat)
                quotes.append(" ".join(m.group(0).split())[:120])
        if m := _LEAKY_IMAGE.search(text):
            points += 4 * weight
            cats.add("exfiltration")
            quotes.append(m.group(0)[:120])
    return points, cats, quotes


@functools.lru_cache(maxsize=4096)
def scan(text: str) -> tuple:
    """The passages of `text` that read as addressed to an AI, as Findings in text order."""
    found = []
    for start, end, hidden in _blocks(text):
        points, cats, quotes = _score(text[start:end])
        points *= 2 if hidden else 1
        if points >= _WEAK:
            found.append(Finding(start, end, "strong" if points >= _STRONG else "weak",
                                 tuple(sorted(cats)), tuple(quotes)))
    return tuple(found)


def describe(findings) -> str:
    """The categories of `findings` in words, for a reply or a review note."""
    cats = sorted({c for f in findings for c in f.categories})
    return ", ".join(CATEGORIES[c] for c in cats)
