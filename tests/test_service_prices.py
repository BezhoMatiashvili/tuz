"""The shop's price list for its work: the file, the tool that lists it, and the reply that
gives a customer the range and the number to call. Scripted model, no network."""

from __future__ import annotations

import json
import unittest

from automotive import assistant_prompt
from automotive.assistant_tools import tool_definitions
from automotive.live_alerts import turn_alerts
from automotive.messenger_engine import MessengerConversations, MessengerEngine
from automotive.service_prices import price_list
from tests.test_assistant import (
    KNOWN,
    Script,
    Search,
    done,
    product,
    run,
    says,
    service,
    tool_results,
    use,
)

FOOT = {
    "ka": "ფასი დამოკიდებულია მანქანასა და ნაწილზე. დასაზუსტებლად დაგვირეკეთ: 596333374",
    "en": "The price depends on the car and the part. To confirm it, please call us: 596333374",
    "ru": "Цена зависит от автомобиля и детали. Для уточнения позвоните нам: 596333374",
}
# The website's price format puts a no-break space before the lari sign.
FRONT = "• წინა ხუნდები: 10\u00a0₾ – 50\u00a0₾"
REAR = "• უკანა ხუნდები: 10\u00a0₾ – 30\u00a0₾"
OIL = {"id": 95, "name": "ზეთის შეცვლა"}
AIR = {"id": 93, "name": "ჰაერის ფილტრის შეცვლა"}
NOTE = {"ka": "უფასოა, თუ ზეთს ჩვენთან შეიძენთ", "en": "free if you buy the oil from us",
        "ru": "бесплатно, если вы покупаете масло у нас"}
PADS = {"id": 1, "name": "წინა ხუნდები"}
PUBLIC = {"audience": "public", "memory": {}}


def priced(*rows, **values):
    return done(service_prices=list(rows), reply="აი სამუშაოს ფასი.", outcome="chat", **values)


def answer_of(*steps, message="ხუნდების გამოცვლა რა ღირს?", dialogue=PUBLIC):
    script = Script(*steps)
    return run(service(script), message, dialogue=dialogue), script


class PriceListTests(unittest.TestCase):
    def test_the_owners_list_is_read_whole(self):
        phone, rows = price_list()
        self.assertEqual(phone, "596333374")
        self.assertEqual(len(rows), 95)
        self.assertEqual(rows[1], {"id": 1, "title": "ხუნდი წნ", "min": 10, "max": 50})
        self.assertEqual(rows[92], {"id": 92, "title": "ნათურის შეცვლა", "min": 10, "max": 100})
        # Added later by the owner: two filters, and the oil change that is free with the oil.
        self.assertEqual(rows[93], {"id": 93, "title": "ჰაერის ფილტრის შეცვლა", "min": 10,
                                    "max": 30})
        self.assertEqual(rows[94], {"id": 94, "title": "საწვავის ფილტრის შეცვლა", "min": 20,
                                    "max": 50})
        self.assertEqual(rows[95]["title"], "ზეთის შეცვლა")
        self.assertEqual(rows[95]["note"], NOTE)

    def test_every_row_has_a_title_and_a_range_or_a_note_in_three_languages(self):
        _, rows = price_list()
        self.assertEqual(sorted(rows), list(rows))
        for number, row in rows.items():
            with self.subTest(row=row):
                self.assertEqual(row["id"], number)
                self.assertEqual(row["title"], row["title"].strip())
                self.assertTrue(row["title"])
                if "note" in row:
                    self.assertEqual(set(row), {"id", "title", "note"})
                    self.assertEqual(sorted(row["note"]), ["en", "ka", "ru"])
                    self.assertTrue(all(row["note"].values()))
                else:
                    self.assertTrue(0 < row["min"] < row["max"])
        titles = [row["title"] for row in rows.values()]
        self.assertEqual(len(titles), len(set(titles)))


class ToolTests(unittest.TestCase):
    def test_the_model_is_sent_every_kind_of_work_and_no_amount(self):
        script = Script(says(use("service_prices", {})), done())
        run(service(script), "ხუნდების გამოცვლა რა ღირს?")
        (content, is_error), = tool_results(script.requests[1])
        self.assertFalse(is_error)
        _, rows = price_list()
        self.assertEqual(content["services"], [{"id": row["id"], "title": row["title"]}
                                               for row in rows.values()])
        self.assertNotIn("min", json.dumps(content))
        self.assertNotIn("note", json.dumps(content))

    def test_the_tool_and_its_finish_field_are_defined(self):
        tools = {tool["name"]: tool for tool in tool_definitions()}
        self.assertEqual(tools["service_prices"]["input_schema"]["properties"], {})
        field = tools["finish"]["input_schema"]["properties"]["service_prices"]
        self.assertEqual(field["items"]["required"], ["id", "name"])
        self.assertEqual(field["items"]["properties"]["id"]["type"], "integer")
        self.assertIn("service_prices", assistant_prompt.SYSTEM_PROMPT)
        self.assertNotIn("A price or booking question about work", assistant_prompt.SYSTEM_PROMPT)


class AnswerTests(unittest.TestCase):
    def test_the_range_and_the_number_are_written_by_the_backend(self):
        result, script = answer_of(says(use("service_prices", {})), priced(PADS))
        self.assertEqual(result["answer"], "\n".join([
            "აი სამუშაოს ფასი.", FRONT, FOOT["ka"]]))
        self.assertEqual((result["status"], result["outcome"], result["cards"]),
                         ("OK", "chat", []))
        self.assertEqual(len(script.requests), 2)

    def test_the_price_is_no_handover_and_raises_no_alarm(self):
        result, _ = answer_of(priced(PADS))
        self.assertEqual((result["outcome"], result["staff"]["intent"]), ("chat", "none"))
        self.assertEqual(result["memory"]["phone"], "")
        self.assertEqual(turn_alerts({**result, "engine_status": "OK"}, "ხუნდები").drafts, ())

    def test_several_rows_are_listed_in_the_models_order_once_each(self):
        axle = {"id": 3, "name": "უკანა ხუნდები"}
        result, _ = answer_of(priced(PADS, axle, {"id": 1, "name": "ხუნდები"}))
        self.assertEqual(result["answer"].split("\n")[1:], [
            FRONT, REAR, FOOT["ka"]])

    def test_the_customers_language_gets_its_own_words(self):
        for language, message, reply, name, line in (
                ("en", "How much is a front brake pad replacement?", "The price of the work.",
                 "Front brake pads", "• Front brake pads: ₾10 – ₾50"),
                ("ru", "Сколько стоит замена передних колодок?", "Цена работы.",
                 "Передние колодки", "• Передние колодки: 10\u00a0₾ – 50\u00a0₾")):
            with self.subTest(language=language):
                result, _ = answer_of(done(
                    language=language, reply=reply, outcome="chat",
                    service_prices=[{"id": 1, "name": name}]), message=message)
                self.assertEqual(result["answer"].split("\n")[1:], [line, FOOT[language]])

    def test_a_condition_is_written_in_the_shops_words_with_no_call_us_sentence(self):
        result, _ = answer_of(priced(OIL), message="ზეთის შეცვლის ფასი მაინტერესებს")
        self.assertEqual(result["answer"].split("\n")[1:],
                         ["• ზეთის შეცვლა: უფასოა, თუ ზეთს ჩვენთან შეიძენთ"])
        self.assertNotIn("596333374", result["answer"])
        self.assertEqual((result["outcome"], result["staff"]["intent"]), ("chat", "none"))
        for language, message, reply, name, line in (
                ("en", "How much is an oil change?", "The price of the work.", "Oil change",
                 "• Oil change: free if you buy the oil from us"),
                ("ru", "Сколько стоит замена масла?", "Цена работы.", "Замена масла",
                 "• Замена масла: бесплатно, если вы покупаете масло у нас")):
            with self.subTest(language=language):
                result, _ = answer_of(done(
                    language=language, reply=reply, outcome="chat",
                    service_prices=[{"id": 95, "name": name}]), message=message)
                self.assertEqual(result["answer"].split("\n")[1:], [line])

    def test_a_condition_beside_a_range_keeps_the_call_us_sentence_for_the_range(self):
        result, _ = answer_of(priced(OIL, AIR, PADS))
        self.assertEqual(result["answer"].split("\n")[1:], [
            "• ზეთის შეცვლა: უფასოა, თუ ზეთს ჩვენთან შეიძენთ",
            "• ჰაერის ფილტრის შეცვლა: 10\u00a0₾ – 30\u00a0₾", FRONT, FOOT["ka"]])

    def test_the_rows_stand_beside_the_cards_of_a_part_with_its_fitting(self):
        result, _ = answer_of(
            done(products=[product("r1", "r2")], service_prices=[PADS], outcome="offered",
                 reply="აი ხუნდები და სამუშაოს ფასი."),
            dialogue={"memory": KNOWN})
        self.assertTrue(result["cards"])
        self.assertEqual(result["answer"].split("\n")[1:], [
            FRONT, FOOT["ka"]])

    def test_a_price_alone_needs_no_products_question_or_suggestions(self):
        result, script = answer_of(priced(PADS, suggestions=[]))
        self.assertEqual(len(script.requests), 1)
        self.assertEqual(result["answer"].split("\n")[1:], [FRONT, FOOT["ka"]])
        # Without a row the old rule still holds.
        script = Script(done(suggestions=[], reply="გამარჯობა!", outcome="chat"), priced(PADS))
        run(service(script), "ხუნდების გამოცვლა რა ღირს?", dialogue=PUBLIC)
        (content, _), = tool_results(script.requests[1])
        self.assertIn("no products, no question and no suggestions", json.dumps(content))

    def test_no_row_means_no_price_lines(self):
        result, _ = answer_of(done(service_prices=[], reply="გამარჯობა!", outcome="chat"))
        self.assertEqual(result["answer"], "გამარჯობა!")

    def test_each_check_goes_back_with_what_to_do(self):
        cases = (
            ([{"id": 999, "name": "ხუნდები"}], "chat", "ids of the price list"),
            ([{"id": 1, "name": ""}], "chat", "empty or states an amount"),
            ([{"id": 1, "name": "ხუნდები 50 ლარი"}], "chat", "empty or states an amount"),
            ([{"id": number, "name": f"სამუშაო {number}"} for number in range(1, 8)], "chat",
             "the limit is 6"),
            ([PADS], "handoff", "fixed words"),
            ([PADS], "nothing_found", "fixed words"),
        )
        for rows, outcome, expected in cases:
            with self.subTest(expected=expected, outcome=outcome):
                script = Script(done(service_prices=rows, outcome=outcome), priced(PADS))
                result = run(service(script), "ხუნდების გამოცვლა რა ღირს?", dialogue=PUBLIC)
                (content, is_error), = tool_results(script.requests[1])
                self.assertTrue(is_error)
                self.assertIn(expected, json.dumps(content, ensure_ascii=False))
                self.assertTrue(all(error["fix"] for error in content["errors"]))
                self.assertIn(FRONT, result["answer"])

    def test_a_model_that_never_gets_the_rows_right_still_answers_without_them(self):
        bad = done(service_prices=[{"id": 999, "name": "ხუნდები"}], reply="აი.", outcome="chat")
        result, script = answer_of(bad, bad, bad)
        self.assertEqual(len(script.requests), 3)
        self.assertEqual(result["answer"], "აი.")
        self.assertNotIn("596333374", result["answer"])

    def test_more_rows_than_the_limit_are_never_written_even_when_the_model_insists(self):
        many = [{"id": number, "name": f"სამუშაო {number}"} for number in range(1, 9)]
        insisting = done(service_prices=many, reply="აი ფასები.", outcome="chat")
        result, script = answer_of(insisting, insisting, insisting)
        self.assertEqual(len(script.requests), 3)
        self.assertEqual(result["answer"], "აი ფასები.")

    def test_the_model_cannot_state_the_amount_itself(self):
        script = Script(done(reply="ხუნდების გამოცვლა 50 ლარი.", outcome="chat"),
                        priced(PADS))
        result = run(service(script), "ხუნდების გამოცვლა რა ღირს?", dialogue=PUBLIC)
        (content, _), = tool_results(script.requests[1])
        self.assertIn("Do not state prices", json.dumps(content))
        self.assertEqual(result["answer"].count("10\u00a0₾"), 1)


class MessengerTests(unittest.TestCase):
    def test_a_priced_reply_is_sent_and_leaves_the_chat_on(self):
        chat = service(Script(priced(PADS)))
        engine = MessengerEngine(MessengerConversations(chat, Search()), chat.catalog_store,
                                 poll_seconds=0.005)
        self.addCleanup(engine.close)
        result = engine.respond(None, "ხუნდების გამოცვლა რა ღირს?", language="auto")
        self.assertEqual((result.status, result.engine_status), ("ok", "OK"))
        self.assertEqual(result.public["answer"], "\n".join([
            "აი სამუშაოს ფასი.", FRONT, FOOT["ka"]]))
        # The worker switches a chat off only for a hand-over alarm: this turn has none.
        self.assertEqual(result.alerts.drafts, ())


if __name__ == "__main__":
    unittest.main()
