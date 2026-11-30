"""Which engine oil a car takes, asked of a model through OpenRouter.

Gemini answers; GPT's small model is asked only when Gemini fails or names no grade. A request
carries an allow-list of car facts, never the VIN. The first grade is the one the maker
recommends. The further ones listed are used only for an engine bound to a maker approval, where
every oil offered must show it: in testing they were all permitted for such engines (when no
thinner than the first), and often not for API and ILSAC ones.

Gemini is also asked which engines fit what a customer said about the car (``engines``), so
that an engine the chat model concluded from those words is only used when Gemini, asked on its
own, finds that one alone. That request also carries the customer's own words about the engine.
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
# The engine question, measured with the low reasoning effort it is sent with: single-engine
# descriptions named one engine, and ambiguous ones never did.
ENGINES_SYSTEM = (
    "A car parts shop must know which engine a car has before it can name its oil. List every "
    "engine that this model of this year was sold with, in any market (Europe, USA, Japan, the "
    "Gulf), that agrees with every fact given and with the customer's own words about the car, "
    "which may be in Georgian, Russian or English, also typed in Latin letters. Engines that "
    "differ only in power count once. Never leave an engine out because it is rare, and add "
    "none that contradicts a fact or a word."
)
ENGINES_QUESTION = "რომელი ძრავი შეიძლება ედგას ამ მანქანას? "
ENGINES_NAMESPACE = "chooser.oil_engines"
# No second model answers it, so Gemini is asked once more when it is slow or fails: seconds
# for each of the two tries.
ENGINES_TIMEOUTS = (8.0, 8.0)
# The car facts a request may carry, in this order.
FACTS = ("make", "model", "model_year", "trim", "engine_model", "displacement_l",
         "engine_cylinders", "fuel", "transmission", "drive", "body")
# The facts that decide the oil: the same ones get the same answer.
SAME_CAR = ("make", "model", "model_year", "engine_model", "displacement_l", "fuel")
# A typed fuel as the VIN decoder words it.
FUELS = {"petrol": "Gasoline", "diesel": "Diesel", "hybrid": "Gasoline, Electric (hybrid)",
         "electric": "Electric"}
NAMESPACE = "chooser.oil_model"
ENGINES_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["engines"],
    "properties": {"engines": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["name", "litres", "fuel"],
        "properties": {"name": {"type": "string"}, "litres": {"type": "number"},
                       "fuel": {"type": "string", "enum": list(FUELS)}},
    }}},
}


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
    """The grade, the listed grades, standards and fill quantity of one reply, or None without
    a grade."""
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
    listed = [value for value in dict.fromkeys(map(normalize_grade, grades[:8])) if value]
    return {"grade": grade, "grades": listed, "standards": standards, "capacity_l": capacity}


def _engines(content: str) -> list[dict] | None:
    """The engines of one reply, one for each size and fuel. None when there is none, or when
    one cannot be read: a shorter list would pass for a settled answer."""
    found: dict = {}
    for engine in json.loads(re.search(r"\{.*\}", content, re.DOTALL).group())["engines"]:
        fuel, litres = engine.get("fuel"), engine.get("litres")
        if fuel == "electric":  # it takes no engine oil
            continue
        if fuel not in FUELS or isinstance(litres, bool) \
                or not isinstance(litres, int | float) or not 0 < litres <= 20:
            return None
        size = round(float(litres), 1)
        found.setdefault((size, fuel), {"displacement_l": size, "fuel": fuel,
                                        "name": _field(engine.get("name"), 60)})
    return list(found.values()) or None


class OilModel:
    """Safe to call from several threads. ``cache`` is a ``SQLiteTTLCache`` or None."""

    def __init__(self, key: str, cache: Any = None,
                 transport: httpx.BaseTransport | None = None) -> None:
        self._key, self._cache = key, cache
        self._client = httpx.Client(transport=transport)
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="oil-model")

    def ask(self, car: dict, wait: float) -> dict:
        """``{"status": "answered", "grade", "grades", "standards", "capacity_l"}``, "failed", or
        "pending" when the answer takes longer than ``wait`` seconds. A pending lookup goes on
        and is in the cache for the next call."""
        facts = car_facts(car)
        key = {"models": [name for name, _ in MODELS], "system": SYSTEM, "keeps": "grades",
               **{name: facts.get(name, "").casefold() for name in SAME_CAR}}
        return self._asked(NAMESPACE, key, wait, lambda: self._lookup(facts))

    def engines(self, car: dict, words: str, wait: float) -> dict:
        """Every engine the car was sold with that fits the facts and the customer's own
        ``words``: ``{"status": "answered", "engines": [{"displacement_l", "fuel", "name"}]}``,
        "failed" or "pending", as ``ask``. Gemini alone is asked: without its list the
        customer is asked which engine."""
        facts, words = car_facts(car), _field(words, 80)
        key = {"model": MODELS[0][0], "system": ENGINES_SYSTEM, "words": words.casefold(),
               "facts": {name: value.casefold() for name, value in facts.items()}}
        return self._asked(ENGINES_NAMESPACE, key, wait, lambda: self._listed(facts, words))

    def _asked(self, namespace: str, key: dict, wait: float, lookup: Any) -> dict:
        if self._cache is not None:
            # The cache is a convenience: a broken one must not stop the lookup.
            with contextlib.suppress(Exception):
                if cached := self._cache.get(namespace, key):
                    return cached
        job = self._pool.submit(self._kept, namespace, key, lookup)
        try:
            return job.result(timeout=max(wait, 0))
        except TimeoutError:
            return {"status": "pending"}

    def _kept(self, namespace: str, key: dict, lookup: Any) -> dict:
        result = lookup()
        if self._cache is not None:
            with contextlib.suppress(Exception):
                # A failure is kept a minute, so that retries do not pay for it again.
                self._cache.put(namespace, key, result, empty=result["status"] == "failed")
        return result

    def _lookup(self, facts: dict) -> dict:
        for model, seconds in MODELS:
            if answer := self._call(model, seconds, facts):
                return {"status": "answered", **answer}
        return {"status": "failed"}

    def _listed(self, facts: dict, words: str) -> dict:
        model = MODELS[0][0]
        car = ", ".join(f"{name}: {value}" for name, value in facts.items())
        if words:
            car += f"; customer's words: {words}"
        body = {
            "model": model, "usage": {"include": True}, "reasoning": {"effort": "low"},
            "messages": [{"role": "system", "content": ENGINES_SYSTEM},
                         {"role": "user", "content": ENGINES_QUESTION + car}],
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "engines", "strict": True, "schema": ENGINES_SCHEMA}},
        }
        for seconds in ENGINES_TIMEOUTS:
            if engines := self._post("assistant_oil_engines", model, seconds, body, _engines):
                return {"status": "answered", "engines": engines}
        return {"status": "failed"}

    def _call(self, model: str, seconds: float, facts: dict) -> dict | None:
        car = ", ".join(f"{name}: {value}" for name, value in facts.items())
        body = {
            "model": model, "usage": {"include": True},
            "messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": QUESTION + car}],
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "oil", "strict": True, "schema": SCHEMA}},
        }
        return self._post("assistant_oil", model, seconds, body, _answer, "no_grade")

    def _post(self, event: str, model: str, seconds: float, body: dict, read: Any,
              unread: str = "unread") -> Any:
        """One request, its reply read by ``read``; None when it failed or says nothing."""
        started, cost, answer = time.monotonic(), None, None
        try:
            reply = self._client.post(URL, json=body, timeout=seconds,
                                      headers={"Authorization": f"Bearer {self._key}"})
            reply.raise_for_status()
            data = reply.json()
            cost = (data.get("usage") or {}).get("cost")
            answer = read(data["choices"][0]["message"]["content"])
            outcome = "answered" if answer else unread
        except httpx.HTTPStatusError as exc:
            outcome = f"http_{exc.response.status_code}"
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError,
                AttributeError) as exc:
            outcome = type(exc).__name__
        # Never the request or the reply: they name the customer's car.
        LOGGER.log(logging.INFO if answer else logging.WARNING,
                   "%s model=%s outcome=%s seconds=%.1f cost=%s",
                   event, model, outcome, time.monotonic() - started, cost)
        return answer
