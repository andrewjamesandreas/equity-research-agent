"""Display semantics for saved financial units and metric identities."""

_MULTIPLES = frozenset(
    ("current_ratio", "net_debt_to_ebitda", "liquidity.current_ratio.v1")
)


def financial_display_unit(unit: str, metric: str) -> str:
    """Resolve a display unit without converting the saved value or raw unit."""
    unit = unit.strip()
    if unit in ("fraction", "ratio") and metric in _MULTIPLES:
        return "multiple"
    if unit in ("fraction", "ratio", "yield"):
        return "percent"
    return unit
