/* Scale helpers. Plain arithmetic only, so server and client renders agree exactly. */

/** The largest power of ten not above `value` (value > 0). */
function powerOfTen(value: number): number {
  let power = 1;
  while (power * 10 <= value) power *= 10;
  while (power > value) power /= 10;
  return power;
}

/** A 1 / 2 / 2.5 / 5 × 10ⁿ step that splits `span` into about `count` intervals. */
export function niceStep(span: number, count: number): number {
  const raw = span / Math.max(count, 1);
  if (!(raw > 0)) return 1;
  const power = powerOfTen(raw);
  const unit = raw / power;
  const nice = unit <= 1 ? 1 : unit <= 2 ? 2 : unit <= 2.5 ? 2.5 : unit <= 5 ? 5 : 10;
  return nice * power;
}

export type Domain = { min: number; max: number; ticks: number[] };

/** A domain widened to clean tick values around [min, max]. */
export function niceDomain(min: number, max: number, count = 4): Domain {
  const span = max - min || Math.abs(max) || 1;
  const step = niceStep(span, count);
  const start = Math.floor(min / step) * step;
  const end = Math.ceil(max / step) * step;
  const ticks: number[] = [];
  for (let value = start; value <= end + step / 2; value += step) {
    ticks.push(Math.round(value * 1e6) / 1e6);
  }
  return { min: start, max: end, ticks };
}

/** A tight domain with proportional padding and no ticks (sparklines). */
export function paddedDomain(min: number, max: number, padding = 0.08): Domain {
  const pad = (max - min) * padding || Math.abs(max) * 0.01 || 1;
  return { min: min - pad, max: max + pad, ticks: [] };
}
