"""
ENTSO-E File Library (FMS) extractor
  - Unavailability of Production and Generation Units (15.1.A/B/C/D, r3.1), monthly files for one year
  - ProductionAndGenerationUnits_r3.1 (installed capacity master data)

Credentials: .env next to this script with
    ENTSOE_USERNAME=...
    ENTSOE_PASSWORD=...
"""

import io
import os
import re
import sys
import time
import zipfile
import pandas as pd
import requests
from dotenv import load_dotenv


# =========================================================
# 0. SETTINGS 
# =========================================================
YEAR = 2028
FILE_TYPE = "csv"          # "csv" or "parquet"
EXPECTED_MONTHS = 12

COMBINE_MONTHS = True      # True = combine all months
                           # False = save individual monthly files
SAVE_LISTING_DEBUG = False

OUTAGE_DATA_ITEM = "UnavailabilityOfProductionAndGenerationUnits_15.1.A_B_C_D"
CAPACITY_DATA_ITEM = "ProductionAndGenerationUnits"
# Versions are tried newest first, because ENTSO-E has been replacing _r3 with _r3.1 / _r3.2
VERSION_SUFFIXES = ["_r3.2", "_r3.1", "_r3"]


# =========================================================
# 1. DERIVED CONFIG + CREDENTIALS
# =========================================================

FILE_TYPE = FILE_TYPE.lower().strip()
if FILE_TYPE not in ("csv", "parquet"):
    raise ValueError("FILE_TYPE must be 'csv' or 'parquet'.")

YEAR_STR = str(YEAR)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_FOLDER = os.path.join(BASE_DIR, f"ENTSOE_{YEAR_STR}_Data")
# OUTPUT_FOLDER = r"C:\Stattr_Works\ENTSOE_Availability\UnavailabilityOfProductionAndGenerationUnits_15.1.A_B_C_D_r3"
os.makedirs(OUTPUT_FOLDER, exist_ok=True)

load_dotenv(os.path.join(BASE_DIR, ".env"))
USERNAME = os.getenv("ENTSOE_USERNAME")
PASSWORD = os.getenv("ENTSOE_PASSWORD")
if not USERNAME or not PASSWORD:
    raise ValueError("ENTSOE_USERNAME / ENTSOE_PASSWORD missing in .env")

TOKEN_URL = "https://keycloak.tp.entsoe.eu/realms/tp/protocol/openid-connect/token"
FMS_URL = "https://fms.tp.entsoe.eu"


# =========================================================
# 2. AUTH (token is short-lived, so it is refreshed automatically)
# =========================================================

session = requests.Session()
_token = {"value": None, "obtained": 0.0}
TOKEN_MAX_AGE = 240  # seconds; Keycloak tokens often live ~5 min


def get_token(force=False):
    if force or not _token["value"] or time.time() - _token["obtained"] > TOKEN_MAX_AGE:
        r = requests.post(
            TOKEN_URL,
            data={
                "client_id": "tp-fms-public",
                "grant_type": "password",
                "username": USERNAME,
                "password": PASSWORD,
            },
            timeout=60,
        )
        r.raise_for_status()
        _token["value"] = r.json()["access_token"]
        _token["obtained"] = time.time()
    return _token["value"]


def fms_post(endpoint, payload, timeout=60, retries=4):
    """POST to FMS with token refresh on 401 and backoff on transient errors."""
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            r = session.post(
                f"{FMS_URL}/{endpoint}",
                headers={
                    "Authorization": f"Bearer {get_token()}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=timeout,
            )
            if r.status_code == 401:
                get_token(force=True)
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 ** attempt)
                continue
            r.raise_for_status()
            return r
        except (requests.ConnectionError, requests.Timeout) as exc:
            last_exc = exc
            time.sleep(2 ** attempt)
    raise RuntimeError(f"FMS request to {endpoint} failed after {retries} attempts") from last_exc


# =========================================================
# 3. LISTING
# =========================================================

def list_folder(path, page_size=100):
    items, page = [], 0
    while True:
        r = fms_post(
            "listFolder",
            {
                "path": path,
                "sorterList": [],
                "pageInfo": {"pageIndex": page, "pageSize": page_size},
            },
        )
        data = r.json()
        batch = data["contentItemList"]
        items.extend(batch)
        total = data["pageInfo"]["total"]
        print(f"  page {page}: {len(batch)} items ({len(items)}/{total})")
        if len(items) >= total or not batch:
            return items
        page += 1


def resolve_folder(data_item):
    """Return (folder_path, items) for the newest existing version of a data item."""
    for suffix in VERSION_SUFFIXES:
        path = f"/TP_export/{data_item}{suffix}/"
        try:
            print(f"Trying {path}")
            return path, list_folder(path)
        except requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else "?"
            print(f"  not available ({code})")
    raise RuntimeError(f"No folder found for {data_item} in versions {VERSION_SUFFIXES}")


def is_file(item):
    return str(item.get("type", "")).lower() not in ("folder", "dir", "directory")


# =========================================================
# 4. DOWNLOAD + PARSE
# =========================================================

def read_table(raw, name):
    lower = name.lower()
    if lower.endswith((".parquet", ".parq")):
        return pd.read_parquet(io.BytesIO(raw))

    text = raw.decode("utf-8-sig", errors="replace")
    first = text.splitlines()[0] if text else ""
    # File Library extracts are tab-delimited .csv files, detect anyway
    delim = max([("\t", first.count("\t")), (";", first.count(";")), (",", first.count(","))],
                key=lambda x: x[1])[0]
    df = pd.read_csv(io.StringIO(text), sep=delim, low_memory=False)
    df.columns = [c.strip() for c in df.columns]
    return df


def download_file(folder, filename):
    r = fms_post(
        "downloadFileContent",
        {
            "folder": folder,
            "filename": filename,
            "downloadAsZip": True,
            "topLevelFolder": "TP_export",
        },
        timeout=600,
    )
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        members = [n for n in z.namelist() if n.lower().endswith((".csv", ".parquet", ".parq"))]
        if not members:
            raise ValueError(f"No csv/parquet inside ZIP for {filename}: {z.namelist()}")
        member = members[0]
        raw = z.read(member)
    return read_table(raw, member)


def save(df, path):
    if FILE_TYPE == "csv":
        df.to_csv(path, index=False)
    else:
        df.to_parquet(path, index=False)
    print(f"Saved: {path}")

# =========================================================
# 5. OUTAGES
# =========================================================

print("\n" + "=" * 70 + "\nOUTAGE FILE LIST\n" + "=" * 70)

outage_folder, outage_items = resolve_folder(OUTAGE_DATA_ITEM)

if SAVE_LISTING_DEBUG:
    pd.DataFrame(outage_items).to_csv(
        os.path.join(OUTPUT_FOLDER, "outage_listing_debug.csv"),
        index=False
    )

# Naming convention: YYYY_MM_<DataItem>
month_pattern = re.compile(rf"^{YEAR_STR}_(\d{{2}})_")

outage_files = sorted(
    (i for i in outage_items
     if is_file(i) and month_pattern.match(i["name"])),
    key=lambda i: i["name"],
)

print(f"\n{YEAR_STR} files found: {len(outage_files)}")

for i in outage_files:
    print(f"  {i['name']} [{i.get('type')}]")

# Validate expected number of monthly files
if len(outage_files) != EXPECTED_MONTHS:
    years = sorted({
        m.group(1)
        for i in outage_items
        if (m := re.match(r"^(\d{4})_", i["name"]))
    })

    print("\nDIAGNOSTICS")
    print(f"  folder        : {outage_folder}")
    print(f"  item types    : {sorted({str(i.get('type')) for i in outage_items})}")
    print(f"  years present : {years}")

    sys.exit(
        f"\nExpected {EXPECTED_MONTHS} monthly files for {YEAR_STR}, "
        f"found {len(outage_files)}."
    )


# ---------------------------------------------------------
# DOWNLOAD MONTHLY FILES
# ---------------------------------------------------------

print("\n" + "=" * 70 + f"\nDOWNLOADING {YEAR_STR} OUTAGES\n" + "=" * 70)

frames = []

for n, item in enumerate(outage_files, 1):

    filename = item["name"]

    # Extract month from filename
    month = month_pattern.match(filename).group(1)

    print(f"\n[{n}/{len(outage_files)}] {filename}")

    df = download_file(outage_folder, filename)

    print(f"  rows: {len(df):,}")

    if COMBINE_MONTHS:
        # Store monthly data for combining later
        frames.append(df)

    else:
        # Save each month separately
        monthly_path = os.path.join(
            OUTPUT_FOLDER,
            f"ENTSOE_{YEAR_STR}_{month}_Outages_15.1_ABCD.{FILE_TYPE}"
        )

        save(df, monthly_path)


# ---------------------------------------------------------
# COMBINE MONTHLY FILES (OPTIONAL)
# ---------------------------------------------------------

if COMBINE_MONTHS:

    print("\nCombining monthly outage files...")

    outage_df = pd.concat(frames, ignore_index=True)

    print(f"\nTotal {YEAR_STR} outage rows: {len(outage_df):,}")

    outage_path = os.path.join(
        OUTPUT_FOLDER,
        f"ENTSOE_{YEAR_STR}_Outages_15.1_ABCD.{FILE_TYPE}"
    )

    save(outage_df, outage_path)

else:

    print("\nMonthly outage files saved individually.")

    print(f"Total monthly files downloaded: {len(outage_files)}")

# =========================================================
# 6. INSTALLED CAPACITY (full extract, no date in filename)
# =========================================================

print("\n" + "=" * 70 + "\nINSTALLED CAPACITY\n" + "=" * 70)
capacity_folder, capacity_items = resolve_folder(CAPACITY_DATA_ITEM)

capacity_candidates = [i for i in capacity_items if is_file(i)]
if not capacity_candidates:
    sys.exit(f"No files found in {capacity_folder}")
# Prefer a .csv; otherwise take the first file
capacity_item = next((i for i in capacity_candidates if i["name"].lower().endswith(".csv")),
                     capacity_candidates[0])
print(f"Downloading: {capacity_item['name']}")

capacity_df = download_file(capacity_folder, capacity_item["name"])
print(f"Rows: {len(capacity_df):,}")

version = capacity_folder.rstrip("/").rsplit("_", 1)[-1]
capacity_path = os.path.join(OUTPUT_FOLDER, f"ProductionAndGenerationUnits_{version}.{FILE_TYPE}")
save(capacity_df, capacity_path)

print(f"\nDone. Output folder: {OUTPUT_FOLDER}")