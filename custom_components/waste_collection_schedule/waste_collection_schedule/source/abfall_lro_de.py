"""Landkreis Rostock (abfall-lro.de).

Yearly calendar behind a letters lookup, with one wrinkle: the lookup page
differs depending on the municipality. Every municipality except Güstrow lists
a municipal PDF calendar link on the main page; Güstrow itself is resolved
per-street from a separate page. ``_extract_letters`` mirrors whichever of the
two HTML shapes applies.

Calendar identifiers can change from one year to the next. Each requested year
is resolved from the page whose calendar links belong to that year, following
the provider's year navigation when the default page shows another year.

In December the next year is requested too. A year that is not published yet
is skipped in December. If the calendar endpoint answers HTTP 200 with the text
"Directory not found!", skip_failures_from=1 skips it for next year only.

Not preserved: the legacy source's cached-letter-then-retry fallback
(BaseSource performs the lookup fresh on every fetch).
"""

import re
from typing import ClassVar, final
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Tag
from bs4.element import NavigableString
from waste_collection_schedule import retrievers
from waste_collection_schedule import waste_types as wt
from waste_collection_schedule.base_source import BaseSource
from waste_collection_schedule.config_params import municipality, street, text_field
from waste_collection_schedule.exceptions import SourceArgumentNotFoundWithSuggestions
from waste_collection_schedule.parsers import EachResponse, IcsParser
from waste_collection_schedule.transformers import ICSTransformer

API_URL = "https://www.abfall-lro.de/de/abfuhrtermine/"
GUESTROW_URL = "https://www.abfall-lro.de/de/abfuhrtermine/guestrow.php"
ICAL_URL = "https://www.abfall-lro.de/default-wGlobal/wGlobal/abfuhrtermine/ical.php"

# The ICS regex captures everything after "Leerung " (e.g. "Schwarze Tonne
# (2W)"); the legacy source classified by the first word only
# (``d[1].split()[0]``), which is the bin colour, not the waste stream name.
_TYPE_VALUE_MAP = {
    "Schwarze": wt.GENERAL_WASTE,
    "Grüne": wt.ORGANIC,
    "Blaue": wt.PAPER,
    "Gelbe": wt.RECYCLABLES,
}


def _first_word(label: str) -> str:
    return label.split()[0] if label.split() else label


def _is_guestrow(municipality_name: str) -> bool:
    return municipality_name.lower().replace("ü", "u") in (
        "gustrow",
        "güstrow",
        "guestrow",
    )


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "y")


def _normalize(text: str) -> str:
    return text.lower().replace(" ", "").replace("(", "").replace(")", "")


def _extract_letters(lookup, municipality: str, street: str | None = None, **_) -> str:
    municipality_name = municipality
    street_name = street
    soup = lookup

    if _is_guestrow(municipality_name):
        if not street_name:
            raise SourceArgumentNotFoundWithSuggestions(
                "street",
                "",
                [
                    "street is required for Güstrow -- see "
                    "https://www.abfall-lro.de/de/abfuhrtermine/guestrow.php"
                ],
            )
        streets = []
        for link in soup.find_all("a"):
            if not isinstance(link, Tag):
                continue
            href = link.get("href")
            if not (
                isinstance(href, str)
                and href.endswith(".pdf")
                and "abfuhrtermine" in href
            ):
                continue
            text = link.text.strip()
            streets.append(text)
            if street_name.lower().replace(" ", "") == text.lower().replace(" ", ""):
                return href.split("/")[-1].split(".")[0]
        raise SourceArgumentNotFoundWithSuggestions("street", street_name, streets)

    municipalities = []
    for link in soup.find_all("a"):
        if not isinstance(link, Tag):
            continue
        href = link.get("href")
        if not (
            isinstance(href, str)
            and href.startswith("/default")
            and href.endswith(".pdf")
        ):
            continue
        text = link.text.strip()
        if isinstance(link.next_sibling, NavigableString):
            text += " " + link.next_sibling.strip()
        municipalities.append(text)
        if _normalize(municipality_name) == _normalize(text):
            return href.split("/")[-1].split(".")[0]

    raise SourceArgumentNotFoundWithSuggestions(
        "municipality", municipality_name, [*municipalities, "Güstrow"]
    )


def _soup(response, **_) -> BeautifulSoup:
    return BeautifulSoup(response.text, "html.parser")


def _has_year(soup: BeautifulSoup, year: int) -> bool:
    for link in soup.find_all("a"):
        href = link.get("href")
        if isinstance(href, str):
            match = re.search(r"/abfuhrtermine/(\d{4})/pdf/[^/]+\.pdf$", href)
            if match and int(match.group(1)) == year:
                return True
    return False


def _calendar_page(href) -> str | None:
    if not isinstance(href, str):
        return None
    url = urljoin(API_URL, href)
    parsed = urlsplit(url)
    if (
        parsed.scheme == "https"
        and parsed.netloc == urlsplit(API_URL).netloc
        and parsed.path.startswith(urlsplit(API_URL).path)
    ):
        return url
    return None


def _year_page_url(year, initial, **_) -> str:
    for link in initial.find_all("a"):
        if link.get_text(strip=True) == str(year):
            url = _calendar_page(link.get("href"))
            if url:
                return url
    raise ValueError(f"Landkreis Rostock has not published a calendar page for {year}")


def _initial_letters(
    year, initial, municipality: str, street: str | None = None, **_
) -> str | None:
    if _has_year(initial, year):
        return _extract_letters(initial, municipality, street)
    return None


def _require_year(soup: BeautifulSoup, year: int) -> None:
    if not _has_year(soup, year):
        raise ValueError(f"Landkreis Rostock calendar page does not contain {year}")


def _year_letters(
    response, year, initial, municipality: str, street: str | None = None, **_
) -> str | tuple[str]:
    soup = _soup(response)
    _require_year(soup, year)
    if not _is_guestrow(municipality) or not street:
        return _extract_letters(soup, municipality, street)
    for link in soup.find_all("a"):
        url = _calendar_page(link.get("href"))
        if url and urlsplit(url).path.rsplit("/", 1)[-1].startswith("guestrow"):
            return (url,)
    raise ValueError(f"Landkreis Rostock has no Güstrow calendar page for {year}")


def _resolved_letters(year, initial, selected, **_) -> str | None:
    return selected if isinstance(selected, str) else None


def _guestrow_letters(response, year, initial, selected, municipality: str, **params):
    soup = _soup(response)
    _require_year(soup, year)
    return _extract_letters(soup, municipality, params.get("street"))


def _schedule_params(
    year,
    letters,
    black_rhythm=None,
    green_rhythm=None,
    black_seasonal=False,
    green_seasonal=False,
    **_,
) -> dict:
    args = {
        "letters": letters,
        "year": year,
        # An unset optional field arrives as None; this provider wants the
        # parameter present but empty, so coerce rather than pass "None" through.
        "black": black_rhythm or "",
        "green": green_rhythm or "",
        "yellow": "y",
        "blue": "y",
    }
    if _truthy(black_seasonal):
        args["bsaison"] = "y"
    if _truthy(green_seasonal):
        args["gsaison"] = "y"
    return args


@final
class Source(BaseSource):
    TITLE = "Landkreis Rostock"
    DESCRIPTION = "Source for Landkreis Rostock."
    URL = "https://www.abfall-lro.de/"
    COUNTRY = "de"

    TEST_CASES: ClassVar[dict] = {
        "Alt Kätwin": {
            "municipality": "Alt Kätwin",
            "black_rhythm": "2w",
            "green_rhythm": "4w",
        },
        "Altenhagen (Lohmen)": {
            "municipality": "Altenhagen (Lohmen)",
            "black_rhythm": "2w",
            "green_rhythm": "2w",
        },
        "Qualitz": {
            "municipality": "Qualitz",
            "black_rhythm": "",
            "green_rhythm": "2w",
            "green_seasonal": True,
        },
        "Güstrow Werlestraße": {
            "municipality": "Güstrow",
            "street": "Werlestraße",
            "black_rhythm": "2w",
            "green_rhythm": "2w",
        },
    }

    HOWTO: ClassVar[dict] = {
        "en": (
            "Provide the municipality name as shown at "
            "https://www.abfall-lro.de/de/abfuhrtermine/ (including any sub "
            "region in brackets). Use 'Güstrow' with a street for Güstrow city "
            "streets. black_rhythm/green_rhythm are '2w', '4w' or blank, as "
            "shown for your municipality on that page; tick black_seasonal / "
            "green_seasonal if that bin is only collected seasonally."
        ),
    }

    PARAMS = (
        municipality(),
        street(optional=True),
        # Empty string is a valid rhythm (no scheduled rhythm at all), so these
        # are optional rather than required-non-empty at the PARAMS level; the
        # legacy signature still requires the argument be passed explicitly.
        text_field(
            "black_rhythm", label="Black bin rhythm (2w/4w/blank)", optional=True
        ),
        text_field(
            "green_rhythm", label="Green bin rhythm (2w/4w/blank)", optional=True
        ),
        text_field("black_seasonal", label="Black bin seasonal", optional=True),
        text_field("green_seasonal", label="Green bin seasonal", optional=True),
    )
    RAISE_ON_EMPTY = True

    retrieve = retrievers.YearlyRetriever(
        prepare=retrievers.Lookup(
            lambda municipality, **_: (
                GUESTROW_URL if _is_guestrow(municipality) else API_URL
            ),
            pick=_soup,
        ),
        fetch=retrievers.Request(
            ICAL_URL,
            before=(
                retrievers.Lookup(
                    _year_page_url,
                    given=_initial_letters,
                    pick=_year_letters,
                ),
                retrievers.Lookup(
                    lambda year, initial, selected, **_: selected[0],
                    given=_resolved_letters,
                    pick=_guestrow_letters,
                ),
            ),
            params=lambda year, initial, selected, letters, **params: _schedule_params(
                year, letters, **params
            ),
        ),
    )
    parse = EachResponse(IcsParser(regex=r"Leerung (.*)"), skip_failures_from=1)
    transform = ICSTransformer(type_value_map=_TYPE_VALUE_MAP, clean=_first_word)

    def __init__(
        self,
        municipality: str,
        black_rhythm: str,
        green_rhythm: str,
        street: str | None = None,
        black_seasonal: bool | str = False,
        green_seasonal: bool | str = False,
    ):
        super().__init__(
            municipality=municipality,
            street=street,
            black_rhythm=black_rhythm,
            green_rhythm=green_rhythm,
            black_seasonal=_truthy(black_seasonal),
            green_seasonal=_truthy(green_seasonal),
        )
