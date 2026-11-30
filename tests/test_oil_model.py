from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import unittest

import httpx

from automotive.oil_model import (
    ENGINES_QUESTION,
    ENGINES_SYSTEM,
    MODELS,
    QUESTION,
    SYSTEM,
    OilModel,
    car_facts,
)
from automotive.ttl_cache import SQLiteTTLCache

VIN = "1HGCM82633A004352"
GEMINI, GPT = MODELS[0][0], MODELS[1][0]
TUCSON = {"make": "HYUNDAI", "model": "Tucson", "model_year": 2014, "trim": "GLS",
          "displacement_l": "2.400000", "fuel": "Gasoline"}


def reply(grades=("5W-20", "5W-30"), capacity=5.0, standards=("API SM",)) -> httpx.Response:
    content = json.dumps({"grades": list(grades), "standards": list(standards),
                          "capacity_litres": capacity, "sure": True, "sources": []})
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}],
                                     "usage": {"cost": 0.001}})


class Cache:
    def __init__(self) -> None:
        self.entries: dict[str, dict] = {}
        self.empty: list[bool] = []

    def get(self, namespace, key):
        return self.entries.get(json.dumps([namespace, key], sort_keys=True))

    def put(self, namespace, key, value, *, empty=False):
        self.empty.append(empty)
        self.entries[json.dumps([namespace, key], sort_keys=True)] = value


class Server:
    """Answers each request with the next response set for its model."""

    def __init__(self, **responses) -> None:
        self.responses = {GEMINI: responses.get("gemini"), GPT: responses.get("gpt")}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = self.responses[json.loads(request.content)["model"]]
        if isinstance(response, Exception):
            raise response
        return response

    @property
    def models(self) -> list[str]:
        return [json.loads(request.content)["model"] for request in self.requests]


def oil(server: Server, cache=None) -> OilModel:
    return OilModel("test-key", cache=cache, transport=httpx.MockTransport(server))


class CarFactsTests(unittest.TestCase):
    def test_a_decoded_engine_size_survives_the_cleaning(self) -> None:
        self.assertEqual(car_facts(TUCSON)["displacement_l"], "2.4")
        self.assertEqual(car_facts({"displacement_l": "1.984000"})["displacement_l"], "2.0")

    def test_only_listed_facts_leave_and_nothing_vin_shaped(self) -> None:
        facts = car_facts({**TUCSON, "vin": VIN, "customer": "Nino", "trim": f"GLS {VIN}",
                           "model": f"Tucson vin:{VIN}x"})
        self.assertNotIn(VIN, json.dumps(facts))
        self.assertNotIn("vin", facts)
        self.assertNotIn("customer", facts)

    def test_a_stated_engine_code_and_fuel_are_worded_as_the_decoder_words_them(self) -> None:
        facts = car_facts({"make": "Toyota", "engine_code": "2AR-FE", "fuel": "petrol"})
        self.assertEqual(facts, {"make": "Toyota", "engine_model": "2AR-FE",
                                 "fuel": "Gasoline"})


def listed(*engines) -> httpx.Response:
    content = json.dumps({"engines": [{"name": f"{size} {fuel}", "litres": size, "fuel": fuel}
                                      for size, fuel in engines]})
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}],
                                     "usage": {"cost": 0.001}})


class EngineListTests(unittest.TestCase):
    E_CLASS = {"make": "Mercedes-Benz", "model": "E-Class", "model_year": 2015,
               "displacement_l": 3.0}
    WORDS = "c207 3.0 twinturbo"

    def setUp(self) -> None:
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def test_the_request_carries_the_facts_and_the_customers_words(self) -> None:
        server = Server(gemini=listed((3.0, "petrol")))
        answer = oil(server).engines({**self.E_CLASS, "vin": VIN}, f"{self.WORDS} {VIN}", wait=5)
        self.assertEqual(answer, {"status": "answered", "engines": [
            {"displacement_l": 3.0, "fuel": "petrol", "name": "3.0 petrol"}]})
        body = json.loads(server.requests[0].content)
        self.assertEqual(body["messages"][0], {"role": "system", "content": ENGINES_SYSTEM})
        sent = body["messages"][1]["content"]
        self.assertTrue(sent.startswith(ENGINES_QUESTION + (
            "make: Mercedes-Benz, model: E-Class, model_year: 2015, displacement_l: 3.0; "
            "customer's words: c207 3.0 twinturbo")), sent)
        self.assertNotIn(VIN, sent)
        self.assertEqual(body["reasoning"], {"effort": "low"})
        self.assertEqual(server.models, [GEMINI])

    def test_one_engine_is_one_size_and_fuel_and_an_electric_car_takes_no_oil(self) -> None:
        server = Server(gemini=listed((2.0, "diesel"), (1.995, "diesel"), (0, "electric")))
        answer = oil(server).engines(self.E_CLASS, "", wait=5)
        self.assertEqual([(item["displacement_l"], item["fuel"]) for item in answer["engines"]],
                         [(2.0, "diesel")])
        self.assertNotIn("customer's words", server.requests[0].content.decode())

    def test_an_answer_that_cannot_be_read_whole_is_failed_without_a_second_model(self) -> None:
        for failure in (httpx.Response(500), httpx.ReadTimeout("slow"), listed(),
                        listed((3.0, "petrol"), (0, "diesel")),
                        listed((3.0, "petrol"), (3.0, "gas"))):
            with self.subTest(failure=failure):
                server = Server(gemini=failure, gpt=listed((3.0, "petrol")))
                self.assertEqual(oil(server).engines(self.E_CLASS, "", wait=5),
                                 {"status": "failed"})
                self.assertEqual(server.models, [GEMINI, GEMINI])

    def test_a_slow_or_failed_answer_is_asked_for_once_more(self) -> None:
        answers = [httpx.ReadTimeout("slow"), listed((3.0, "petrol"))]

        def handler(request: httpx.Request) -> httpx.Response:
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        model = OilModel("test-key", transport=httpx.MockTransport(handler))
        self.assertEqual(model.engines(self.E_CLASS, "", wait=5)["status"], "answered")
        self.assertEqual(answers, [])

    def test_the_same_question_is_answered_once_and_the_oil_request_is_unchanged(self) -> None:
        server = Server(gemini=listed((3.0, "petrol")))
        model = oil(server, Cache())
        first = model.engines(self.E_CLASS, self.WORDS, wait=5)
        self.assertEqual(model.engines(self.E_CLASS, self.WORDS.upper(), wait=5), first)
        self.assertEqual(len(server.requests), 1)
        model.engines(self.E_CLASS, "c207", wait=5)
        self.assertEqual(len(server.requests), 2)
        server = Server(gemini=reply())
        oil(server).ask(TUCSON, wait=5)
        self.assertNotIn("reasoning", json.loads(server.requests[0].content))


class OilModelTests(unittest.TestCase):
    def setUp(self) -> None:
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def test_gemini_answers_with_the_first_grade_and_the_list(self) -> None:
        server = Server(gemini=reply())
        answer = oil(server).ask({**TUCSON, "vin": VIN}, wait=5)
        self.assertEqual(answer, {"status": "answered", "grade": "5W-20",
                                  "grades": ["5W-20", "5W-30"],
                                  "standards": ["API SM"], "capacity_l": 5.0})
        self.assertEqual(server.models, [GEMINI])
        request = server.requests[0]
        body = json.loads(request.content)
        self.assertEqual(body["messages"][0], {"role": "system", "content": SYSTEM})
        self.assertEqual(body["messages"][1]["content"], QUESTION + (
            "make: HYUNDAI, model: Tucson, model_year: 2014, trim: GLS, "
            "displacement_l: 2.4, fuel: Gasoline"))
        self.assertEqual(body["response_format"]["type"], "json_schema")
        self.assertEqual(request.headers["authorization"], "Bearer test-key")
        self.assertNotIn(VIN.encode(), request.content)

    def test_the_list_holds_each_readable_grade_once(self) -> None:
        listed = reply(grades=("SAE 0W-20", "0W-20", "SAE 30", "5W-30"))
        answer = oil(Server(gemini=listed)).ask(TUCSON, wait=5)
        self.assertEqual((answer["grade"], answer["grades"]), ("0W-20", ["0W-20", "5W-30"]))

    def test_every_gemini_failure_asks_gpt(self) -> None:
        failures = (httpx.Response(429), httpx.Response(500), httpx.ReadTimeout("slow"),
                    httpx.Response(200, json={"choices": []}),
                    httpx.Response(200, json={"choices": [{"message": {"content": "no"}}]}),
                    reply(grades=()), reply(grades=("SAE 30", "5W-30")))
        for failure in failures:
            with self.subTest(failure=failure):
                server = Server(gemini=failure, gpt=reply(grades=("SAE 0W-20",)))
                answer = oil(server).ask(TUCSON, wait=5)
                self.assertEqual(answer["grade"], "0W-20")
                self.assertEqual(server.models, [GEMINI, GPT])

    def test_both_failing_is_failed_and_remembered_briefly(self) -> None:
        server = Server(gemini=httpx.Response(500), gpt=httpx.Response(500))
        cache = Cache()
        model = oil(server, cache)
        self.assertEqual(model.ask(TUCSON, wait=5), {"status": "failed"})
        self.assertEqual(model.ask(TUCSON, wait=5), {"status": "failed"})
        self.assertEqual(len(server.requests), 2)
        self.assertEqual(cache.empty, [True])

    def test_an_unusable_fill_quantity_is_left_out(self) -> None:
        for capacity in (None, 0, 400, True, "5"):
            with self.subTest(capacity=capacity):
                answer = oil(Server(gemini=reply(capacity=capacity))).ask(TUCSON, wait=5)
                self.assertIsNone(answer["capacity_l"])

    def test_the_same_engine_gets_the_same_answer_without_a_second_call(self) -> None:
        server = Server(gemini=reply())
        model = oil(server, Cache())
        first = model.ask(TUCSON, wait=5)
        again = model.ask({**TUCSON, "trim": "Limited", "displacement_l": 2.4}, wait=5)
        self.assertEqual(again, first)
        self.assertEqual(len(server.requests), 1)
        model.ask({**TUCSON, "fuel": "Diesel"}, wait=5)
        self.assertEqual(len(server.requests), 2)

    def test_a_slow_answer_is_pending_and_then_cached(self) -> None:
        release, done = threading.Event(), threading.Event()

        class Slow(Cache):
            def put(self, *args, **kwargs):
                super().put(*args, **kwargs)
                done.set()

        def handler(request: httpx.Request) -> httpx.Response:
            release.wait(10)
            return reply()

        model = OilModel("test-key", cache=Slow(), transport=httpx.MockTransport(handler))
        self.assertEqual(model.ask(TUCSON, wait=0.05), {"status": "pending"})
        release.set()
        self.assertTrue(done.wait(10))
        self.assertEqual(model.ask(TUCSON, wait=0)["grade"], "5W-20")

    def test_a_cache_that_cannot_work_does_not_stop_the_lookup(self) -> None:
        class Broken:
            def get(self, namespace, key):
                raise AttributeError("os.O_NOFOLLOW")  # SQLiteTTLCache on Windows

            def put(self, *args, **kwargs):
                raise AttributeError("os.O_NOFOLLOW")

        answer = oil(Server(gemini=reply()), Broken()).ask(TUCSON, wait=5)
        self.assertEqual(answer["grade"], "5W-20")

    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "SQLiteTTLCache needs POSIX file flags")
    def test_the_real_cache_keeps_answers_and_failures(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            server = Server(gemini=reply())
            path = os.path.join(folder, "cache.sqlite3")
            first = oil(server, SQLiteTTLCache(path)).ask(TUCSON, wait=5)
            # Another instance reads it back, as after a restart.
            again = oil(server, SQLiteTTLCache(path)).ask(TUCSON, wait=5)
            self.assertEqual(again, first)
            self.assertEqual(len(server.requests), 1)

            failing = Server(gemini=httpx.Response(500), gpt=httpx.Response(500))
            model = oil(failing, SQLiteTTLCache(os.path.join(folder, "failed.sqlite3")))
            self.assertEqual(model.ask(TUCSON, wait=5), {"status": "failed"})
            self.assertEqual(model.ask(TUCSON, wait=5), {"status": "failed"})
            self.assertEqual(len(failing.requests), 2)


if __name__ == "__main__":
    unittest.main()
