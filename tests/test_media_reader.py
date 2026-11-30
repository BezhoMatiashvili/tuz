"""media_reader: Meta's hosts only, zero-retention providers only, silence and noise read as
nothing, a registration certificate gives its car and never its owner, and a VIN counts only
when two models agree."""

from __future__ import annotations

import base64
import json
import logging
import time
import unittest

import httpx

from automotive import media_reader
from automotive.media_reader import MediaReader, mp4_seconds, sniff

JPEG = b"\xff\xd8\xff\xe0" + b"x" * 100
OGG = b"OggS" + b"x" * 100
VIN = "4T1BF1FK5FU000000"
OTHER_VIN = "4T1BF1FK5FU000001"


def mp4(seconds: int) -> bytes:
    head = b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00"
    mvhd = (b"mvhd" + b"\x00" * 4 + b"\x00" * 8 + (1000).to_bytes(4, "big")
            + (seconds * 1000).to_bytes(4, "big"))
    return head + mvhd + b"x" * 50


def fields(**values) -> dict:
    return {"kind": "other", **{name: "" for name in media_reader.TEXT_FIELDS},
            "specs": [], "part_codes": [], **values}


class Models:
    """OpenRouter: each model answers with the next of its replies."""

    def __init__(self, **replies) -> None:
        self.replies = {name: list(values) for name, values in replies.items()}
        self.bodies: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        model = body["model"]
        key = {media_reader.SPEECH_MODEL: "speech", media_reader.VOICE_MODEL: "voice",
               media_reader.VIN_MODEL: "vin"}.get(model, "photo")
        if body["messages"][0]["content"] == media_reader.PHOTO_SYSTEM and model != \
                media_reader.VIN_MODEL:
            key = "photo"
        queue = self.replies.get(key) or []
        if not queue:
            return httpx.Response(500)
        return httpx.Response(200, json={
            "choices": [{"message": {"content": json.dumps(queue.pop(0))}}],
            "usage": {"cost": 0.001}})


def reader(models: Models) -> MediaReader:
    return MediaReader("key", transport=httpx.MockTransport(models))


def heard(text: str, speech: bool = True) -> dict:
    return {"speech": speech, "text": text}


class SniffTests(unittest.TestCase):
    def test_formats_by_their_bytes(self):
        self.assertEqual(sniff(JPEG), "image/jpeg")
        self.assertEqual(sniff(OGG), "ogg")
        self.assertEqual(sniff(mp4(3)), "m4a")
        self.assertEqual(sniff(b"\x1a\x45\xdf\xa3rest"), "webm")
        self.assertEqual(sniff(b"GIF89a"), "")  # stickers and animations are not read
        self.assertEqual(sniff(b"%PDF-1.7"), "")
        self.assertEqual(mp4_seconds(mp4(42)), 42)
        self.assertIsNone(mp4_seconds(OGG))


class VoiceTests(unittest.TestCase):
    def test_speech_is_written_down_with_zero_retention_providers_only(self):
        models = Models(speech=[heard("x")], voice=[heard("წინა კალოდკები")])
        reading = reader(models).read(mp4(5))
        self.assertEqual(reading.text, "⟦🎤 წინა კალოდკები⟧")
        self.assertAlmostEqual(reading.cost_usd, 0.002)
        self.assertEqual({body["model"] for body in models.bodies},
                         {media_reader.SPEECH_MODEL, media_reader.VOICE_MODEL})
        for body in models.bodies:
            self.assertEqual(body["provider"], {"zdr": True, "data_collection": "deny"})

    def test_a_silent_clip_is_nothing_whatever_the_transcriber_wrote(self):
        models = Models(speech=[heard("", speech=False)], voice=[heard("ელანტრას ფარი გაქვთ?")])
        self.assertEqual(reader(models).read(mp4(5)).text, "")

    def test_a_spoken_vin_is_not_kept(self):
        models = Models(speech=[heard("x")], voice=[heard(f"VIN {VIN} ხუნდები")])
        self.assertEqual(reader(models).read(mp4(5)).text, "⟦🎤 VIN […] ხუნდები⟧")

    def test_a_long_or_huge_clip_is_not_sent(self):
        models = Models()
        self.assertEqual(reader(models).read(mp4(90)).text, "")
        self.assertEqual(reader(models).read(OGG + b"x" * media_reader.AUDIO_BYTES).text, "")
        self.assertEqual(models.bodies, [])

    def test_a_failing_model_reads_as_nothing_and_logs_no_content(self):
        models = Models(speech=[heard("ხუნდები")])  # the transcriber answers 500
        clip = mp4(5)
        with self.assertLogs("automotive.media_reader", logging.INFO) as logs:
            self.assertEqual(reader(models).read(clip).text, "")
        logged = " ".join(logs.output)
        self.assertNotIn(base64.b64encode(clip).decode()[:24], logged)
        self.assertNotIn("ხუნდები", logged)


class PhotoTests(unittest.TestCase):
    def test_a_certificate_with_an_agreed_vin_gives_the_vin_alone(self):
        document = fields(kind="vehicle_document", make="TOYOTA", model="CAMRY", year="2015",
                          vin=VIN, part_codes=["01001000000"], brand="გიორგი ტესტაძე")
        models = Models(photo=[document], vin=[fields(kind="vehicle_document", vin=VIN)])
        self.assertEqual(reader(models).read(JPEG).text, f"⟦📄 VIN {VIN}⟧")

    def test_a_vin_two_models_read_differently_is_not_used(self):
        document = fields(kind="vehicle_document", make="TOYOTA", model="CAMRY", year="2015",
                          engine_litres="2494", fuel="ბენზინი", vin=VIN)
        models = Models(photo=[document], vin=[fields(vin=OTHER_VIN)])
        self.assertEqual(reader(models).read(JPEG).text,
                         "⟦📄 TOYOTA CAMRY 2015, ძრავი 2.5, ბენზინი, VIN ვერ იკითხება⟧")

    def test_a_north_american_vin_must_pass_its_check_digit(self):
        wrong = "4T1BF1FK0FU000000"
        models = Models(photo=[fields(kind="vin_plate", vin=wrong)], vin=[fields(vin=wrong)])
        self.assertEqual(reader(models).read(JPEG).text, "⟦📄 VIN ვერ იკითხება⟧")

    def test_a_box_gives_its_codes_and_no_owner_or_vin(self):
        box = fields(kind="package_label", part_name="ხუნდები", brand="SANGSIN",
                     part_codes=["SP2080", "04465-33471", VIN], vin=VIN)
        models = Models(photo=[box])
        self.assertEqual(reader(models).read(JPEG).text,
                         "⟦📷 ყუთი: ხუნდები, SANGSIN, კოდი SP2080 04465-33471⟧")
        self.assertEqual(len(models.bodies), 1)  # no VIN check for a box

    def test_a_bottle_gives_no_volume(self):
        bottle = fields(kind="oil_or_fluid", brand="Mobil 1", product_line="ESP",
                        grade="5W-30", specs=["ACEA C3", "4 L", "1ლ"])
        self.assertEqual(reader(Models(photo=[bottle])).read(JPEG).text,
                         "⟦📷 ზეთი ან სითხე: Mobil 1 ESP 5W-30, ACEA C3⟧")

    def test_an_unrecognised_photo_or_part_name(self):
        self.assertEqual(reader(Models(photo=[fields(kind="unreadable")])).read(JPEG).text, "")
        self.assertEqual(reader(Models(photo=[fields(kind="part")])).read(JPEG).text,
                         "⟦📷 ნაწილი: რომელია, ვერ დგინდება⟧")
        self.assertEqual(reader(Models()).read(JPEG).text, "")  # the model is down


class FetchTests(unittest.TestCase):
    def fetch(self, url: str, answer) -> tuple[bytes | None, list[str]]:
        seen: list[str] = []

        def handle(request):
            seen.append(str(request.url))
            return answer(request)

        got = MediaReader("key", transport=httpx.MockTransport(handle)).fetch(
            url, time.monotonic() + 5)
        return got, seen

    def test_a_file_address_never_reaches_the_logs(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(200, content=JPEG))
        with self.assertLogs(level="INFO") as logs:
            reader_ = MediaReader("key", transport=transport)
            reader_.fetch("https://scontent.xx.fbcdn.net/v/a.jpg?oh=SIGNATURE",
                          time.monotonic() + 5)
            logging.getLogger("automotive").info("end")
        self.assertNotIn("SIGNATURE", "\n".join(logs.output))

    def test_a_vin_or_long_number_in_another_field_is_dropped(self):
        _, box = media_reader.describe(fields(kind="package_label", brand=VIN), "")
        self.assertNotIn(VIN, box)
        _, document = media_reader.describe(
            fields(kind="vehicle_document", make="TOYOTA", model="01001234567",
                   chassis_code=OTHER_VIN), "")
        self.assertEqual(document, "TOYOTA")

    def test_junk_is_not_readable(self):
        self.assertTrue(media_reader.readable(JPEG))
        self.assertTrue(media_reader.readable(OGG))
        for data in (b"x", b"x" * 100, mp4(70),
                     b"OggS" + b"x" * media_reader.AUDIO_BYTES):
            self.assertFalse(media_reader.readable(data))

    def test_only_metas_hosts_over_https(self):
        ok = lambda request: httpx.Response(200, content=JPEG)  # noqa: E731
        self.assertEqual(self.fetch("https://cdn.fbsbx.com/a?sig=1", ok)[0], JPEG)
        self.assertEqual(self.fetch("https://scontent.fbcdn.net/a", ok)[0], JPEG)
        for url in ("http://cdn.fbsbx.com/a", "https://example.com/a",
                    "https://fbsbx.com.evil.io/a", "https://user@cdn.fbsbx.com/a"):
            self.assertEqual(self.fetch(url, ok), (None, []), url)

    def test_redirects_are_checked_like_the_first_address(self):
        def away(request):
            return httpx.Response(302, headers={"location": "https://example.com/x"})

        got, seen = self.fetch("https://cdn.fbsbx.com/a", away)
        self.assertIsNone(got)
        self.assertEqual(len(seen), 1)

    def test_large_and_failed_downloads(self):
        big = lambda request: httpx.Response(  # noqa: E731
            200, content=b"x" * (media_reader.FILE_BYTES + 1))
        self.assertIsNone(self.fetch("https://cdn.fbsbx.com/a", big)[0])
        self.assertIsNone(self.fetch("https://cdn.fbsbx.com/a",
                                     lambda request: httpx.Response(404))[0])


if __name__ == "__main__":
    unittest.main()
