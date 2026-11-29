"""Which engine oil a car takes, asked of a model through OpenRouter.

Gemini answers; GPT's small model is asked only when Gemini fails or names no grade. A request
carries an allow-list of car facts, never the VIN. Only the first grade, the one the maker
recommends, is used: in testing the further grades a model listed were not all permitted.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx

from automotive.assistant_research import _field
from automotive.oil_match import normalize_grade

LOGGER = logging.getLogger(__name__)

URL = "https://openrouter.ai/api/v1/chat/completions"
# Asked in this order, each with its own timeout in seconds.
MODELS = (("google/gemini-3.8-flash", 10.0), ("openai/gpt-6-luna", 20.0))
# The request the models were measured with: change it and the accuracy figures no longer hold.
SYSTEM = (
    "A car parts shop asks which engine oil a car takes. Give the SAE viscosity grades the car "
    "maker permits for this engine, the recommended one first; the required oil standard or "
    "maker approval; and the engine oil fill quantity with a filter change, in litres. Leave a "
    "value empty or null if you do not know it."
)
QUESTION = "რა ძრავის ზეთი სჭირდება ამ მანქანას? "
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["grades", "standards", "capacity_litres", "sure", "sources"],
    "properties": {
        "grades": {"type": "array", "items": {"type": "string"}},
        "standards": {"type": "array", "items": {"type": "string"}},
        "capacity_litres": {"type": ["number", "null"]},
        "sure": {"type": "boolean"},
        "sources": {"type": "array", "items": {"type": "string"}},
    },
}
# The car facts a request may carry, in this order.
FACTS = ("make", "model", "model_year", "trim", "engine_model", "displacement_l",
         "engine_cylinders", "fuel", "transmission", "drive", "body")
# The facts that decide the oil: the same ones get the same answer.
SAME_CAR = ("make", "model", "model_year", "engine_model", "displacement_l", "fuel")
# A typed fuel as the VIN decoder words it.
FUELS = {"petrol": "Gasoline", "diesel": "Diesel", "hybrid": "Gasoline, Electric (hybrid)",
         "electric": "Electric"}
NAMESPACE = "chooser.oil_model"


def car_facts(car: dict) -> dict[str, str]:
    """The allow-listed facts of a car, cleaned of anything VIN or phone shaped."""
    car = {**car, "engine_model": car.get("engine_model") or car.get("engine_code")}
    facts = {}
    for key in FACTS:
        value = car.get(key)
        if value in (None, ""):
            continue
        if key == "displacement_l":
            # The decoder writes 2.400000, which the cleaner would take for a phone number.
            try:
                value = f"{float(value):.1f}"
            except (TypeError, ValueError):
                continue
        elif key == "fuel":
            value = FUELS.get(str(value).casefold(), value)
        if text := _field(str(value), 60):
            facts[key] = text
    return facts


def _answer(content: str) -> dict | None:
    """The grade, standards and fill quantity of one reply, or None without a grade."""
    data = json.loads(re.search(r"\{.*\}", content, re.DOTALL).group())
    grades = data.get("grades") or []
    grade = normalize_grade(grades[0]) if grades else None
    if not grade:
        return None
    standards = [text for value in (data.get("standards") or [])[:6]
                 if (text := _field(value, 40))]
    capacity = data.get("capacity_litres")
    if isinstance(capacity, bool) or not isinstance(capacity, int | float) \
            or not 1 <= capacity <= 20:
        capacity = None
    return {"grade": grade, "standards": standards, "capacity_l": capacity}


class OilModel:
    """Safe to call from several threads. ``cache`` is a ``SQLiteTTLCache`` or None."""

    def __init__(self, key: str, cache: Any = None,
                 transport: httpx.BaseTransport | None = None) -> None:
        self._key, self._cache = key, cache
        self._client = httpx.Client(transport=transport)
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="oil-model")

    def ask(self, car: dict, wait: float) -> dict:
        """``{"status": "answered", "grade", "standards", "capacity_l"}``, "failed", or
        "pending" when the answer takes longer than ``wait`` seconds. A pending lookup goes on
        and is in the cache for the next call."""
        facts = car_facts(car)
        key = {"models": [name for name, _ in MODELS], "system": SYSTEM,
               **{name: facts.get(name, "").casefold() for name in SAME_CAR}}
        if self._cache is not None:
            # The cache is a convenience: a broken one must not stop the lookup.
            with contextlib.suppress(Exception):
                if cached := self._cache.get(NAMESPACE, key):
                    return cached
        job = self._pool.submit(self._lookup, facts, key)
        try:
            return job.result(timeout=max(wait, 0))
        except TimeoutError:
            return {"status": "pending"}

    def _lookup(self, facts: dict, key: dict) -> dict:
        result: dict = {"status": "failed"}
        for model, seconds in MODELS:
            if answer := self._call(model, seconds, facts):
                result = {"status": "answered", **answer}
                break
        if self._cache is not None:
            with contextlib.suppress(Exception):
                # A failure is kept a minute, so that retries do not pay for it again.
                self._cache.put(NAMESPACE, key, result, empty=result["status"] == "failed")
        return result

    def _call(self, model: str, seconds: float, facts: dict) -> dict | None:
        car = ", ".join(f"{name}: {value}" for name, value in facts.items())
        body = {
            "model": model, "usage": {"include": True},
            "messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": QUESTION + car}],
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "oil", "strict": True, "schema": SCHEMA}},
        }
        started, cost, answer = time.monotonic(), None, None
        try:
            reply = self._client.post(URL, json=body, timeout=seconds,
                                      headers={"Authorization": f"Bearer {self._key}"})
            reply.raise_for_status()
            data = reply.json()
            cost = (data.get("usage") or {}).get("cost")
            answer = _answer(data["choices"][0]["message"]["content"])
            outcome = "answered" if answer else "no_grade"
        except httpx.HTTPStatusError as exc:
            outcome = f"http_{exc.response.status_code}"
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError,
                AttributeError) as exc:
            outcome = type(exc).__name__
        # Never the request or the reply: they name the customer's car.
        LOGGER.log(logging.INFO if answer else logging.WARNING,
                   "assistant_oil model=%s outcome=%s seconds=%.1f cost=%s",
                   model, outcome, time.monotonic() - started, cost)
        return answer
