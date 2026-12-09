#!/usr/bin/env python3
"""
Shared SQLite layer for all four fetch_*.py scripts — replaces the old
"build one big JSON array, deflate-compress it" output with one committed `data.sqlite`
(`oath_idling`, `fmcsa_carriers`, `ny_corporations`, `nj_licenses`, plus a `sync_state` table
recording each source's last-ingested cursor) so the app can open it directly with no JSON
decoding and no full-dataset array ever held in memory — see TruckNarcAI's own crash reports
(12/9/2026): every on-device crash on the iPhone XR traced to decoding one of these snapshots'
multi-hundred-thousand-row JSON array into memory at once. FMCSA alone is 2.25M rows.

`oath_idling` carries two columns precomputed here, not on the phone: `plate_normalized` and
`plate_state`, parsed out of `violation_details` with the exact same regex
`PriorOffense.parsePlate` uses in the app (TruckNarcAI/Models/PriorOffense.swift) — parsing once
here, indexed, means a plate lookup is `WHERE plate_normalized = ? AND plate_state = ?` instead of
a per-row regex scan over the whole table on-device. The three company tables carry a
`name_normalized` column the same way, mirroring `PriorOffense.normalizeRespondent`.

Incremental: OATH (by `ticket_number`) and NY corporations (by `dos_id`) use Socrata's own
`$order` column as a stable, monotonically-assigned cursor, so each run only fetches rows past
the last-seen one and UPSERTs them — a full rebuild only happens the first time `data.sqlite`
doesn't exist yet. FMCSA does the same by `dot_number`, with one known gap: a carrier whose
`status_code` flips from active to inactive AFTER we've already ingested it won't be re-checked
(nothing revisits an already-seen `dot_number`), so a very small number of now-inactive carriers
can linger in the local table until FMCSA assigns enough new DOT numbers to make the drift
noticeable — acceptable for an address-lookup fallback, not acceptable to pretend isn't a
limitation. NJ licenses has no stable cursor at all (it's a full Playwright scrape of a wizard,
not a queryable API) — that source's table is fully replaced every run instead of UPSERted.
"""
import re
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data.sqlite"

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


SCHEMA = """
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
    violation_details TEXT,
    charge_1_code_section TEXT, charge_1_code_description TEXT,
    charge_2_code_section TEXT, charge_2_code_description TEXT,
    charge_3_code_section TEXT, charge_3_code_description TEXT,
    charge_4_code_section TEXT, charge_4_code_description TEXT,
    plate_normalized TEXT,
    plate_state TEXT,
    plate_complete INTEGER,
    violation_day TEXT
);
CREATE INDEX IF NOT EXISTS idx_oath_plate ON oath_idling(plate_normalized, plate_state, violation_day);
CREATE INDEX IF NOT EXISTS idx_oath_respondent ON oath_idling(respondent_last_name);

CREATE TABLE IF NOT EXISTS fmcsa_carriers (
    dot_number TEXT PRIMARY KEY,
    legal_name TEXT,
    dba_name TEXT,
    phy_street TEXT, phy_city TEXT, phy_state TEXT, phy_zip TEXT, phy_country TEXT,
    status_code TEXT,
    power_units TEXT,
    name_normalized TEXT
);
CREATE INDEX IF NOT EXISTS idx_fmcsa_name ON fmcsa_carriers(name_normalized);

CREATE TABLE IF NOT EXISTS ny_corporations (
    dos_id TEXT PRIMARY KEY,
    current_entity_name TEXT,
    location_address_1 TEXT, location_city TEXT, location_state TEXT, location_zip TEXT,
    dos_process_address_1 TEXT, dos_process_city TEXT, dos_process_state TEXT, dos_process_zip TEXT,
    name_normalized TEXT
);
CREATE INDEX IF NOT EXISTS idx_nycorp_name ON ny_corporations(name_normalized);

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
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Additive, idempotent migrations for a data.sqlite published before a column existed —
    the file lives on as a GitHub Release asset across runs, not recreated from the schema each
    time, so a new column needs an explicit ALTER + backfill, not just a CREATE TABLE change."""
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
        plate, state, complete = parse_plate(r.get("violation_details"))
        vday = violation_day(r.get("violation_date"))
        conn.execute(
            """INSERT INTO oath_idling (
                ticket_number, violation_date, issuing_agency, respondent_last_name,
                respondent_address_house, respondent_address_borough, respondent_address_zip_code,
                hearing_status, hearing_result, violation_details,
                charge_1_code_section, charge_1_code_description,
                charge_2_code_section, charge_2_code_description,
                charge_3_code_section, charge_3_code_description,
                charge_4_code_section, charge_4_code_description,
                plate_normalized, plate_state, plate_complete, violation_day
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(ticket_number) DO UPDATE SET
                violation_date=excluded.violation_date, issuing_agency=excluded.issuing_agency,
                respondent_last_name=excluded.respondent_last_name,
                respondent_address_house=excluded.respondent_address_house,
                respondent_address_borough=excluded.respondent_address_borough,
                respondent_address_zip_code=excluded.respondent_address_zip_code,
                hearing_status=excluded.hearing_status, hearing_result=excluded.hearing_result,
                violation_details=excluded.violation_details,
                charge_1_code_section=excluded.charge_1_code_section,
                charge_1_code_description=excluded.charge_1_code_description,
                charge_2_code_section=excluded.charge_2_code_section,
                charge_2_code_description=excluded.charge_2_code_description,
                charge_3_code_section=excluded.charge_3_code_section,
                charge_3_code_description=excluded.charge_3_code_description,
                charge_4_code_section=excluded.charge_4_code_section,
                charge_4_code_description=excluded.charge_4_code_description,
                plate_normalized=excluded.plate_normalized, plate_state=excluded.plate_state,
                plate_complete=excluded.plate_complete, violation_day=excluded.violation_day""",
            (
                r.get("ticket_number"), r.get("violation_date"), r.get("issuing_agency"),
                r.get("respondent_last_name"), r.get("respondent_address_house"),
                r.get("respondent_address_borough"), r.get("respondent_address_zip_code"),
                r.get("hearing_status"), r.get("hearing_result"), r.get("violation_details"),
                r.get("charge_1_code_section"), r.get("charge_1_code_description"),
                r.get("charge_2_code_section"), r.get("charge_2_code_description"),
                r.get("charge_3_code_section"), r.get("charge_3_code_description"),
                r.get("charge_4_code_section"), r.get("charge_4_code_description"),
                plate, state, int(complete) if complete is not None else None, vday,
            ),
        )


def upsert_fmcsa(conn: sqlite3.Connection, rows: list[dict]) -> None:
    for r in rows:
        legal = r.get("legal_name") or ""
        dba = r.get("dba_name") or ""
        name_norm = normalize_respondent(legal) or normalize_respondent(dba)
        conn.execute(
            """INSERT INTO fmcsa_carriers (
                dot_number, legal_name, dba_name, phy_street, phy_city, phy_state, phy_zip,
                phy_country, status_code, power_units, name_normalized
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(dot_number) DO UPDATE SET
                legal_name=excluded.legal_name, dba_name=excluded.dba_name,
                phy_street=excluded.phy_street, phy_city=excluded.phy_city,
                phy_state=excluded.phy_state, phy_zip=excluded.phy_zip,
                phy_country=excluded.phy_country, status_code=excluded.status_code,
                power_units=excluded.power_units, name_normalized=excluded.name_normalized""",
            (
                r.get("dot_number"), legal, dba, r.get("phy_street"), r.get("phy_city"),
                r.get("phy_state"), r.get("phy_zip"), r.get("phy_country"), r.get("status_code"),
                r.get("power_units"), name_norm,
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
