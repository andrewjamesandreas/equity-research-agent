"""Interpret FMP Stock Peers without changing the retained provider response."""

from app.domain.financial_payloads import (
    PeerExclusion,
    PeerSet,
    ProviderIdentity,
    RawPeerSetPayload,
)


def normalize_subject_symbol(symbol: str) -> str:
    """Normalize a nonempty request symbol without guessing exchange aliases."""
    normalized = symbol.strip().upper()
    if not normalized:
        raise ValueError("Stock Peers requires a nonempty subject symbol")
    return normalized


def interpret_fmp_peer_set(payload: RawPeerSetPayload) -> PeerSet:
    """Extract stable Stock Peers rows and explain self/duplicate exclusions.

    A successful empty list means no peers. An error object, malformed row or
    missing symbol is invalid evidence and must not be reported as empty coverage.
    """
    if payload.provider != ProviderIdentity.FMP or payload.dataset != "stock-peers":
        raise ValueError("Expected an FMP Stock Peers payload")
    subject = normalize_subject_symbol(payload.subject_symbol)
    if payload.request_params != {"symbol": subject}:
        raise ValueError("Stock Peers request metadata does not match its subject")
    if not isinstance(payload.raw_data, list):
        raise ValueError("FMP Stock Peers must return a JSON array")
    symbols: list[str] = []
    seen: set[str] = set()
    exclusions: list[PeerExclusion] = []
    for index, row in enumerate(payload.raw_data):
        if not isinstance(row, dict) or not isinstance(row.get("symbol"), str):
            raise ValueError(f"FMP Stock Peers row {index} requires a symbol")
        symbol = normalize_subject_symbol(row["symbol"])
        if symbol == subject:
            exclusions.append(
                PeerExclusion(source_index=index, symbol=symbol, reason="subject")
            )
        elif symbol in seen:
            exclusions.append(
                PeerExclusion(source_index=index, symbol=symbol, reason="duplicate")
            )
        else:
            symbols.append(symbol)
            seen.add(symbol)
    return PeerSet(
        subject_symbol=subject,
        request_symbols=tuple(symbols),
        exclusions=tuple(exclusions),
    )
