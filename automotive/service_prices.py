"""The shop's price list for its work, from ``service_prices.toml``.

The owner gives each kind of work two prices: the standard one (``min``) and the hardest case
(``max``). A customer who asks what work costs is told that the price lies between the two and
which number to call for the exact one. The model only picks the rows (it is never sent an
amount); the backend writes the figures (see ``Assistant._services``).
"""

from __future__ import annotations

import functools
import tomllib
from pathlib import Path

PATH = Path(__file__).with_name("service_prices.toml")


@functools.cache
def price_list() -> tuple[str, dict[int, dict]]:
    """``(phone, rows by id)``; a row is ``{"id", "title", "min", "max"}``, in lari."""
    data = tomllib.loads(PATH.read_text(encoding="utf-8"))
    return data["phone"], {row["id"]: row for row in data["services"]}
