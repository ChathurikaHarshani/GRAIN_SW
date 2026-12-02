"""
import_grc.py

Imports Raven Slingshot grain cart (.grc) data into the GMS MySQL database.

What this script does
---------------------
1. Reads Slingshot API credentials from .env through slingshot_client.py
2. Reads DB connection settings from .env
3. Lists grain cart files from Slingshot
4. Downloads and parses each .grc file
5. Resolves / creates:
   - Grower
   - Department   (Farm in GRC = Department in DB)
   - Field
   - Crop
   - Cart
6. Inserts one record per load into Harvest
7. Prevents duplicates using Harvest.External_Load_Key

Required .env variables
-----------------------
DB_HOST=localhost
DB_PORT=3307
DB_NAME=gms_db
DB_USER=gms_user
DB_PASSWORD=StrongPassword123!

RAVEN_API_KEY=...
RAVEN_SHARED_SECRET=...
RAVEN_ACCESS_KEY=...
RAVEN_BASE_URL=https://api.ravenslingshot.com

Before running
--------------
Make sure Harvest has these added columns:

ALTER TABLE Harvest
MODIFY COLUMN StorLoc_ID BIGINT UNSIGNED NULL;

ALTER TABLE Harvest
  ADD COLUMN Truck_ID VARCHAR(100) NULL AFTER Note,
  ADD COLUMN Destination VARCHAR(255) NULL AFTER Truck_ID,
  ADD COLUMN Test_Weight DECIMAL(8,2) NULL AFTER MC,
  ADD COLUMN Variety VARCHAR(120) NULL AFTER DryBushels,
  ADD COLUMN Load_Cell VARCHAR(100) NULL AFTER Variety,
  ADD COLUMN Source_File_Name VARCHAR(255) NULL AFTER Load_Cell,
  ADD COLUMN Source_File_ID BIGINT UNSIGNED NULL AFTER Source_File_Name,
  ADD COLUMN External_Load_Key VARCHAR(255) NULL AFTER Source_File_ID;

ALTER TABLE Harvest
  ADD UNIQUE KEY uq_harvest_external_load (External_Load_Key);

Run
---
python import_grc.py
python import_grc.py --year 2026
python import_grc.py --from-date 2026-01-01
python import_grc.py 93438245
python import_grc.py 93438245 93438246 93438247
python import_grc.py 93438245-93438260
"""

from __future__ import annotations

import argparse
import math
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

import pymysql
from dotenv import load_dotenv

from slingshot_client import SlingshotClient
from harvest_corrections import read_state, save_source, merge_source, corrected_bushels


load_dotenv()

DB_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost").strip(),
    "port": int(os.getenv("DB_PORT", "3306").strip()),
    "user": os.getenv("DB_USER", "").strip(),
    "password": os.getenv("DB_PASSWORD", "").strip(),
    "database": os.getenv("DB_NAME", "").strip(),
    "cursorclass": pymysql.cursors.DictCursor,
    "autocommit": False,
}


def safe_decimal(value: Any) -> Optional[float]:
    if value in (None, "", "null"):
        return None
    try:
        s = str(value).strip()
        s = s.replace(",", "")
        s = s.replace(" lbs", "")
        s = s.replace(" lb", "")
        s = s.replace(" bu", "")
        return float(s)
    except Exception:
        return None


def safe_moisture(value: Any) -> Optional[float]:
    # Raven comments may express moisture as a percentage, e.g. "16.4%".
    # Remove only a trailing percent sign; arbitrary comment text is not moisture.
    if isinstance(value, str):
        value = value.strip()
        if value.endswith("%"):
            value = value[:-1].strip()
    moisture = safe_decimal(value)
    if moisture is None or not math.isfinite(moisture) or moisture <= 0:
        return None
    return moisture


def safe_date(value: Any) -> Optional[datetime.date]:
    if value in (None, "", "null"):
        return None

    text = str(value).strip()
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M",
        "%m/%d/%Y",
    ):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def parse_raven_load_timestamp(value: Any) -> Optional[datetime]:
    """Read the per-load clock time supplied by the cart."""
    text = str(value or "").strip()
    # A date by itself provides no evidence that the load occurred at midnight.
    if ":" not in text:
        return None
    parsed = parse_slingshot_timestamp(text)
    if parsed is not None:
        return parsed.replace(tzinfo=None)
    for fmt in ("%m/%d/%Y %H:%M:%S.%f", "%m/%d/%Y %H:%M:%S",
                "%m/%d/%Y %H:%M", "%m/%d/%Y %I:%M:%S %p",
                "%m/%d/%Y %I:%M %p"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def normalize_crop_name(crop_name: Optional[str]) -> str:
    if not crop_name:
        return "Unknown"

    value = crop_name.strip()
    lookup = {
        "soybean": "Soybeans",
        "soybeans": "Soybeans",
        "b": "Soybeans",
        "sb": "Soybeans",
        "hmc": "High Moisture Corn",
        "high moisture corn": "High Moisture Corn",
        "high-moisture corn": "High Moisture Corn",
        "corn": "Corn",
        "maize": "Corn",
        "milo": "Milo",
        "grain sorghum": "Milo",
    }
    return lookup.get(value.lower(), value)


def normalize_cart_code(cart_code: Any) -> Optional[str]:
    if cart_code in (None, "", "null"):
        return None
    return str(cart_code).strip()


def normalize_destination(dest: Any) -> Optional[str]:
    if dest in (None, "", "null"):
        return None
    return str(dest).strip()


def normalize_storage_lookup(value: Any) -> str:
    if value in (None, "", "null"):
        return ""
    return re.sub(r"[^a-z0-9]", "", str(value).strip().lower())


def destination_to_bin_code(destination_code: Optional[str]) -> Optional[str]:
    if not destination_code:
        return None

    text = str(destination_code).strip()
    compact = normalize_storage_lookup(text)

    bin_match = re.search(r"\bbin\s*-?\s*(\d+)\b", text, flags=re.IGNORECASE)
    if bin_match:
        return f"Bin{int(bin_match.group(1))}"

    if compact.isdigit():
        return f"Bin{int(compact)}"

    aliases = {
        "hmcbeef": "HMC Beef",
        "feedmill": "ANF",
        "feedmillbins": "ANF",
        "feedmillbin": "ANF",
        "beeffeedlot": "ANB",
        "beefmill": "ANB",
    }
    return aliases.get(compact, text)


def normalize_variety(variety: Any) -> Optional[str]:
    if variety in (None, "", "null"):
        return None
    text = str(variety).strip()
    return text if text else None


def parse_slingshot_timestamp(value: Any) -> Optional[datetime]:
    if value in (None, "", "null"):
        return None

    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"

    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def get_summary_timestamp(item: Dict[str, Any]) -> datetime:
    for key in ("UpdateDate", "updateDate", "updatedate", "CreateDate", "createDate", "createdate"):
        parsed = parse_slingshot_timestamp(item.get(key))
        if parsed:
            return parsed
    return datetime.min.replace(tzinfo=timezone.utc)


def get_summary_file_id(item: Dict[str, Any]) -> Optional[int]:
    file_id_raw = item.get("ID") or item.get("Id") or item.get("id")
    if not file_id_raw:
        return None
    return int(file_id_raw)


def get_summary_file_name(item: Dict[str, Any]) -> str:
    file_id = item.get("ID") or item.get("Id") or item.get("id")
    return item.get("Name") or item.get("name") or f"GRC_{file_id}.grc"


def get_or_create_grower(conn, grower_name: str) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT Grower_ID FROM Grower WHERE Grower_Name = %s",
            (grower_name,)
        )
        row = cur.fetchone()
        if row:
            return row["Grower_ID"]

        cur.execute(
            "INSERT INTO Grower (Grower_Name) VALUES (%s)",
            (grower_name,)
        )
        return cur.lastrowid


def get_or_create_department(conn, dpt_name: str, grower_id: int) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT Dpt_ID
            FROM Department
            WHERE Dpt_Name = %s
              AND Grower_ID = %s
            """,
            (dpt_name, grower_id)
        )
        row = cur.fetchone()
        if row:
            return row["Dpt_ID"]

        cur.execute(
            """
            INSERT INTO Department (Dpt_Name, Contact, Manager, Grower_ID)
            VALUES (%s, %s, %s, %s)
            """,
            (dpt_name, "Unknown", "Unknown", grower_id)
        )
        return cur.lastrowid


def get_or_create_field(conn, field_name: str, crop_year: int, dpt_id: int) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT Field_ID
            FROM Field
            WHERE Field_Name = %s
              AND Crop_Year = %s
              AND Dpt_ID = %s
            """,
            (field_name, crop_year, dpt_id)
        )
        row = cur.fetchone()
        if row:
            return row["Field_ID"]

        cur.execute(
            """
            INSERT INTO Field (Field_Name, Crop_Year, Dpt_ID)
            VALUES (%s, %s, %s)
            """,
            (field_name, crop_year, dpt_id)
        )
        return cur.lastrowid


def get_or_create_crop(conn, crop_name: str) -> int:
    crop_name = normalize_crop_name(crop_name)

    with conn.cursor() as cur:
        # Prefer the retained crop codes; accept legacy names/codes without
        # modifying any existing crop or historical load records.
        aliases = {
            "Soybeans": ("B", ("B", "SB"), ("soybean", "soybeans")),
            "High Moisture Corn": (
                "HMC", ("HMC",), ("hmc", "high moisture corn", "high-moisture corn")
            ),
        }
        if crop_name in aliases:
            preferred_code, codes, names = aliases[crop_name]
            code_slots = ", ".join(["%s"] * len(codes))
            name_slots = ", ".join(["%s"] * len(names))
            cur.execute(
                f"""SELECT Crop_ID FROM Crop
                    WHERE UPPER(TRIM(Crop_Code)) IN ({code_slots})
                       OR LOWER(TRIM(Crop_Name)) IN ({name_slots})
                    ORDER BY CASE WHEN UPPER(TRIM(Crop_Code)) = %s THEN 0 ELSE 1 END,
                             Crop_ID
                    LIMIT 1""",
                (*codes, *names, preferred_code),
            )
        else:
            cur.execute(
                "SELECT Crop_ID FROM Crop WHERE Crop_Name = %s",
                (crop_name,)
            )
        row = cur.fetchone()
        if row:
            return row["Crop_ID"]

        defaults = {
            "Corn": ("C", 56.00, 15.50),
            "Soybeans": ("B", 60.00, 13.00),
            "High Moisture Corn": ("HMC", 56.00, 15.50),
            "Milo": ("M", 56.00, 14.00),
            "Unknown": ("UNK", 60.00, 13.00),
        }
        crop_code, weight_per_bushel, base_mc = defaults.get(
            crop_name, ("UNK", 60.00, 13.00)
        )

        cur.execute(
            """
            INSERT INTO Crop (Crop_Code, Crop_Name, Weight_PerBushel, Base_MC)
            VALUES (%s, %s, %s, %s)
            """,
            (crop_code, crop_name, weight_per_bushel, base_mc)
        )
        return cur.lastrowid


def get_or_create_cart(conn, cart_code: str, grower_id: int, load_cell=None, harvest_date=None) -> int:
    cell = str(load_cell).strip() if load_cell is not None else ""
    if cell.lower() in ("null", "none"):
        cell = ""
    if len(cell) > 100:
        raise ValueError("Load Cell exceeds the 100-character limit.")
    with conn.cursor() as cur:
        cur.execute("SELECT Cart_ID FROM Cart WHERE Cart_Code = %s AND Grower_ID = %s",
                    (cart_code, grower_id))
        row = cur.fetchone()
        if row:
            cart_id = row["Cart_ID"]
        else:
            cur.execute("INSERT INTO Cart (Cart_Code, Cart_Name, Grower_ID) VALUES (%s, %s, %s)",
                        (cart_code, f"Cart {cart_code}", grower_id))
            cart_id = cur.lastrowid
        if cell:
            cur.execute("""UPDATE Cart SET Load_Cell=%s, Load_Cell_Date=%s
                WHERE Cart_ID=%s AND Grower_ID=%s
                  AND (Load_Cell_Date IS NULL OR (%s IS NOT NULL AND Load_Cell_Date <= %s))""",
                (cell, harvest_date, cart_id, grower_id, harvest_date, harvest_date))
        return cart_id


def get_or_create_vehicle(conn, truck_value, grower_id, load_cell=None, harvest_date=None):
    """Register Raven truck codes without overwriting manually edited vehicles."""
    code = str(truck_value).strip() if truck_value is not None else ""
    if not code or code.lower() in ("null", "none"):
        return None
    if len(code) > 120:
        raise ValueError("Truck value exceeds the 120-character Vehicle Code limit.")
    with conn.cursor() as cur:
        cur.execute("SELECT Vehicle_ID FROM Vehicles WHERE Grower_ID=%s AND Vehicle_Code=%s",
                    (grower_id, code))
        row = cur.fetchone()
        if row:
            vehicle_id = row["Vehicle_ID"]
        else:
            cur.execute("""INSERT INTO Vehicles (Grower_ID, Vehicle_Code, Vehicle_Name)
                       VALUES (%s, %s, %s)
                       ON DUPLICATE KEY UPDATE Vehicle_ID=LAST_INSERT_ID(Vehicle_ID)""",
                        (grower_id, code, code))
            vehicle_id = cur.lastrowid
        return vehicle_id


def find_storage_location(conn, destination_code: Optional[str], grower_id: int) -> Optional[int]:
    destination_code = normalize_destination(destination_code)
    if not destination_code or destination_code.lower() in ("none", "null"):
        return None

    lookup_code = destination_to_bin_code(destination_code)

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT StorLoc_ID
            FROM Storage_Location
            WHERE Bin_Code = %s AND Grower_ID = %s
            """,
            (lookup_code, grower_id)
        )
        row = cur.fetchone()
        if row:
            return row["StorLoc_ID"]

        cur.execute(
            """
            SELECT StorLoc_ID, Bin_Code, Bin_Name
            FROM Storage_Location WHERE Grower_ID = %s
            """, (grower_id,)
        )
        destination_key = normalize_storage_lookup(lookup_code)
        for row in cur.fetchall():
            if destination_key in {
                normalize_storage_lookup(row["Bin_Code"]),
                normalize_storage_lookup(row["Bin_Name"]),
            }:
                return row["StorLoc_ID"]

        if not destination_key:
            return None
        if len(lookup_code) > 32 or len(destination_code) > 120:
            raise ValueError("Destination is too long for storage code/name; review it in Storage Setup.")
        cur.execute(
            """INSERT INTO Storage_Location
               (Bin_Code, Bin_Name, Bin_Capacity, Grower_ID)
               VALUES (%s, %s, %s, %s)""",
            (lookup_code, destination_code, 0, grower_id),
        )
        return cur.lastrowid


def normalize_field_name(name):
    if not name:
        return ""
    name = str(name).strip().upper()
    name = name.replace(".", "-")
    name = name.replace(" ", "")
    return name


def build_external_load_key(
    harvest_date,
    cart_code: str,
    field_name: str,
    crop_name: str,
    load_num: str,
) -> str:
    date_key = harvest_date.isoformat() if harvest_date else "no-date"
    return "|".join([
        date_key,
        (cart_code or "").strip().upper(),
        normalize_field_name(field_name),
        normalize_crop_name(crop_name).upper(),
        str(load_num).strip(),
    ])


def insert_harvest_load(
    conn,
    header: Dict[str, Any],
    load_row: Dict[str, Any],
    source_file_id: int,
    source_file_name: str,
    row_num: int,
    filter_year: Optional[int] = None,
    from_date: Optional[datetime.date] = None,
) -> str:
    grower_name = (header.get("grower") or "").strip()
    farm_name = (header.get("farm") or "").strip()
    field_name = normalize_field_name(header.get("field"))
    crop_name = normalize_crop_name(header.get("crop"))
    header_crop_year = header.get("year")
    job_number = header.get("job_number")

    cart_code = normalize_cart_code(load_row.get("cart_id"))

    if not cart_code:
        bridge_id = header.get("bridge_id")
        if bridge_id:
            parts = str(bridge_id).strip().split(":")
            if len(parts) >= 2:
                cart_code = f"{parts[-2]}:{parts[-1]}"
            else:
                cart_code = str(bridge_id).strip()

    destination_code = normalize_destination(load_row.get("dest"))

    load_date = load_row.get("date")
    raven_load_at = parse_raven_load_timestamp(load_date)
    harvest_date = raven_load_at.date() if raven_load_at else safe_date(load_date)
    mc = safe_moisture(load_row.get("comment"))
    if mc is None:
        mc = safe_moisture(load_row.get("moisture"))
    gross_weight = safe_decimal(load_row.get("weight"))
    test_weight = safe_decimal(load_row.get("test_weight"))
    wet_bushels = safe_decimal(load_row.get("wet"))
    dry_bushels = safe_decimal(load_row.get("dry"))
    bushels = dry_bushels if dry_bushels is not None else wet_bushels

    truck_id = None if load_row.get("truck") in (None, "", "null") else str(load_row.get("truck")).strip()
    variety = normalize_variety(load_row.get("variety"))
    load_cell = None if load_row.get("load_cell") in (None, "", "null") else str(load_row.get("load_cell")).strip()

    load_num = load_row.get("load_num")
    if load_num in (None, "", "null"):
        load_num = str(row_num)
    else:
        load_num = str(load_num).strip()

    if harvest_date:
        crop_year = harvest_date.year
    elif header_crop_year:
        crop_year = int(header_crop_year)
    else:
        return "SKIPPED: missing year and load date"

    if filter_year is not None and crop_year != filter_year:
        return f"SKIPPED: outside requested year {filter_year}"
    if from_date is not None:
        if harvest_date is None:
            return f"SKIPPED: missing load date for from-date {from_date.isoformat()}"
        if harvest_date < from_date:
            return f"SKIPPED: before requested date {from_date.isoformat()}"

    if not grower_name:
        return "SKIPPED: missing grower"
    if not farm_name:
        return "SKIPPED: missing farm/department"
    if not field_name:
        return "SKIPPED: missing field"
    if not crop_name:
        return "SKIPPED: missing crop"
    if not cart_code:
        return "SKIPPED: missing cart code"

    grower_id = get_or_create_grower(conn, grower_name)
    dpt_id = get_or_create_department(conn, farm_name, grower_id)
    field_id = get_or_create_field(conn, field_name, crop_year, dpt_id)
    crop_id = get_or_create_crop(conn, crop_name)
    # These legacy identifiers were explicitly removed from Cart setup.
    removed_cart_codes = {"05A", "186A", "214A", "460A", "461A", "A05", "55:88", "58:95"}
    cart_id = None if cart_code.upper() in removed_cart_codes else get_or_create_cart(conn, cart_code, grower_id, load_cell, harvest_date)
    get_or_create_vehicle(conn, truck_id, grower_id)
    storloc_id = find_storage_location(conn, destination_code, grower_id)

    external_load_key = build_external_load_key(
        harvest_date=harvest_date,
        cart_code=cart_code,
        field_name=field_name,
        crop_name=crop_name,
        load_num=load_num,
    )

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM Harvest
            WHERE External_Load_Key = %s
               OR (
                    Harvest_Date <=> %s
                AND Cart_ID = %s
                AND Field_ID = %s
                AND Crop_ID = %s
                AND Load_Num = %s
               )
            ORDER BY
                CASE WHEN External_Load_Key = %s THEN 0 ELSE 1 END,
                CASE WHEN MC IS NOT NULL THEN 0 ELSE 1 END,
                Harvest_ID
            LIMIT 1 FOR UPDATE
            """,
            (
                external_load_key,
                harvest_date,
                cart_id,
                field_id,
                crop_id,
                load_num,
                external_load_key,
            )
        )
        existing = cur.fetchone()

        values = (
            cart_id,
            field_id,
            crop_id,
            dpt_id,
            storloc_id,
            load_num,
            harvest_date,
            mc,
            gross_weight,
            None,
            bushels,
            wet_bushels,
            dry_bushels,
            job_number,
            None,
            truck_id,
            destination_code,
            test_weight,
            variety,
            load_cell,
            source_file_name,
            source_file_id,
            external_load_key,
            raven_load_at,
        )

        names = ('Cart_ID', 'Field_ID', 'Crop_ID', 'Dpt_ID', 'StorLoc_ID',
                 'Load_Num', 'Harvest_Date', 'MC', 'Gross_Weight', 'Tare_Weight',
                 'Bushels', 'WetBushels', 'DryBushels', 'JobNumber', 'Note',
                 'Truck_ID', 'Destination', 'Test_Weight', 'Variety', 'Load_Cell',
                 'Source_File_Name', 'Source_File_ID', 'External_Load_Key', 'Raven_Load_At')
        source = dict(zip(names, values))
        if existing:
            _, overrides = read_state(cur, existing['Harvest_ID'])
            effective = merge_source(source, existing, overrides)
            if overrides.intersection({'MC', 'Crop_ID'}):
                cur.execute('SELECT Weight_PerBushel, Base_MC FROM Crop WHERE Crop_ID=%s',
                            (effective['Crop_ID'],))
                crop = cur.fetchone()
                # Match the existing non-null import policy for recorded weights.
                weights = dict(effective)
                for name in ('Gross_Weight', 'Tare_Weight'):
                    if weights[name] is None:
                        weights[name] = existing[name]
                effective['Bushels'] = corrected_bushels(
                    weights, crop['Weight_PerBushel'], crop['Base_MC'])
            values = tuple(effective[name] for name in names)
            cur.execute(
                """
                UPDATE Harvest
                SET
                    Cart_ID = %s,
                    Field_ID = %s,
                    Crop_ID = %s,
                    Dpt_ID = %s,
                    StorLoc_ID = %s,
                    Load_Num = %s,
                    Harvest_Date = %s,
                    MC = %s,
                    Gross_Weight = COALESCE(%s, Gross_Weight),
                    Tare_Weight = COALESCE(%s, Tare_Weight),
                    Bushels = COALESCE(%s, Bushels),
                    WetBushels = COALESCE(%s, WetBushels),
                    DryBushels = COALESCE(%s, DryBushels),
                    JobNumber = %s,
                    Note = COALESCE(%s, Note),
                    Truck_ID = %s,
                    Destination = COALESCE(%s, Destination),
                    Test_Weight = COALESCE(%s, Test_Weight),
                    Variety = COALESCE(%s, Variety),
                    Load_Cell = COALESCE(%s, Load_Cell),
                    Source_File_Name = %s,
                    Source_File_ID = %s,
                    External_Load_Key = %s,
                    Raven_Load_At = COALESCE(%s, Raven_Load_At),
                    Updated_At = CURRENT_TIMESTAMP
                WHERE Harvest_ID = %s
                """,
                values + (existing["Harvest_ID"],)
            )
            save_source(cur, existing['Harvest_ID'], source, overrides)
            return "UPDATED"

        cur.execute(
            """
            INSERT INTO Harvest (
                Cart_ID,
                Field_ID,
                Crop_ID,
                Dpt_ID,
                StorLoc_ID,
                Load_Num,
                Harvest_Date,
                MC,
                Gross_Weight,
                Tare_Weight,
                Bushels,
                WetBushels,
                DryBushels,
                JobNumber,
                Note,
                Truck_ID,
                Destination,
                Test_Weight,
                Variety,
                Load_Cell,
                Source_File_Name,
                Source_File_ID,
                External_Load_Key,
                Raven_Load_At
            )
            VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s
            )
            """,
            values
        )
        save_source(cur, cur.lastrowid, source, set())

    return "IMPORTED"


def import_all_graincart_files(
    filter_year: Optional[int] = None,
    from_date: Optional[datetime.date] = None,
):
    client = SlingshotClient()
    conn = pymysql.connect(**DB_CONFIG)

    file_count = 0
    load_count = 0
    skipped_count = 0
    error_count = 0

    try:
        summary_items = list(client.iter_all_graincart_summaries(pagesize=25))
        summary_items.sort(key=lambda item: (get_summary_file_name(item), get_summary_timestamp(item)))

        for item in summary_items:
            file_id = get_summary_file_id(item)
            file_name = get_summary_file_name(item)

            if file_id is None:
                print("Skipping file with missing ID")
                skipped_count += 1
                continue

            try:
                parsed = client.get_parsed_graincart_file(file_id, file_name=file_name)
                header = parsed["header"]
                loads = parsed["loads"]

                if not loads:
                    print(f"{file_name} -> no loads found")
                    skipped_count += 1
                    continue

                imported_this_file = 0
                updated_this_file = 0
                skipped_this_file = 0

                for row_num, load_row in enumerate(loads, start=1):
                    status = insert_harvest_load(
                        conn=conn,
                        header=header,
                        load_row=load_row,
                        source_file_id=file_id,
                        source_file_name=file_name,
                        row_num=row_num,
                        filter_year=filter_year,
                        from_date=from_date,
                    )

                    if status == "IMPORTED":
                        imported_this_file += 1
                        load_count += 1
                    elif status == "UPDATED":
                        updated_this_file += 1
                    else:
                        skipped_this_file += 1
                        skipped_count += 1
                        print(f"  row {row_num}: {status}")

                conn.commit()
                file_count += 1
                print(
                    f"{file_name} -> loads found: {len(loads)} | "
                    f"imported={imported_this_file}, updated={updated_this_file}, skipped={skipped_this_file}"
                )

            except Exception as exc:
                conn.rollback()
                error_count += 1
                print(f"ERROR importing {file_name} (ID={file_id}): {exc}")

        print("\nDone.")
        print(f"Files processed: {file_count}")
        print(f"Loads imported: {load_count}")
        print(f"Loads skipped: {skipped_count}")
        print(f"Files errored: {error_count}")
        return error_count

    finally:
        conn.close()


def import_graincart_file_by_id(
    file_id: int,
    filter_year: Optional[int] = None,
    from_date: Optional[datetime.date] = None,
):
    client = SlingshotClient()
    conn = pymysql.connect(**DB_CONFIG)

    try:
        detail = client.get_graincart_detail(file_id)
        items = detail.get("GrainCart") or []
        summary_item = items[0] if items else {"ID": file_id}
        file_name = get_summary_file_name(summary_item)

        parsed = client.get_parsed_graincart_file(file_id, file_name=file_name)
        header = parsed["header"]
        loads = parsed["loads"]

        if not loads:
            print(f"{file_name} -> no loads found")
            return

        imported_this_file = 0
        updated_this_file = 0
        skipped_this_file = 0

        for row_num, load_row in enumerate(loads, start=1):
            status = insert_harvest_load(
                conn=conn,
                header=header,
                load_row=load_row,
                source_file_id=file_id,
                source_file_name=file_name,
                row_num=row_num,
                filter_year=filter_year,
                from_date=from_date,
            )

            if status == "IMPORTED":
                imported_this_file += 1
            elif status == "UPDATED":
                updated_this_file += 1
            else:
                skipped_this_file += 1
                print(f"  row {row_num}: {status}")

        conn.commit()
        print(
            f"{file_name} -> loads found: {len(loads)} | "
            f"imported={imported_this_file}, updated={updated_this_file}, skipped={skipped_this_file}"
        )
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def import_graincart_files_by_ids(
    file_ids: Iterable[int],
    filter_year: Optional[int] = None,
    from_date: Optional[datetime.date] = None,
):
    unique_ids: List[int] = []
    seen = set()
    for file_id in file_ids:
        if file_id not in seen:
            unique_ids.append(file_id)
            seen.add(file_id)

    total = len(unique_ids)
    if total == 0:
        print("No file IDs provided.")
        return

    client = SlingshotClient()
    summary_items = []
    for file_id in unique_ids:
        detail = client.get_graincart_detail(file_id)
        items = detail.get("GrainCart") or []
        summary_items.append(items[0] if items else {"ID": file_id})

    summary_items.sort(key=lambda item: (get_summary_file_name(item), get_summary_timestamp(item)))

    print(f"Importing {total} specific Slingshot file(s)...")
    for index, item in enumerate(summary_items, start=1):
        file_id = get_summary_file_id(item)
        if file_id is None:
            print(f"[{index}/{total}] Skipping file with missing ID")
            continue
        print(f"[{index}/{total}] Importing file ID {file_id}")
        import_graincart_file_by_id(file_id, filter_year=filter_year, from_date=from_date)


def parse_file_id_tokens(tokens: List[str]) -> List[int]:
    file_ids: List[int] = []

    for token in tokens:
        raw = token.strip()
        if not raw:
            continue

        for part in raw.split(","):
            item = part.strip()
            if not item:
                continue

            if "-" in item:
                start_text, end_text = item.split("-", 1)
                start_id = int(start_text.strip())
                end_id = int(end_text.strip())
                if end_id < start_id:
                    raise ValueError(f"Invalid ID range: {item}")
                file_ids.extend(range(start_id, end_id + 1))
            else:
                file_ids.append(int(item))

    return file_ids


def parse_cli_args(argv: List[str]):
    parser = argparse.ArgumentParser(description="Import Raven Slingshot grain cart data into GMS.")
    parser.add_argument("file_ids", nargs="*", help="Optional Slingshot file IDs, comma lists, or ranges.")
    parser.add_argument("--year", type=int, dest="filter_year", help="Only import loads for this crop/load year.")
    parser.add_argument("--from-date", dest="from_date", help="Only import loads on or after this date, YYYY-MM-DD.")
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = parse_cli_args(sys.argv[1:])
    parsed_from_date = safe_date(args.from_date) if args.from_date else None
    if args.from_date and parsed_from_date is None:
        raise ValueError("--from-date must use YYYY-MM-DD or another supported date format.")

    if args.file_ids:
        import_graincart_files_by_ids(
            parse_file_id_tokens(args.file_ids),
            filter_year=args.filter_year,
            from_date=parsed_from_date,
        )
    else:
        import_all_graincart_files(
            filter_year=args.filter_year,
            from_date=parsed_from_date,
        )
