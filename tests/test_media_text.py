"""Readings inside a message: what each fact of the customer's may be taken from, and a photo
that never changes what the code knows about their car."""

from __future__ import annotations

import unittest

from automotive import media_text
from automotive.media_text import DOCUMENT, PHOTO, UNREAD, VOICE, fit, own_words, span
from tests.test_assistant import Script, context_of, done, run, service

BOX = span(PHOTO, "ყუთი: Toyota Genuine Parts 2023, diesel DPF, 5L, ზეთი 5W-30, 599123456, "
                  "კოდი 04465-33471", 400)
VIN = "4T1BF1FK5FU000000"


class SpanTests(unittest.TestCase):
    def test_a_text_without_readings_is_left_as_it_is(self):
        text = "ხუნდები  მინდა\nCamry"
        self.assertIs(own_words(text), text)

    def test_photos_never_count_documents_and_voice_when_asked(self):
        text = "\n".join(["ეს მინდა", BOX, span(DOCUMENT, "Toyota Prius 2012", 300),
                          span(VOICE, "5 30.", 900)])
        self.assertEqual(own_words(text), "ეს მინდა Toyota Prius 2012 5 30")
        self.assertEqual(own_words(text, documents=False), "ეს მინდა 5 30")
        self.assertEqual(own_words(text, documents=False, voice=False), "ეს მინდა")

    def test_a_cut_or_joined_span_still_ends(self):
        # The engine collapses lines and cuts long messages.
        self.assertEqual(own_words(" ".join(f"გაქვთ? {BOX}".split())), "გაქვთ?")
        self.assertEqual(own_words(f"გაქვთ? {BOX}"[:30]), "გაქვთ?")
        cut = f"{BOX[:20]}\nზეთი მინდა"
        self.assertEqual(own_words(cut), "ზეთი მინდა")

    def test_the_unread_marker_is_never_the_customers_word(self):
        self.assertEqual(own_words(f"Toyota\n{UNREAD}"), "Toyota")

    def test_a_span_is_one_line_without_brackets(self):
        self.assertEqual(span(VOICE, "a\n⟧ b⟦", 900), "⟦🎤 a b⟧")
        self.assertEqual(span(PHOTO, "   ", 900), "")

    def test_fitting_shortens_readings_and_never_typed_words(self):
        typed = "ბოლოს რაც აკრეფილია"
        text = f"{span(VOICE, 'a' * 900, 900)}\n{typed}"
        shortened = fit(text, 300)
        self.assertLessEqual(len(shortened), 300)
        self.assertTrue(shortened.endswith(typed))
        self.assertTrue(shortened.startswith("⟦🎤 aaa"))
        self.assertIn("⟧", shortened)


class PoisonedPhotoTests(unittest.TestCase):
    """A box or bottle photo says a make, a year, a size, a fuel, a phone and a code: none of
    it may become the customer's car, amount, number or typed part number."""

    REMEMBERED = {"followup": {"vehicle": {"make": "TOYOTA", "model": "Camry",
                                           "model_year": 2015, "engine_code": "2AR-FE"}}}

    def turn(self, message: str):
        script = Script(done(staff={"intent": "none", "note": "", "phone": "599123456",
                                    "missing": []}))
        result = run(service(script), message,
                     dialogue={"audience": "public", "memory": dict(self.REMEMBERED)})
        return result, context_of(script.requests[0])

    def test_the_car_amount_phone_and_codes_stay_as_without_the_photo(self):
        plain, plain_context = self.turn("ეს მინდა")
        seen, context = self.turn(f"ეს მინდა\n{BOX}")
        self.assertEqual(seen["memory"]["followup"], plain["memory"]["followup"])
        self.assertNotEqual(seen["memory"].get("phone"), "on_file")
        self.assertEqual(context.get("typed_numbers"), plain_context.get("typed_numbers"))
        self.assertIn("Toyota Genuine", context["customer_message"])  # the model reads it

    def test_a_voice_message_is_the_customers_own_speech(self):
        result, _ = self.turn(span(VOICE, "Honda Fit 2014-ზე ხუნდები", 900))
        self.assertEqual(result["memory"]["followup"]["vehicle"]["make"], "HONDA")

    def test_a_number_only_spoken_is_not_taken_as_a_phone(self):
        result, _ = self.turn(span(VOICE, "ჩემი ნომერია 599123456", 900))
        self.assertNotEqual(result["memory"].get("phone"), "on_file")

    def test_the_model_is_told_about_readings_only_when_there_are_some(self):
        _, typed = self.turn("ხუნდები მინდა")
        self.assertNotIn("readings", typed)
        _, spoken = self.turn(span(VOICE, "ხუნდები მინდა", 900))
        self.assertIn("⟦🎤", spoken["readings"])
        _, unread = self.turn(f"ეს მინდა\n{UNREAD}")
        self.assertIn(UNREAD, unread["readings"])

    def test_a_failed_turn_offers_no_retry_that_carries_a_reading(self):
        for message, offered in (("ხუნდები", True), (span(VOICE, "ხუნდები", 900), False)):
            script = Script()  # the model never answers: the turn fails
            result = run(service(script), message)
            self.assertEqual(bool(result["suggestions"]), offered, message)

    def test_a_vin_read_from_a_document_is_hidden_from_the_model(self):
        _, context = self.turn(span(DOCUMENT, f"VIN {VIN}", 300))
        self.assertNotIn(VIN, context["customer_message"])
        self.assertIn("[VIN]", context["customer_message"])
        self.assertTrue(media_text.has_reading(context["customer_message"]))


if __name__ == "__main__":
    unittest.main()
