"""Deterministic name → CAMIS resolution from the user's own words (no model, no embeddings).

A name alone never establishes identity. If several CAMIS values share the name, we look only for
distinguishing attributes the user actually typed: borough, ZIP code, or the street's core name.
Exactly one surviving candidate is *proposed* (the user confirms); otherwise identity stays ambiguous.
"""
from datetime import date as calendar_date
import re

BOROUGHS = {"MANHATTAN": "Manhattan", "BROOKLYN": "Brooklyn", "QUEENS": "Queens", "BRONX": "Bronx",
            "STATEN ISLAND": "Staten Island"}
STREET_SUFFIXES = {"AVENUE", "AVE", "STREET", "ST", "BOULEVARD", "BLVD", "ROAD", "RD", "PLACE", "PL", "PLAZA",
                   "PARKWAY", "PKWY", "LANE", "LN", "DRIVE", "DR", "WAY", "COURT", "CT", "TERRACE", "EAST",
                   "WEST", "NORTH", "SOUTH", "E", "W", "N", "S"}


def _norm(text):
    return " " + re.sub(r"[^A-Z0-9]+", " ", (text or "").upper()).strip() + " "


def _find_spans(q, name):
    needle = f" {name} "
    spans = []
    start = 0
    while (pos := q.find(needle, start)) != -1:
        spans.append((pos + 1, pos + 1 + len(name)))
        start = pos + 1
    return spans


def _name_matches_with_spans(question, groups):
    """Distinct CAMIS whose DBA appears as a whole word sequence, with surviving spans in normalized text."""
    q = _norm(question)
    matched = {}
    for g in groups:
        camis = g["camis"]
        if camis in matched:
            continue
        name = _norm(g.get("dba")).strip()
        if len(name) >= 4:
            spans = _find_spans(q, name)
            if spans:
                matched[camis] = (g, spans)
    all_spans = [span for _, spans in matched.values() for span in spans]
    # Drop shorter DBA matches whose every occurrence falls strictly inside a longer matched DBA.
    kept = {
        camis: (g, [span for span in spans
                    if not any(s1 <= span[0] and span[1] <= e1 and span != (s1, e1) for s1, e1 in all_spans)])
        for camis, (g, spans) in matched.items()
    }
    return q, {camis: entry for camis, entry in kept.items() if entry[1]}


def name_matches(question, groups):
    """Distinct CAMIS whose DBA appears as a whole word sequence in the question."""
    _, matched = _name_matches_with_spans(question, groups)
    return {camis: g for camis, (g, _) in matched.items()}


def _mask_spans(q, spans):
    if not spans:
        return q
    merged = []
    for s, e in sorted(spans):
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    parts = []
    cursor = 0
    for s, e in merged:
        parts.append(q[cursor:s])
        # Keep a non-matching boundary so words separated by a masked DBA never become adjacent.
        parts.append(" | ")
        cursor = e
    parts.append(q[cursor:])
    return " " + re.sub(r"\s+", " ", "".join(parts)).strip() + " "


def _street_core(street):
    return [t for t in _norm(street).split() if t not in STREET_SUFFIXES and len(t) >= 3 and not t.isdigit()]


def _signals_norm(q_norm, g):
    found = []
    boro = _norm(g.get("boro")).strip()
    if boro and f" {boro} " in q_norm:
        found.append(f"borough '{g['boro']}'")
    raw_zip = g.get("zipcode")
    zipcode = _norm(str(raw_zip)).strip() if raw_zip is not None and not isinstance(raw_zip, bool) else ""
    if zipcode and f" {zipcode} " in q_norm:
        found.append(f"ZIP '{str(raw_zip).strip()}'")
    core = _street_core(g.get("street"))
    if core and all(f" {t} " in q_norm for t in core):
        found.append(f"street '{g['street'].strip()}'")
    return found


def signals(question, g):
    """Attributes of candidate g that the user explicitly typed."""
    return _signals_norm(_norm(question), g)


def resolve(question, groups):
    """Return {status, candidates, camis, evidence}.

    status: no_name | unique_name | resolved_by_attributes | ambiguous
    """
    q_norm, matched = _name_matches_with_spans(question, groups)
    cands = {camis: g for camis, (g, _) in matched.items()}
    if not cands:
        return {"status": "no_name", "candidates": {}, "camis": None, "evidence": []}
    if len(cands) == 1:
        camis = next(iter(cands))
        return {"status": "unique_name", "candidates": cands, "camis": camis,
                "evidence": [f"only one CAMIS in this snapshot has the name '{cands[camis]['dba']}'"]}
    # Mask matched DBA spans so borough/street words inside the restaurant's own name never disambiguate it.
    all_spans = [span for _, spans in matched.values() for span in spans]
    residual = _mask_spans(q_norm, all_spans)
    scored = {c: _signals_norm(residual, g) for c, g in cands.items()}
    survivors = [c for c, s in scored.items() if s]
    if len(survivors) == 1:
        c = survivors[0]
        return {"status": "resolved_by_attributes", "candidates": cands, "camis": c,
                "evidence": [f"name '{cands[c]['dba']}' matches {len(cands)} restaurants"]
                + [f"your words matched {s}" for s in scored[c]]}
    return {"status": "ambiguous", "candidates": cands, "camis": None,
            "evidence": [f"name matches {len(cands)} restaurants"]
            + ([f"{len(survivors)} still match your location words"] if survivors else
               ["no borough, ZIP, or street in the question distinguishes them"])}


MONTHS = {m: i for i, m in enumerate(["JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE", "JULY", "AUGUST",
                                       "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER"], start=1)}


def _valid_calendar_date(year, month, day):
    try:
        calendar_date(year, month, day)
        return True
    except ValueError:
        return False


def _iso_date_parts(value):
    if not isinstance(value, str):
        return None
    try:
        d = calendar_date.fromisoformat(value)
    except ValueError:
        return None
    if d.isoformat() != value:
        return None
    return d.year, d.month, d.day


_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_MONTH_DATE_RE = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|"
    r"November|December)\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?\b",
    re.I,
)


def _dates_in(question):
    """Explicit dates the user typed: ISO YYYY-MM-DD or 'October 5[, 2026]'. Returns (month, day, year|None)."""
    found = []
    for m in _ISO_DATE_RE.finditer(question):
        yy, mm, dd = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if _valid_calendar_date(yy, mm, dd):
            found.append((m.start(), (mm, dd, yy)))
    for m in _MONTH_DATE_RE.finditer(question):
        mm, dd = MONTHS[m.group(1).upper()], int(m.group(2))
        yy = int(m.group(3)) if m.group(3) else None
        if _valid_calendar_date(yy if yy is not None else 2024, mm, dd):
            found.append((m.start(), (mm, dd, yy)))
    found.sort(key=lambda item: item[0])
    return [date_parts for _, date_parts in found]


def auto_scope(question, groups):
    """One-line scope from the user's own words. Every decision is recorded in `steps` for display.

    Returns {mode: entity|conceptual|ambiguous, camis, date, borough, resolution, steps[str]}.
    """
    steps = []
    res = resolve(question, groups)
    q = _norm(question)
    if res["status"] == "ambiguous":
        steps += res["evidence"] + ["identity NOT resolved to one → each same-name restaurant answered separately, never merged"]
        return {"mode": "ambiguous", "camis": None, "date": None, "borough": None, "resolution": res, "steps": steps}
    if res["camis"]:
        camis = res["camis"]
        steps += res["evidence"] + [f"→ CAMIS {camis} ({res['candidates'][camis]['dba']}, {res['candidates'][camis]['address']})"]
        dates = sorted({d for g in groups if g["camis"] == camis
                        and (d := g.get("inspection_date_key")) and _iso_date_parts(d)},
                       reverse=True)
        wanted = _dates_in(question)
        date = None
        if wanted:
            mon, day, year = wanted[0]
            match = [d for d in dates
                     if (parts := _iso_date_parts(d)) is not None
                     and parts[1] == mon and parts[2] == day and (year is None or parts[0] == year)]
            if len(match) == 1:
                date = match[0]
                steps.append(f"date {date} taken from your words")
            elif len(match) > 1:
                date = match[0]
                steps.append(f"your date matches {len(match)} years in this snapshot → using the most recent, {date}")
            else:
                # Keep the user's explicit date even if absent; exact recovery then reports the gap honestly.
                if year is None:
                    years = [parts[0] for g in groups
                             if (parts := _iso_date_parts(g.get("inspection_date_key"))) is not None]
                    year = max(years) if years else None
                if year is not None and _valid_calendar_date(year, mon, day):
                    date = f"{year:04d}-{mon:02d}-{day:02d}"
                    steps.append(f"date {date} taken from your words (year assumed from snapshot if not given); "
                                 "not among this restaurant's snapshot dates")
        if date is None:
            date = dates[0] if dates else None
            steps.append(f"no date given → {date}, the latest date in this snapshot for this CAMIS "
                         "(not necessarily the latest city inspection)")
        return {"mode": "entity", "camis": camis, "date": date, "borough": None, "resolution": res, "steps": steps}
    boroughs = [v for k, v in BOROUGHS.items() if f" {k} " in q]
    borough = boroughs[0] if len(boroughs) == 1 else None
    steps.append("no restaurant name found → conceptual question across restaurants")
    if borough:
        steps.append(f"borough '{borough}' taken literally from your words → filter on both branches")
    elif len(boroughs) > 1:
        steps.append(f"multiple boroughs named ({', '.join(boroughs)}) → no single-borough filter applied")
    return {"mode": "conceptual", "camis": None, "date": None, "borough": borough, "resolution": res, "steps": steps}
