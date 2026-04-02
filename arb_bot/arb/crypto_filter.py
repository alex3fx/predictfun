"""Crypto market filtering and keyword detection."""
from __future__ import annotations

import re

CRYPTO_KEYWORDS: dict[str, list[str]] = {
    "BTC": ["btc", "bitcoin"],
    "ETH": ["eth", "ethereum", "ether"],
    "SOL": ["sol", "solana"],
    "XRP": ["xrp", "ripple"],
}

# Combined regex per currency
_PATTERNS: dict[str, re.Pattern] = {
    coin: re.compile(r"\b(" + "|".join(kws) + r")\b", re.IGNORECASE)
    for coin, kws in CRYPTO_KEYWORDS.items()
}

_ANY_PATTERN = re.compile(
    r"\b(" + "|".join(kw for kws in CRYPTO_KEYWORDS.values() for kw in kws) + r")\b",
    re.IGNORECASE,
)


def detect_coin(text: str) -> str | None:
    """Return the currency (BTC/ETH/SOL/XRP) mentioned in text, or None."""
    for coin, pat in _PATTERNS.items():
        if pat.search(text):
            return coin
    return None


def is_crypto_market(text: str) -> bool:
    """True if market title mentions any supported crypto."""
    return bool(_ANY_PATTERN.search(text))


def same_coin(text_a: str, text_b: str) -> bool:
    """True if both texts mention the same crypto currency."""
    coin_a = detect_coin(text_a)
    coin_b = detect_coin(text_b)
    return coin_a is not None and coin_a == coin_b
