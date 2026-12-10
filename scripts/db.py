#!/usr/bin/env python3
"""
Shared SQLite layer for fetch.py / fetch_ny_corporations.py / fetch_nj_licenses.py. Each source
gets its OWN small sqlite file (`oath.sqlite`, `ny_corporations.sqlite`, `nj_licenses.sqlite`),
each small enough to commit to git directly and compressed the same way the old *.json.deflate
snapshots always were — no GitHub Release, no size-tier juggling needed for any of these three.

FMCSA is deliberately NOT one of these. It used to be (2.25M rows nationwide, ~146MB
compressed) — the single biggest reason this pipeline kept growing (too big for git -> GitHub
Release -> too big to ship raw -> compress -> still a bulk re-download every time it changed).
TruckNarcAI now looks FMCSA carriers up live, per company, against data.transportation.gov
directly (see FMCSAClient.swift) instead of mirroring the whole registry — a company lookup is
a handful of rows over the network, never a multi-million-row download+decode. That live lookup
needs no local snapshot and nothing here builds one.

No JSON decoding and no full-dataset array is ever held in memory on-device for the three
sources that DO get a local copy — see TruckNarcAI's own crash reports (12/9/2026): every
on-device crash on the iPhone XR traced to decoding one of these snapshots' multi-hundred-
thousand-row JSON array into memory at once. Indexed SQLite queries never materialize more than
the matching rows, regardless of the table's size on disk.

`oath_idling` carries two columns precomputed here, not on the phone: `plate_normalized` and
`plate_state`, parsed out of `violation_details` with the exact same regex
`PriorOffense.parsePlate` uses in the app (TruckNarcAI/Models/PriorOffense.swift) — parsing once
here, indexed, means a plate lookup is `WHERE plate_normalized = ? AND plate_state = ?` instead of
a per-row regex scan over the whole table on-device. The NY corporations table carries a
`name_normalized` column the same way, mirroring `PriorOffense.normalizeRespondent`.

Incremental: OATH (by `ticket_number`) and NY corporations (by `dos_id`) use Socrata's own
`$order` column as a stable, monotonically-assigned cursor, so each run only fetches rows past
the last-seen one and UPSERTs them — a full rebuild only happens the first time a source's
sqlite file doesn't exist yet. NJ licenses has no stable cursor at all (it's a full Playwright
scrape of a wizard, not a queryable API) — that source's table is fully replaced every run
instead of UPSERTed.
"""
import re
import sqlite3
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# One small file per source — see module docstring for why FMCSA isn't one of these.
DB_PATHS = {
    "oath": REPO_ROOT / "oath.sqlite",
    "ny_corporations": REPO_ROOT / "ny_corporations.sqlite",
    "nj_licenses": REPO_ROOT / "nj_licenses.sqlite",
}

CORPORATE_WORDS = {"INC", "INCORPORATED", "LLC", "CORP", "CORPORATION", "CO", "COMPANY", "LTD", "LP", "LLP", "THE"}

# Mirrors PriorOffense.parsePlate's `plateRegex` exactly (TruckNarcAI/Models/PriorOffense.swift).
_PLATE_RE = re.compile(r"\b([A-Z]{2})\s+LICENSE\s+PLATE\s+([A-Z0-9\-]+)")
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def violation_day(raw: str | None) -> str | None:
    """Mirrors PriorOffense.day(from:) exactly — first 10 chars, validated as yyyy-MM-dd.
    Precomputed so the app's plate-lookup query can filter/sort on a clean indexed column
    instead of a raw ISO-ish string that sometimes carries a time suffix."""
    if not raw or len(raw) < 10:
        return None
    d = raw[:10]
    return d if _DAY_RE.match(d) else None


def normalize_respondent(s: str) -> str:
    """Mirrors PriorOffense.normalizeRespondent exactly."""
    if not s:
        return ""
    cleaned = s.upper().replace("&", " AND ").replace(".", "").replace(",", " ").replace("'", "").replace("-", " ")
    words = [w for w in cleaned.split() if w]
    return " ".join(w for w in words if w not in CORPORATE_WORDS)


def parse_plate(details: str):
    """Returns (plate_normalized, plate_state, plate_complete) or (None, None, None)."""
    if not details:
        return None, None, None
    text = details.upper()
    m = _PLATE_RE.search(text)
    if not m:
        return None, None, None
    state = m.group(1)
    plate_raw = m.group(2)
    plate = re.sub(r"[^A-Z0-9]", "", plate_raw)
    rest = text[m.end():].strip()
    return plate, state, bool(rest)


SCHEMAS = {
    "oath": """
CREATE TABLE IF NOT EXISTS oath_idling (
    ticket_number TEXT PRIMARY KEY,
    violation_date TEXT,
    issuing_agency TEXT,
    respondent_last_name TEXT,
    respondent_address_house TEXT,
    respondent_address_borough TEXT,
    respondent_address_zip_code TEXT,
    hearing_status TEXT,
    hearing_result TEXT,
    charge_1_code_section TEXT, charge_1_code_id INTEGER,
    charge_2_code_section TEXT, charge_2_code_id INTEGER,
    charge_3_code_section TEXT, charge_3_code_id INTEGER,
    charge_4_code_section TEXT, charge_4_code_id INTEGER,
    plate_normalized TEXT,
    plate_state TEXT,
    plate_complete INTEGER,
    violation_day TEXT
);
CREATE INDEX IF NOT EXISTS idx_oath_plate ON oath_idling(plate_normalized, plate_state, violation_day);
CREATE INDEX IF NOT EXISTS idx_oath_respondent ON oath_idling(respondent_last_name);

-- Only ~34 distinct charge descriptions exist across the whole dataset (DEP's charge wording is
-- fixed boilerplate) but the raw text was 15.4% of the DB's bytes, repeated 373K times over.
-- Normalized here instead: an id the app joins against, shipped once.
CREATE TABLE IF NOT EXISTS charge_codes (
    id INTEGER PRIMARY KEY,
    description TEXT UNIQUE
);

-- `violation_details` (free-text vehicle description + plate) is NOT stored here at all — it was
-- 49.5% of the DB's bytes alone, and is only ever read for the handful of tickets a plate check
-- actually matches (0-20 per check, out of 373K rows), not the whole table. plate_normalized/
-- plate_state/plate_complete (parsed from it right here, same as before) are what the app
-- actually queries by; the free text itself is fetched live, on demand, only for matched tickets,
-- straight from NYC's own public OATH dataset by ticket_number (same source, same data — just
-- not mirrored locally for 373K rows nobody's plate check will ever touch).
CREATE TABLE IF NOT EXISTS sync_state (
    source TEXT PRIMARY KEY,
    last_cursor TEXT,
    last_synced_at TEXT,
    row_count INTEGER
);
""",
    "ny_corporations": """
CREATE TABLE IF NOT EXISTS ny_corporations (
    dos_id TEXT PRIMARY KEY,
    current_entity_name TEXT,
    location_address_1 TEXT, location_city TEXT, location_state TEXT, location_zip TEXT,
    dos_process_address_1 TEXT, dos_process_city TEXT, dos_process_state TEXT, dos_process_zip TEXT,
    name_normalized TEXT
);
CREATE INDEX IF NOT EXISTS idx_nycorp_name ON ny_corporations(name_normalized);

CREATE TABLE IF NOT EXISTS sync_state (
    source TEXT PRIMARY KEY,
    last_cursor TEXT,
    last_synced_at TEXT,
    row_count INTEGER
);
""",
    "nj_licenses": """
CREATE TABLE IF NOT EXISTS nj_licenses (
    full_name TEXT,
    license_no TEXT,
    profession_name TEXT,
    license_type_name TEXT,
    expiration_date TEXT,
    addr_line_1 TEXT, addr_line_2 TEXT, addr_city TEXT, addr_state TEXT, addr_zipcode TEXT, addr_county TEXT,
    license_status_name TEXT,
    name_normalized TEXT,
    PRIMARY KEY (full_name, license_no)
);
CREATE INDEX IF NOT EXISTS idx_njlic_name ON nj_licenses(name_normalized);

CREATE TABLE IF NOT EXISTS sync_state (
    source TEXT PRIMARY KEY,
    last_cursor TEXT,
    last_synced_at TEXT,
    row_count INTEGER
);
""",
}


def connect(source: str) -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATHS[source])
    conn.executescript(SCHEMAS[source])
    if source == "oath":
        _migrate_oath(conn)
    return conn


def _migrate_oath(conn: sqlite3.Connection) -> None:
    """Additive, idempotent migration for an oath.sqlite committed before `violation_day`
    existed — the file lives on in git across runs, not recreated from the schema each time, so
    a new column needs an explicit ALTER + backfill, not just a CREATE TABLE change."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(oath_idling)")}
    if "violation_day" not in cols:
        conn.execute("ALTER TABLE oath_idling ADD COLUMN violation_day TEXT")
        conn.execute(
            "UPDATE oath_idling SET violation_day = "
            "CASE WHEN length(violation_date) >= 10 AND substr(violation_date,1,10) GLOB "
            "'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' THEN substr(violation_date,1,10) ELSE NULL END"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_oath_plate ON oath_idling(plate_normalized, plate_state, violation_day)")
        conn.commit()

    if "charge_1_code_id" not in cols:
        # Shrink pass (12/9/2026): normalize the ~34 distinct charge descriptions into
        # charge_codes + an id column, and drop violation_details entirely (see schema comment —
        # it's fetched live per-ticket now, not mirrored for all 373K rows).
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS charge_codes (id INTEGER PRIMARY KEY, description TEXT UNIQUE);
            ALTER TABLE oath_idling ADD COLUMN charge_1_code_id INTEGER;
            ALTER TABLE oath_idling ADD COLUMN charge_2_code_id INTEGER;
            ALTER TABLE oath_idling ADD COLUMN charge_3_code_id INTEGER;
            ALTER TABLE oath_idling ADD COLUMN charge_4_code_id INTEGER;
        """)
        for n in (1, 2, 3, 4):
            conn.execute(f"""
                INSERT OR IGNORE INTO charge_codes (description)
                SELECT DISTINCT charge_{n}_code_description FROM oath_idling
                WHERE charge_{n}_code_description IS NOT NULL AND charge_{n}_code_description != ''
            """)
            conn.execute(f"""
                UPDATE oath_idling SET charge_{n}_code_id = (
                    SELECT id FROM charge_codes WHERE description = oath_idling.charge_{n}_code_description
                ) WHERE charge_{n}_code_description IS NOT NULL AND charge_{n}_code_description != ''
            """)
        conn.executescript("""
            ALTER TABLE oath_idling DROP COLUMN charge_1_code_description;
            ALTER TABLE oath_idling DROP COLUMN charge_2_code_description;
            ALTER TABLE oath_idling DROP COLUMN charge_3_code_description;
            ALTER TABLE oath_idling DROP COLUMN charge_4_code_description;
            ALTER TABLE oath_idling DROP COLUMN violation_details;
        """)
        conn.commit()
        conn.execute("VACUUM")


_charge_code_cache: dict[str, int] = {}


def charge_code_id(conn: sqlite3.Connection, description: str | None) -> int | None:
    if not description:
        return None
    cached = _charge_code_cache.get(description)
    if cached is not None:
        return cached
    conn.execute("INSERT OR IGNORE INTO charge_codes (description) VALUES (?)", (description,))
    row = conn.execute("SELECT id FROM charge_codes WHERE description = ?", (description,)).fetchone()
    _charge_code_cache[description] = row[0]
    return row[0]


def get_cursor(conn: sqlite3.Connection, source: str) -> str | None:
    row = conn.execute("SELECT last_cursor FROM sync_state WHERE source = ?", (source,)).fetchone()
    return row[0] if row else None


def set_sync_state(conn: sqlite3.Connection, source: str, cursor: str, row_count: int) -> None:
    conn.execute(
        "INSERT INTO sync_state (source, last_cursor, last_synced_at, row_count) VALUES (?, ?, datetime('now'), ?) "
        "ON CONFLICT(source) DO UPDATE SET last_cursor = excluded.last_cursor, "
        "last_synced_at = excluded.last_synced_at, row_count = excluded.row_count",
        (source, cursor, row_count),
    )


def upsert_oath(conn: sqlite3.Connection, rows: list[dict]) -> None:
    for r in rows:
        # violation_details is parsed for plate fields right here, then discarded — not stored
        # (see schema comment: it's fetched live per-ticket on-device instead).
        plate, state, complete = parse_plate(r.get("violation_details"))
        vday = violation_day(r.get("violation_date"))
        c1 = charge_code_id(conn, r.get("charge_1_code_description"))
        c2 = charge_code_id(conn, r.get("charge_2_code_description"))
        c3 = charge_code_id(conn, r.get("charge_3_code_description"))
        c4 = charge_code_id(conn, r.get("charge_4_code_description"))
        conn.execute(
            """INSERT INTO oath_idling (
                ticket_number, violation_date, issuing_agency, respondent_last_name,
                respondent_address_house, respondent_address_borough, respondent_address_zip_code,
                hearing_status, hearing_result,
                charge_1_code_section, charge_1_code_id,
                charge_2_code_section, charge_2_code_id,
                charge_3_code_section, charge_3_code_id,
                charge_4_code_section, charge_4_code_id,
                plate_normalized, plate_state, plate_complete, violation_day
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(ticket_number) DO UPDATE SET
                violation_date=excluded.violation_date, issuing_agency=excluded.issuing_agency,
                respondent_last_name=excluded.respondent_last_name,
                respondent_address_house=excluded.respondent_address_house,
                respondent_address_borough=excluded.respondent_address_borough,
                respondent_address_zip_code=excluded.respondent_address_zip_code,
                hearing_status=excluded.hearing_status, hearing_result=excluded.hearing_result,
                charge_1_code_section=excluded.charge_1_code_section,
                charge_1_code_id=excluded.charge_1_code_id,
                charge_2_code_section=excluded.charge_2_code_section,
                charge_2_code_id=excluded.charge_2_code_id,
                charge_3_code_section=excluded.charge_3_code_section,
                charge_3_code_id=excluded.charge_3_code_id,
                charge_4_code_section=excluded.charge_4_code_section,
                charge_4_code_id=excluded.charge_4_code_id,
                plate_normalized=excluded.plate_normalized, plate_state=excluded.plate_state,
                plate_complete=excluded.plate_complete, violation_day=excluded.violation_day""",
            (
                r.get("ticket_number"), r.get("violation_date"), r.get("issuing_agency"),
                r.get("respondent_last_name"), r.get("respondent_address_house"),
                r.get("respondent_address_borough"), r.get("respondent_address_zip_code"),
                r.get("hearing_status"), r.get("hearing_result"),
                r.get("charge_1_code_section"), c1,
                r.get("charge_2_code_section"), c2,
                r.get("charge_3_code_section"), c3,
                r.get("charge_4_code_section"), c4,
                plate, state, int(complete) if complete is not None else None, vday,
            ),
        )


def upsert_ny_corporations(conn: sqlite3.Connection, rows: list[dict]) -> None:
    for r in rows:
        name_norm = normalize_respondent(r.get("current_entity_name") or "")
        conn.execute(
            """INSERT INTO ny_corporations (
                dos_id, current_entity_name, location_address_1, location_city, location_state,
                location_zip, dos_process_address_1, dos_process_city, dos_process_state,
                dos_process_zip, name_normalized
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(dos_id) DO UPDATE SET
                current_entity_name=excluded.current_entity_name,
                location_address_1=excluded.location_address_1, location_city=excluded.location_city,
                location_state=excluded.location_state, location_zip=excluded.location_zip,
                dos_process_address_1=excluded.dos_process_address_1,
                dos_process_city=excluded.dos_process_city,
                dos_process_state=excluded.dos_process_state, dos_process_zip=excluded.dos_process_zip,
                name_normalized=excluded.name_normalized""",
            (
                r.get("dos_id"), r.get("current_entity_name"), r.get("location_address_1"),
                r.get("location_city"), r.get("location_state"), r.get("location_zip"),
                r.get("dos_process_address_1"), r.get("dos_process_city"),
                r.get("dos_process_state"), r.get("dos_process_zip"), name_norm,
            ),
        )


def replace_nj_licenses(conn: sqlite3.Connection, rows: list[dict]) -> None:
    """Full replace, not an upsert merge — this source has no stable cursor (a full Playwright
    scrape every run is the only option), so a plain merge would let a license that's since been
    removed/renewed-under-a-new-number linger forever. A full re-fetch already gives us a
    complete, authoritative row set each time, so truncate-and-reinsert is both simpler and more
    correct than tracking deletions by hand."""
    conn.execute("DELETE FROM nj_licenses")
    for r in rows:
        name_norm = normalize_respondent(r.get("full_name") or "")
        conn.execute(
            """INSERT INTO nj_licenses (
                full_name, license_no, profession_name, license_type_name, expiration_date,
                addr_line_1, addr_line_2, addr_city, addr_state, addr_zipcode, addr_county,
                license_status_name, name_normalized
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(full_name, license_no) DO UPDATE SET
                profession_name=excluded.profession_name, license_type_name=excluded.license_type_name,
                expiration_date=excluded.expiration_date, addr_line_1=excluded.addr_line_1,
                addr_line_2=excluded.addr_line_2, addr_city=excluded.addr_city,
                addr_state=excluded.addr_state, addr_zipcode=excluded.addr_zipcode,
                addr_county=excluded.addr_county, license_status_name=excluded.license_status_name,
                name_normalized=excluded.name_normalized""",
            (
                r.get("full_name"), r.get("license_no"), r.get("profession_name"),
                r.get("license_type_name"), r.get("expiration_date"), r.get("addr_line_1"),
                r.get("addr_line_2"), r.get("addr_city"), r.get("addr_state"),
                r.get("addr_zipcode"), r.get("addr_county"), r.get("license_status_name"), name_norm,
            ),
        )
