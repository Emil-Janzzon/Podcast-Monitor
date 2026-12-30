"""The indices shares are compared with on the Track record page.

prices.py fetches them, webdata.py measures against them.
"""
from typing import NamedTuple


class Index(NamedTuple):
    symbol: str         # at Yahoo
    label: str
    currency: str
    dividends: bool     # are dividends reinvested in it?


# The choices on the page. Yahoo has no usable history for the dividend versions of OMXS30,
# small caps and MSCI World, so funds that reinvest their dividends stand in for them.
INDICES = {
    "omxs30": Index("XACT-OMXS30.ST", "OMXS30 inkl. utdelning (Xact-fond)", "SEK", True),
    "omxs30-pris": Index("^OMX", "OMXS30 utan utdelning", "SEK", False),
    "stockholm": Index("^OMXSBGI", "Stockholmsbörsen inkl. utdelning", "SEK", True),
    "smabolag": Index("XACT-SMABOLAG.ST", "Svenska småbolag inkl. utdelning (Xact-fond)", "SEK", True),
    "sp500": Index("^SP500TR", "S&P 500 inkl. utdelning", "USD", True),
    "varlden": Index("IWDA.AS", "Världen inkl. utdelning (MSCI World-fond)", "EUR", True),
}
# used when no index is chosen
NORDIC, OTHER = INDICES["stockholm"], INDICES["sp500"]

NORDIC_SUFFIXES = (".ST", ".OL", ".CO", ".HE", ".NGM")   # .NGM: data/manual_prices.csv
GERMAN_SUFFIXES = (".F", ".MU", ".DE", ".SG", ".DU", ".HM", ".HA", ".BE")
NORDIC_EXCHANGES = ("stockholm", "first north", "spotlight", "ngm", "nordic growth", "oslo",
                    "copenhagen", "köpenhamn", "helsinki", "helsingfors")


def index_for(symbol, exchange=None):
    """Nordic index for Nordic symbols, and for Nordic companies priced on a German list."""
    nordic = symbol and (symbol.endswith(NORDIC_SUFFIXES) or symbol.endswith(GERMAN_SUFFIXES)
                         and any(x in (exchange or "").lower() for x in NORDIC_EXCHANGES))
    return NORDIC if nordic else OTHER


# Yahoo quotes some markets in hundredths; the exchange rate is the same
MINOR_UNITS = {"GBp": "GBP", "GBX": "GBP", "ILA": "ILS", "ZAc": "ZAR"}


def fx_symbol(currency):
    """Yahoo's symbol for a currency in SEK, None for SEK itself."""
    currency = MINOR_UNITS.get(currency, currency)
    return None if currency == "SEK" else f"{currency}SEK=X"
