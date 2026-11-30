"""Reviewed engine-oil facts for documented VIN series and bottle labels."""

from __future__ import annotations

import json
import re
from pathlib import Path

from automotive.assistant_followup import IDENTITY, conflicts, oil_grade
from automotive.assistant_oil_quote import is_engine_oil
from automotive.categories import OIL_EXCLUSIONS
from automotive.codes import normalize_code
from automotive.vin import vin_checksum

_SPEC = re.compile(
    r"\b(?:VW\s*\d{3}[. ]?\d{2}|MB(?:[- ]approval)?\s*\d{3}\.\d{1,2}|"
    r"(?:BMW\s*)?LL[- ]?(?:01|04|12|14|17|19)(?:\s*FE\+?)?|"
    r"ACEA\s*[AC]\d(?:/B\d)?|API\s*S[LMNPQ]|ILSAC\s*GF[- ]?[4567][AB]?|"
    r"dexos\s*[12DR](?:\s*gen\s*\d)?|"
    r"WSS[- ]?M2C[\dA-Z-]+)(?![\w+])", re.IGNORECASE,
)


_REFERENCES = {
    entry["descriptor"]: entry for entry in json.loads(
        Path(__file__).with_name("oil_vehicle_references.json").read_text(encoding="utf-8")
    )
}


_ENGINE_ALIASES = {entry["engine_code"]: frozenset(entry.get("aliases", []))
                   for entry in _REFERENCES.values()}


def reference_engine_matches(supplied: str | None, documented: str) -> bool:
    code = str(supplied or documented).upper()
    return code == documented or code in _ENGINE_ALIASES.get(documented, ())


def manufacturer_reference(vin: str | None, decoded: dict, stated: dict) -> dict | None:
    """Service facts for documented US-market VIN series and corroborating decoder facts."""
    if not vin or len(vin) != 17 or not re.fullmatch(r"[0-9X]", vin[8]):
        return None
    reference = _REFERENCES.get(f"{vin[:8]}*{vin[9:11]}")
    if not reference or not re.fullmatch(r"[0-9]{6}", vin[11:]):
        return None
    expected, displacement = reference["decoder"], reference["displacement_l"]
    engine_code = reference["engine_code"]
    fuels = reference.get("fuels", ("gasoline", "petrol"))
    if (vin_checksum(vin)["status"] != "MATCH"
            or str(decoded.get("fuel", "")).casefold() not in fuels
            or str(decoded.get("displacement_l", "")).rstrip("0").rstrip(".") != displacement
            or any(str(decoded.get(key, "")).casefold() != value
                   for key, value in expected.items())
            or conflicts(decoded, stated, (*IDENTITY, "displacement_l"))):
        return None
    for vehicle in (decoded, stated):
        if (str(vehicle.get("market") or "US").casefold() != "us"
                or not reference_engine_matches(vehicle.get("engine_code"), engine_code)
                or str(vehicle.get("fuel") or "gasoline").casefold() not in fuels):
            return None
    return {"engine_code": engine_code, "capacity_l": reference["capacity_l"],
            "approval_options": [list(option) for option in reference["approval_options"]],
            "grades": list(reference["grades"]), "sources": list(reference["sources"]),
            "source_url": reference["source_url"]}


# These are catalogue leads for a physical-label check. The underlying documentation
# identifies the formulations, while the card remains unverified for the actual package.
_STOCK_FORMULATIONS = (
    ("VW 502 00", "0W-40", "petronas", r"\bsyntium\s+supreme\s+e\b"),
    ("API CERTIFICATION SEAL", "0W-20", "petronas",
     r"\bsyntium\s+hybrid\b.*\bsp\s*/\s*dexos\s*1\b"),
    ("API CERTIFICATION SEAL", "0W-20", "mobil",
     r"\b831976\b.*\bafe\b.*\bgen\s*3\b"),
)


_MB_MOBIL_LABEL = re.compile(
    r"\b(?:831705|832142)\s*/\s*mobil-1\s+afs\b.*\b229\.5(?![\w.])", re.IGNORECASE,
)


def stock_candidate(name: str, brand: str, needs: dict) -> bool:
    grade = oil_grade(name)
    if not grade or grade not in needs.get("grades", []) or not oil_candidate(name, ""):
        return False
    if (["MB 229.5"] in needs["approval_options"] and grade == "0W-40"
            and brand.casefold() in {"mobil", "mobil-1"} and _MB_MOBIL_LABEL.search(name)):
        return True
    return any(
        all(states_spec(name, spec) for spec in option)
        or any(option == [approval] and grade == viscosity and brand.casefold() == maker
               and re.search(formulation, name, re.IGNORECASE)
               for approval, viscosity, maker, formulation in _STOCK_FORMULATIONS)
        for option in needs["approval_options"]
    )


def documented_standards(claims: list[str]) -> set[str]:
    """Industry standards usable as leads at the same grade, per the API Motor Oil Guide."""
    codes = {normalize_code(claim) for claim in claims}
    for series in (("APISJ", "APISL", "APISM", "APISN", "APISP", "APISQ"),
                   ("ILSACGF5", "ILSACGF6A", "ILSACGF7A")):
        newest = max((index for index, code in enumerate(series) if code in codes), default=-1)
        codes.update(series[:newest + 1])
    return codes


def oil_candidate(name: str, code: str) -> bool:
    return is_engine_oil(name) or (bool(oil_grade(name) or oil_grade(code))
                                   and not re.search(OIL_EXCLUSIONS, name, re.IGNORECASE))


# An engine bound to one of these takes only an oil that states it: maker approvals and the
# low-ash ACEA C classes. API, ILSAC and ACEA A/B classes only rank the oils.
_BOUND = ("mb2", "vw", "ll", "dexos", "wss", "aceac")
# Editions of one standard, oldest first: a newer one covers an older.
_EDITIONS = (("apisj", "apisl", "apism", "apisn", "apisp", "apisq"),
             ("gf4", "gf5", "gf6", "gf7"))


def approval_keys(text: str) -> set[str]:
    """The approvals and standards a text names, each in one comparable spelling."""
    text = re.sub(r"long[\s-]?life[\s-]?", "LL-", text, flags=re.IGNORECASE)
    # The makers' full names stand for the short ones their approvals are written with.
    text = re.sub(r"volkswagen", "VW", text, flags=re.IGNORECASE)
    text = re.sub(r"mercedes(?:[- ]benz)?", "MB", text, flags=re.IGNORECASE)
    keys = set()
    for match in _SPEC.finditer(text):
        key = re.sub(r"[^a-z0-9+]", "", match.group().casefold()).removeprefix("bmw")
        key = re.sub(r"^mbapproval", "mb", key)
        key = re.sub(r"^ilsacgf(\d)[ab]?$", r"gf\1", key)
        if not key.startswith("acea"):
            # BMW has no "14 FE" or "17 FE" without the plus: oil names often drop it.
            keys.add(re.sub(r"^ll(14|17)fe$", r"ll\1fe+", re.sub(r"gen\d$", "", key)))
    # One prefix often names several numbers: "MB 229.31, 229.51", "VW 504.00 507.00".
    if re.search(r"(?<![a-z])MB(?![a-z])", text, re.IGNORECASE):
        keys.update(f"mb{series}{number}" for series, number in
                    re.findall(r"(?<![\d.])(22[6-9])\.(\d{1,2})(?![\d.])", text))
    if re.search(r"(?<![a-z])VW(?![a-z])", text, re.IGNORECASE):
        keys.update(f"vw{series}{number}" for series, number in
                    re.findall(r"(?<![\d.])(50\d)[ .]?(0\d)(?![\d.])", text))
    for classes in re.findall(r"ACEA[\s:]*((?:[ABC]\d[\s/,]*)+)", text, re.IGNORECASE):
        keys.update(f"acea{name.casefold()}" for name in re.findall(r"[ABC]\d", classes, re.I))
    # Oil names write them bare: "ECT C2/C3", "(C2/3)", "C-3", and VW's "(504/507)", "504/7".
    for classes in re.findall(r"(?<![\w.])C-?([1-6](?:\s*/\s*C?-?[1-6])*)(?![\w.])", text,
                              re.IGNORECASE):
        keys.update(f"aceac{number}" for number in re.findall(r"[1-6]", classes))
    for first, second in re.findall(
            r"(?<![\d.])(50[2-9])\s*/\s*(50[2-9]|[2-9])(?![\d.])", text):
        keys.update((f"vw{first}00", f"vw50{second[-1]}00"))
    return keys


def covers(claims: set[str], wanted: set[str]) -> bool:
    """Whether the claims meet any of the wanted approvals or standards."""
    return any(key in claims or any(
        key in series and claims.intersection(series[series.index(key):])
        for series in _EDITIONS) for key in wanted)


def bound_approval(standards: list[str]) -> tuple[str, str]:
    """The first approval among the standards that the engine is bound to, as its comparable
    key and its own words; two empty strings when there is none."""
    for standard in standards:
        for key in sorted(approval_keys(standard)):
            if key.startswith(_BOUND):
                return key, standard
    return "", ""


# Industry classes rank oils; a number of a maker's own, beside them or not, is what binds.
_INDUSTRY = re.compile(
    r"\b(?:API|ILSAC|ACEA\s*[AB])[\s:]*[A-Z]*[- ]?\d*[A-Z]?(?:/[A-Z]{1,2}-?\d)*", re.IGNORECASE)
_SAE = re.compile(r"SAE|\d{1,2}W-?\d{2}", re.IGNORECASE)
# Ford and Chrysler write their numbers on top of API/ILSAC, and few bottles print every one.
_ON_API = re.compile(r"M2C[- ]?\d{3}[- ]?[A-Z]\d?|\bMS[- ]?\d{4,5}\b", re.IGNORECASE)


def _oldest(classes: list[str]) -> str:
    """One industry class of each family, the oldest edition listed (a newer one covers it), as
    an offer names them; ACEA's only when nothing else is listed."""
    best: dict[str, tuple[int, str]] = {}
    for value in classes:
        family = _INDUSTRY.match(value).group()[:3].upper()
        keys = approval_keys(value)
        rank = min((series.index(key) for series in _EDITIONS for key in keys if key in series),
                   default=0)
        if family not in best or rank < best[family][0]:
            best[family] = (rank, value)
    if len(best) > 1:
        best.pop("ACE", None)
    return ", ".join(value for _, value in best.values())


def requirement(standards: list[str], oils: list[str]) -> tuple[str, str]:
    """What the engine needs of the lookup's standards, in words an offer may name, and the key
    it is compared by ("" when it cannot be read): the first maker approval or ACEA C class,
    else the oldest industry class of each family listed, of which an oil may show any. When
    none of ``oils`` shows that first one, a later one of the same maker that an oil shows
    stands instead. A Ford or Chrysler number that no oil shows gives way to the API/ILSAC
    listed with it."""
    industry = list(dict.fromkeys(
        match.group() for standard in standards for match in _SPEC.finditer(standard)
        if _INDUSTRY.match(match.group())))
    shown = [re.sub(r"[^A-Z0-9]", "", text.upper()) for text in oils]
    claims = set().union(*map(approval_keys, oils))
    first, family = None, ""
    for standard in standards:
        key = bound_approval([standard])[0]
        if not key and not re.search(r"\d", _SAE.sub("", _INDUSTRY.sub("", standard))):
            continue  # an industry class, or words without a number
        number = _ON_API.search(standard)
        if number and any(value.upper().startswith(("API", "ILSAC")) for value in industry):
            own = re.sub(r"[^A-Z0-9]", "", number.group().upper())
            if not any(own in text for text in shown):
                continue
        # Name the approval alone, without the industry class or words packed beside it.
        words = _INDUSTRY.sub("", standard).split(";")[0].strip(" /,&")
        if key and len(words) > 40:
            words = next((match.group() for match in _SPEC.finditer(words)), words)
        found = words or standard, key
        if first is None:
            first = found
            family = next((prefix for prefix in _BOUND if key.startswith(prefix)), "")
            if not family or covers(claims, {key}):
                break
        elif key.startswith(family) and covers(claims, {key}):
            return found
    return first or (_oldest(industry), "")


# Approvals of one maker, one of which may stand for another; an ACEA class is no maker's.
_MAKERS = ("mb2", "vw", "ll", "dexos", "wss")


def maker_bound(key: str) -> bool:
    return key.startswith(_MAKERS)


def stand_in(standards: list[str], key: str, claims: set[str],
             same_only: bool) -> tuple[str, str]:
    """What may stand for the required maker approval ``key`` when no stocked oil of the grade
    shows it: the first listed approval of the same maker that ``claims`` show, in any
    viscosity. ``same_only`` keeps to the required one. Words and key, or two empty strings."""
    family = next((prefix for prefix in _MAKERS if key.startswith(prefix)), "")
    for standard in standards if family else ():
        words, found = requirement([standard], [])
        if found.startswith(family) and (found == key or not same_only) \
                and covers(claims, {found}):
            return words, found
    return "", ""


def near_miss(text: str, required: str) -> bool:
    """Whether the text names another approval of the required one's family, and not it: 229.51
    for 229.5, dexos2 for dexos1. A spelling that cannot be read is no near miss."""
    family = next((prefix for prefix in _BOUND if required.startswith(prefix)), "")
    claims = approval_keys(text)
    return bool(family) and any(claim.startswith(family) for claim in claims) \
        and not covers(claims, {required})


def states_spec(text: str, spec: str) -> bool:
    def key(value: str) -> str:
        return re.sub(r"[^a-z0-9+]", "", value.casefold()).removeprefix("bmw")

    return any(key(match.group()) == key(spec) for match in _SPEC.finditer(text))
