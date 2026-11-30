"""Text read from a customer's voice message or photo, kept apart from what they typed.

A reading is one span inside the message, such as ``⟦🎤 words⟧``. The model reads the whole
message. The code that picks facts out of a customer's words (the car, litres, a phone, a part
number) reads only what that fact may come from:

- ``⟦🎤 …⟧`` the customer's own speech;
- ``⟦📄 …⟧`` their car, read from its documents;
- ``⟦📷 …⟧`` what a photo shows (a part, a box, a bottle): never their car or an amount.
"""

from __future__ import annotations

import re

VOICE, DOCUMENT, PHOTO = "\U0001F3A4", "\U0001F4C4", "\U0001F4F7"
OPEN, CLOSE = "\u27e6", "\u27e7"
# A file that could not be read; the instructions tell the model to ask for it in words.
UNREAD = "[NON_TEXT_ATTACHMENT]"

# A span cut off by a length limit still ends at its line, at the next span or at the end.
_SPAN = re.compile(f"{OPEN}({VOICE}|{DOCUMENT}|{PHOTO}) ?([^{OPEN}{CLOSE}\\n]*)"
                   f"(?:{CLOSE}|(?={OPEN})|$)", re.MULTILINE)
_BRACKETS = str.maketrans("", "", OPEN + CLOSE)
# A reading is never shortened below this many characters.
_LEAST = 60


def clean(text: object, limit: int) -> str:
    """One line without span brackets, at most ``limit`` characters."""
    return " ".join(str(text or "").translate(_BRACKETS).split())[:limit].strip()


def span(kind: str, text: object, limit: int) -> str:
    body = clean(text, limit)
    return f"{OPEN}{kind} {body}{CLOSE}" if body else ""


def typed(text: str) -> str:
    """A typed message with span brackets made plain ones, so that it cannot pass as a reading."""
    return text.replace(OPEN, "[").replace(CLOSE, "]")


def has_reading(text: str) -> bool:
    return OPEN in text


def own_words(text: str, *, documents: bool = True, voice: bool = True) -> str:
    """``text`` without what a fact may not be taken from: photos always, and documents or
    speech when asked. A text with no reading is returned as it is."""
    if OPEN not in text and UNREAD not in text:
        return text

    def keep(match: re.Match) -> str:
        kind, body = match.group(1), match.group(2)
        if kind == VOICE and voice:
            # Speech to text ends a one-word answer with a full stop.
            return f" {body.strip().rstrip('.')} "
        if kind == DOCUMENT and documents:
            return f" {body} "
        return " "

    return " ".join(_SPAN.sub(keep, text.replace(UNREAD, " ")).split())


def fit(text: str, limit: int) -> str:
    """``text`` within ``limit`` by shortening readings, longest first: typed words are never
    cut here."""
    while len(text) > limit:
        long = [match for match in _SPAN.finditer(text) if len(match.group(2)) > _LEAST]
        if not long:
            break
        start, end = max(long, key=lambda match: len(match.group(2))).span(2)
        kept = max(_LEAST, end - start - (len(text) - limit))
        text = text[:start + kept] + text[end:]
    return text
