"""Fuzzy market matching between predict.fun and Polymarket."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from rapidfuzz import fuzz, process

from arb_bot.arb.crypto_filter import is_crypto_market, same_coin
from arb_bot.feeds.state import MarketInfo


@dataclass
class MarketPair:
    pf_market: MarketInfo       # predict.fun
    pm_market: MarketInfo       # polymarket
    match_score: float          # 0-100 fuzzy score
    pm_yes_token: str = ""
    pm_no_token: str = ""


def _normalize(text: str) -> str:
    """Lowercase, strip punctuation, normalize whitespace."""
    text = text.lower()
    text = re.sub(r"[^\w\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def match_markets(
    pf_markets: list[MarketInfo],
    pm_markets: list[MarketInfo],
    min_score: float = 65.0,
) -> list[MarketPair]:
    """
    Match predict.fun markets to Polymarket markets using fuzzy title matching.

    We compare normalized question/title strings.
    Only pairs above `min_score` are returned.
    """
    if not pf_markets or not pm_markets:
        return []

    # Only match crypto markets (BTC/ETH/SOL/XRP)
    pf_crypto = [m for m in pf_markets if is_crypto_market(m.question or m.title)]
    pm_crypto = [m for m in pm_markets if is_crypto_market(m.question or m.title)]

    if not pf_crypto or not pm_crypto:
        return []

    # Build Polymarket lookup: normalized_title -> MarketInfo
    pm_normalized = {_normalize(m.question or m.title): m for m in pm_crypto}
    pm_titles = list(pm_normalized.keys())

    pairs: list[MarketPair] = []
    seen_pm_ids: set[str] = set()

    for pf in pf_crypto:
        pf_norm = _normalize(pf.question or pf.title)
        if not pf_norm:
            continue

        # Must mention the same coin
        pf_text = pf.question or pf.title

        # rapidfuzz: get best match
        result = process.extractOne(
            pf_norm,
            pm_titles,
            scorer=fuzz.token_set_ratio,
            score_cutoff=min_score,
        )
        if result is None:
            continue

        best_pm_norm, score, _ = result
        pm = pm_normalized[best_pm_norm]

        # Require same currency
        if not same_coin(pf_text, pm.question or pm.title):
            continue

        # Avoid duplicating PM markets (take best PF match only)
        if pm.id in seen_pm_ids:
            # Check if this new PF match is better
            existing = next((p for p in pairs if p.pm_market.id == pm.id), None)
            if existing and score <= existing.match_score:
                continue
            elif existing:
                pairs.remove(existing)
        seen_pm_ids.add(pm.id)

        pairs.append(MarketPair(
            pf_market=pf,
            pm_market=pm,
            match_score=score,
            pm_yes_token=pm.yes_token_id or "",
            pm_no_token=pm.no_token_id or "",
        ))

    # Sort by match quality
    pairs.sort(key=lambda p: -p.match_score)
    return pairs
