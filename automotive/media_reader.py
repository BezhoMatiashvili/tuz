"""What a customer's voice message or photo says, as text for the bot.

Each file goes to models through OpenRouter, only to providers that keep nothing
(``PROVIDER``); only the text read from it is kept (``media_text``).

A voice message is transcribed by one model while a second says whether anyone spoke at all:
in testing, the better transcriber invented a request for a silent clip. A photo gives a few
fields, only those its kind may have, so a registration certificate yields its car and never
its owner. A VIN counts only when two models read the same one.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

import httpx

from automotive import media_text
from automotive.meta_page_stats import refuse_url
from automotive.vin import VIN_IN_TEXT, VIN_PATTERN, vin_checksum

LOGGER = logging.getLogger(__name__)

URL = "https://openrouter.ai/api/v1/chat/completions"
PROVIDER = {"zdr": True, "data_collection": "deny"}
VOICE_MODEL = "google/gemini-3.1-flash-lite"
SPEECH_MODEL = "google/gemini-3.5-flash-lite"
PHOTO_MODEL = "google/gemini-3.1-flash-lite"
VIN_MODEL = "openai/gpt-6-luna"
# Where Messenger keeps what customers send.
HOSTS = ("fbsbx.com", "fbcdn.net", "facebook.com")
REDIRECTS = 3
FILE_BYTES = 5_000_000
AUDIO_BYTES = 2_000_000
VOICE_SECONDS = 65
VOICE_CHARS = 900
PHOTO_CHARS = 300
# The most a model may answer, so that one file has a bounded price.
ANSWER_TOKENS = 4_000
# The time one file may take, download included.
SECONDS = 20.0

# The requests the models were measured with: change them and measure again.
VOICE_SYSTEM = (
    "You transcribe a voice message that a customer sent to a car-parts shop in Georgia. "
    "Write exactly what is said, word for word, in the script of the language spoken "
    "(Georgian script for Georgian, Cyrillic for Russian). Do not translate, correct or "
    "explain. Write numbers as digits. When there is no speech, set speech to false and "
    "text to an empty string.")
VOICE_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["speech", "text"],
    "properties": {"speech": {"type": "boolean"}, "text": {"type": "string"}},
}
PHOTO_SYSTEM = (
    "You read one photo that a customer sent to a car-parts shop in Georgia. Report only what "
    "is visible in the photo; never guess, complete or correct. Leave a field empty when it is "
    "not clearly visible. kind: vehicle_document (a registration certificate or technical "
    "passport), vin_plate (a VIN or frame number on the car), part (a car part), package_label "
    "(a box or label of a part), oil_or_fluid (a bottle or can of oil or other fluid), other, "
    "or unreadable (nothing recognisable). vin: the 17 characters exactly, or empty. "
    "chassis_code: for a Japanese frame number only the model code before the dash. part_name: "
    "the car part in Georgian, only when you are sure. part_codes: part or OEM numbers. Never "
    "report a person's name, personal number, address, licence plate, phone number, price or "
    "barcode in any field.")
KINDS = ("vehicle_document", "vin_plate", "part", "package_label", "oil_or_fluid", "other",
         "unreadable")
DOCUMENTS = ("vehicle_document", "vin_plate")
TEXT_FIELDS = ("make", "model", "year", "engine_litres", "fuel", "vin", "chassis_code",
               "part_name", "brand", "product_line", "grade")
PHOTO_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["kind", *TEXT_FIELDS, "specs", "part_codes"],
    "properties": {
        "kind": {"type": "string", "enum": list(KINDS)},
        **{name: {"type": "string"} for name in TEXT_FIELDS},
        "specs": {"type": "array", "items": {"type": "string"}},
        "part_codes": {"type": "array", "items": {"type": "string"}},
    },
}
# A bottle's size is not an amount the customer asked for.
VOLUME = re.compile(r"\s*\d+(?:[.,]\d+)?\s*(?:l|lt|ltr|liters?|litres?|л|ლ|ლიტრ\w*)\.?\s*",
                    re.IGNORECASE)


@dataclass(frozen=True)
class Reading:
    """``text`` is a media_text span, or "" when the file could not be read."""

    text: str = ""
    cost_usd: float = 0.0


def sniff(data: bytes) -> str:
    """What the first bytes of a file prove: an audio format name ("m4a", "ogg", "webm",
    "mp3", "wav", "aac"), an image content type, or "". GIFs (stickers) are not read."""
    head = data[:16]
    if head[4:8] == b"ftyp":
        return "image/heic" if head[8:12] in (b"heic", b"heix", b"mif1") else "m4a"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] in (b"WEBP", b"WAVE"):
        return "image/webp" if head[8:12] == b"WEBP" else "wav"
    if head.startswith(b"OggS"):
        return "ogg"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "webm"
    if head.startswith(b"ID3") or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "mp3"
    if head[:2] in (b"\xff\xf1", b"\xff\xf9"):
        return "aac"
    return ""


def mp4_seconds(data: bytes) -> float | None:
    """The length an MP4 file states in its movie header, or None."""
    at = data.find(b"mvhd")
    if at < 0:
        return None
    wide = data[at + 4:at + 5] == b"\x01"
    scale_at, length_at, size = (at + 24, at + 28, 8) if wide else (at + 16, at + 20, 4)
    scale = int.from_bytes(data[scale_at:scale_at + 4], "big")
    length = int.from_bytes(data[length_at:length_at + size], "big")
    return length / scale if scale else None


def readable(data: bytes) -> bool:
    """Whether the bytes are a photo, or a voice message short enough to send to a model."""
    kind = sniff(data)
    if kind.startswith("image/"):
        return True
    return bool(kind) and len(data) <= AUDIO_BYTES and (mp4_seconds(data) or 0) <= VOICE_SECONDS


class MediaReader:
    """Safe to call from several threads."""

    def __init__(self, key: str, *, transport: httpx.BaseTransport | None = None,
                 seconds: float = SECONDS) -> None:
        self._key, self.seconds = key, seconds
        # httpx logs every address it asks at INFO, and a Messenger file's is a signed link.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        self._client = httpx.Client(transport=transport, trust_env=False)
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="media-model")
        # Files wait on their model calls, so they must not share the models' threads.
        self._files = ThreadPoolExecutor(max_workers=4, thread_name_prefix="media-file")

    def read_all(self, urls: list[str]) -> list[Reading]:
        """Read several attachments at once, in one deadline; one reading per address."""
        deadline = time.monotonic() + self.seconds
        jobs = [self._files.submit(self.read_url, url, deadline=deadline) for url in urls]
        readings = []
        for job in jobs:
            try:
                readings.append(job.result(timeout=max(0.0, deadline - time.monotonic()) + 1))
            except Exception as error:  # a reading never stops the chat's turn
                LOGGER.warning("media_read_failed error=%s", type(error).__name__)
                readings.append(Reading())
        return readings

    def read_url(self, url: str, *, deadline: float | None = None) -> Reading:
        """Download one Messenger attachment and read it."""
        deadline = deadline or time.monotonic() + self.seconds
        data = self.fetch(url, deadline)
        return self.read(data, deadline=deadline) if data else Reading()

    def fetch(self, url: str, deadline: float) -> bytes | None:
        """The file at a Messenger address, or None. Only https on Meta's hosts, redirects
        checked like the first address, at most FILE_BYTES. The address is never logged: its
        query is a signed link."""
        target, reason = url, "redirects"
        try:
            for _ in range(REDIRECTS + 1):
                if reason := refuse_url(target, HOSTS):
                    break
                left = deadline - time.monotonic()
                if left <= 0:
                    reason = "time"
                    break
                self._client.cookies.clear()
                with self._client.stream("GET", target, timeout=left) as response:
                    if response.is_redirect:
                        target = urljoin(target, response.headers.get("location", ""))
                        reason = "redirects"
                        continue
                    if response.status_code != 200:
                        reason = f"http_{response.status_code}"
                        break
                    body = bytearray()
                    for chunk in response.iter_bytes(65536):
                        body.extend(chunk)
                        if len(body) > FILE_BYTES or time.monotonic() > deadline:
                            return self._refused("too_large_or_slow")
                    return bytes(body) or self._refused("empty")
        except (httpx.HTTPError, httpx.InvalidURL) as error:
            reason = type(error).__name__
        return self._refused(reason)

    @staticmethod
    def _refused(reason: str) -> None:
        LOGGER.warning("media_fetch_refused reason=%s", reason)
        return None

    def read(self, data: bytes, *, deadline: float | None = None) -> Reading:
        """What a voice message or a photo says. Never raises."""
        deadline = deadline or time.monotonic() + self.seconds
        if not readable(data):
            return Reading()
        kind = sniff(data)
        if kind.startswith("image/"):
            return self._photo(data, kind, deadline)
        return self._voice(data, kind, deadline)

    def _voice(self, data: bytes, audio_format: str, deadline: float) -> Reading:
        part = {"type": "input_audio", "input_audio": {
            "data": base64.b64encode(data).decode(), "format": audio_format}}
        jobs = [self._pool.submit(self._ask, model, VOICE_SYSTEM, part, "voice", VOICE_SCHEMA,
                                  deadline, 0)
                for model in (SPEECH_MODEL, VOICE_MODEL)]
        (heard, first), (words, second) = (self._result(job, deadline) for job in jobs)
        cost = first + second
        if not (heard and words and heard.get("speech") and str(heard.get("text")).strip()
                and words.get("speech")):
            return Reading(cost_usd=cost)
        # A VIN heard is not a VIN read: one wrong character is another car.
        text = VIN_IN_TEXT.sub("[…]", media_text.clean(words.get("text"), VOICE_CHARS))
        return Reading(media_text.span(media_text.VOICE, text, VOICE_CHARS), cost)

    def _photo(self, data: bytes, content_type: str, deadline: float) -> Reading:
        part = {"type": "image_url", "image_url": {
            "url": f"data:{content_type};base64,{base64.b64encode(data).decode()}"}}

        def ask(model: str) -> tuple[dict | None, float]:
            job = self._pool.submit(self._ask, model, PHOTO_SYSTEM, part, "photo", PHOTO_SCHEMA,
                                    deadline, None)
            return self._result(job, deadline)

        fields, cost = ask(PHOTO_MODEL)
        if not fields:
            return Reading(cost_usd=cost)
        kind = fields.get("kind")
        vin = _vin(fields.get("vin")) if kind in DOCUMENTS else ""
        if vin:
            second, more = ask(VIN_MODEL)
            cost += more
            if not second or _vin(second.get("vin")) != vin or not _checks_out(vin):
                vin = ""
        mark, text = describe(fields, vin)
        return Reading(media_text.span(mark, text, PHOTO_CHARS), cost)

    @staticmethod
    def _result(job: Future, deadline: float) -> tuple[dict | None, float]:
        try:
            return job.result(timeout=max(0.0, deadline - time.monotonic()))
        except TimeoutError:
            return None, 0.0

    def _ask(self, model: str, system: str, part: dict, name: str, schema: dict,
             deadline: float, temperature: float | None) -> tuple[dict | None, float]:
        body: dict[str, Any] = {
            "model": model, "provider": PROVIDER, "usage": {"include": True},
            "max_tokens": ANSWER_TOKENS,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": [part]}],
            "response_format": {"type": "json_schema", "json_schema": {
                "name": name, "strict": True, "schema": schema}},
        }
        if temperature is not None:
            body["temperature"] = temperature
        started, cost, answer = time.monotonic(), 0.0, None
        try:
            reply = self._client.post(URL, json=body,
                                      timeout=max(0.5, deadline - time.monotonic()),
                                      headers={"Authorization": f"Bearer {self._key}"})
            reply.raise_for_status()
            data = reply.json()
            cost = float((data.get("usage") or {}).get("cost") or 0)
            answer = json.loads(data["choices"][0]["message"]["content"])
            if not isinstance(answer, dict):
                answer = None
            outcome = "answered" if answer else "not_an_object"
        except httpx.HTTPStatusError as exc:
            outcome = f"http_{exc.response.status_code}"
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError,
                AttributeError) as exc:
            outcome = type(exc).__name__
        # Never the file or what was read from it: they are the customer's.
        LOGGER.log(logging.INFO if answer else logging.WARNING,
                   "media_model model=%s outcome=%s seconds=%.1f cost=%s",
                   model, outcome, time.monotonic() - started, cost)
        return answer, cost


LONG_NUMBER = re.compile(r"(?:\d[ -]?){7}")


def _vin(value: object) -> str:
    candidate = re.sub(r"[\s-]", "", str(value or "")).upper()
    return candidate if VIN_PATTERN.fullmatch(candidate) else ""


def _checks_out(vin: str) -> bool:
    """North American VINs carry a check digit; elsewhere it is not reliably used."""
    check = vin_checksum(vin)
    return check["applicability"] != "NORTH_AMERICAN_WMI" or check["status"] == "MATCH"


def describe(fields: dict, vin: str) -> tuple[str, str]:
    """The span kind and text of one photo's fields. Only the fields its kind may have are
    used; ``vin`` is the one two models agreed on, or ""."""
    kind = fields.get("kind")

    def field(name: str, limit: int = 60) -> str:
        # The agreed VIN is the only way a VIN gets in. A document or plate also never gives
        # a long number: it would be the owner's ID or phone.
        text = media_text.clean(VIN_IN_TEXT.sub(" ", str(fields.get(name) or "")), limit)
        return "" if kind in DOCUMENTS and LONG_NUMBER.search(text) else text

    def items(name: str, count: int) -> list[str]:
        values = fields.get(name) if isinstance(fields.get(name), list) else []
        return [text for value in values if (text := media_text.clean(value, 40))
                and not VIN_IN_TEXT.search(text) and not VOLUME.fullmatch(text)][:count]

    if kind in DOCUMENTS:
        if vin:
            # The VIN is decoded by the shop; its car needs no second telling.
            return media_text.DOCUMENT, f"VIN {vin}"
        year = field("year", 4)
        car = " ".join(filter(None, (field("make"), field("model"),
                                     year if re.fullmatch(r"(?:19|20)\d\d", year) else "")))
        litres = _litres(fields.get("engine_litres"))
        chassis = field("chassis_code", 12)
        parts = [car, f"ძრავი {litres}" if litres else "", field("fuel", 20),
                 f"ძარა {chassis}" if chassis else "",
                 "VIN ვერ იკითხება" if str(fields.get("vin") or "").strip() else ""]
        return media_text.DOCUMENT, ", ".join(filter(None, parts))
    if kind == "part":
        return media_text.PHOTO, f"ნაწილი: {field('part_name') or 'რომელია, ვერ დგინდება'}"
    if kind == "package_label":
        codes = items("part_codes", 8)
        parts = [field("part_name"), field("brand"), field("product_line"),
                 f"კოდი {' '.join(codes)}" if codes else ""]
        return media_text.PHOTO, "ყუთი: " + ", ".join(filter(None, parts))
    if kind == "oil_or_fluid":
        product = " ".join(filter(None, (field("brand"), field("product_line"),
                                         field("grade", 20))))
        return media_text.PHOTO, "ზეთი ან სითხე: " + ", ".join(
            filter(None, (product or field("part_name"), *items("specs", 6))))
    return media_text.PHOTO, ""


def _litres(value: object) -> str:
    """An engine size in litres from "2.5" or cubic centimetres "2494"; "" when it is neither."""
    match = re.search(r"\d+(?:[.,]\d+)?", str(value or ""))
    if not match:
        return ""
    number = float(match.group().replace(",", "."))
    if number >= 600:
        number /= 1000
    return f"{number:.1f}" if 0.5 <= number <= 9 else ""
