"""Whether the name that a payer typed is the name of the account's holder."""

from __future__ import annotations

import re

__all__ = ["CLOSE", "MATCH", "NO_MATCH", "UNAVAILABLE", "compare"]

MATCH, CLOSE, NO_MATCH = "match", "close match", "no match"
UNAVAILABLE = "unavailable"  # the payee's bank gives no answer

_LEGAL_FORMS = {"co", "company", "corp", "corporation", "inc", "limited", "llc", "ltd"}


def compare(typed: str, held: str) -> str:
    """``MATCH``, ``CLOSE`` or ``NO_MATCH``.

    Case, punctuation and extra spaces don't matter. A name is close if it has the same words
    in another order or without a legal form, or one typing error. One shared word is not
    enough: many people have the same surname.
    """
    a, b = _words(typed), _words(held)
    if a and a == b:
        return MATCH
    a, b = ([word for word in words if word not in _LEGAL_FORMS] for words in (a, b))
    if a and b and (sorted(a) == sorted(b) or _one_typing_error(" ".join(a), " ".join(b))):
        return CLOSE
    return NO_MATCH


def _words(name: str) -> list[str]:
    spaced = re.sub(r"[-/_]", " ", name.casefold().replace("&", " and "))
    return re.sub(r"[^\w\s]", "", spaced).split()


def _one_typing_error(a: str, b: str) -> bool:
    """Whether one letter is wrong, missing or too many, or two neighbours are swapped."""
    start = _same_letters(a, b)
    a, b = a[start:], b[start:]
    end = _same_letters(a[::-1], b[::-1])
    a, b = a[: len(a) - end], b[: len(b) - end]
    return max(len(a), len(b)) <= 1 or (len(a) == 2 and a == b[::-1])


def _same_letters(a: str, b: str) -> int:
    """How many letters at the start are the same."""
    count = 0
    for one, other in zip(a, b, strict=False):
        if one != other:
            break
        count += 1
    return count
