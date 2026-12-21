export function resolveDisplayUnit(
  publishedUnit: unknown,
  savedUnit: unknown,
  metric: unknown,
): string {
  if (typeof publishedUnit === "string" && publishedUnit.trim())
    return publishedUnit.trim();

  // Captured responses and the public memo may predate published display units.
  const unit = typeof savedUnit === "string" ? savedUnit.trim() : "";
  if (
    (unit === "ratio" || unit === "fraction") &&
    (metric === "current_ratio" ||
      metric === "net_debt_to_ebitda" ||
      metric === "liquidity.current_ratio.v1")
  )
    return "multiple";
  return ["fraction", "ratio", "yield"].includes(unit) ? "percent" : unit;
}
