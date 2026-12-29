// Which days had something flagged. For the calendar in History and the streak on Home.

export const midnight = (ms) => new Date(ms).setHours(0, 0, 0, 0);

/** Days are counted on the calendar, so a change to summer time doesn't matter. */
export const daysBetween = (from, to) => Math.round((midnight(to) - midnight(from)) / 86_400_000);

export function addDays(ms, days) {
  const date = new Date(midnight(ms));
  date.setDate(date.getDate() + days);
  return date.getTime();
}

// "Dismissed" means the resident said nothing was there, "doubted" that the AI saw nothing.
export const real = (findings) => findings.filter((f) => f.ended !== "dismissed" && !f.doubted);

/** Something flagged is on every day from when it was flagged until it was gone. */
export const onDay = (found, day) => midnight(found.flagged_ms) <= day && day <= midnight(found.ended_ms ?? found.seen_ms);

/** "flagged", "quiet" (watched, nothing flagged) or "none" (before the route was marked, or still to come). */
export function dayState(day, findings, sinceMs) {
  if (real(findings).some((f) => onDay(f, day))) return "flagged";
  return sinceMs && day >= midnight(sinceMs) && day <= Date.now() ? "quiet" : "none";
}

/** Since when nothing has been flagged: the end of the last finding, or when watching began. Null while something is there. */
export function quietSince(findings, sinceMs) {
  const list = real(findings);
  if (!sinceMs || list.some((f) => !f.ended)) return null;
  return Math.max(sinceMs, ...list.map((f) => f.ended_ms));
}
