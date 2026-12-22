#######################################################################
# Script Name   : standardize_vendors.py
# Objective     : Clean messy supplier names on raw invoices with regular
#                 expressions, match them to the approved master vendor list
#                 with rapidfuzz, load high-confidence matches (score >= 85)
#                 into PostgreSQL and send the rest to a manual review CSV.
# Created By    : Nikhilesh
# Created Date  : 22-12-26
# Modified Date : NIL
# Modified By   : NIL
#
# Comments (inputs we need to pass):
#   1. config/settings.ini  - [database] host, port, dbname, user, password
#                             [paths]    master_vendors_csv, raw_invoices_csv,
#                                        sql_init_file, manual_review_csv, log_file
#                             [matching] auto_match_threshold
#   2. sql/create_vendor_match_tables.sql - creates the destination table
#   3. data/incoming/master_vendors.csv and raw_vendor_invoices.csv
#   No command-line arguments are needed. Run with:
#   python src/standardize_vendors.py
#######################################################################

# Pseudocode:
#
#   Step 1 : Read settings.ini, create the folders and start logging.
#   Step 2 : Connect to PostgreSQL and create the destination table.
#   Step 3 : Clean every vendor name with the regex normalizer.
#   Step 4 : Match each invoice to the master list (EXACT, else FUZZY score).
#   Step 5 : Score >= threshold goes to the database list, the rest to review.
#   Step 6 : Reload the database table in one transaction, export the review CSV.
#   Step 7 : Log the summary counts. Exit 0 on success, 1 on failure.


# =====================================================================
# IMPORTS
# =====================================================================
import configparser  # reads the settings.ini file
import logging  # writes log messages instead of print()
import re  # regular expressions for the name cleaning
import sys  # gives access to stdout and to sys.exit()
from datetime import datetime  # log file name and start message
from pathlib import Path  # builds file paths that work on any operating system

import pandas as pd  # reads the CSV files, writes the review CSV, loads the database
from rapidfuzz import fuzz, process  # approximate string matching
from sqlalchemy import Engine, create_engine, text  # database connection and SQL


# =====================================================================
# PROJECT PATHS AND CONSTANTS
# =====================================================================
# The project folder: this file is in src/, so one level up is the project root
PROJECT_ROOT = Path(__file__).resolve().parents[1]
# Location of the settings file, built from the project root
CONFIG_FILE = PROJECT_ROOT / "config" / "settings.ini"
# Name of the destination table
TABLE_NAME = "stg_standardized_vendor_invoices"
# SQL that empties the destination table before a new load
TRUNCATE_SQL = text(f"TRUNCATE TABLE {TABLE_NAME}")

# Abbreviations expanded before matching: (word-boundary pattern, replacement)
ABBREVIATIONS = [
    (re.compile(r"\bpharma\b"), "pharmaceuticals"),
    (re.compile(r"\bres\b"), "research"),
]
# Legal entity words removed before matching (\b stops partial hits such as "ag" in "diagnostics")
LEGAL_SUFFIX_PATTERN = re.compile(
    r"\b(pvt|private|ltd|limited|inc|incorporated|llc|llp|corp|corporation|ag|gmbh)\b"
)
# Everything that is not a letter, digit or whitespace is noise
NOISE_PATTERN = re.compile(r"[^a-z0-9\s]")
# Two or more whitespace characters in a row
WHITESPACE_PATTERN = re.compile(r"\s+")

# Column order of the rows loaded into the database
DB_COLUMNS = [
    "invoice_id", "raw_vendor_name", "matched_vendor_id", "matched_vendor_name",
    "similarity_score", "match_method", "invoice_amount_usd", "invoice_date",
]
# Column order of the manual review CSV
REVIEW_COLUMNS = [
    "invoice_id", "raw_vendor_name", "invoice_amount_usd", "invoice_date",
    "candidate_vendor_id", "candidate_vendor_name", "similarity_score",
    "match_method", "review_reason",
]


# =====================================================================
# PART A - STEP 1 : Configuration - reads every setting from config/settings.ini
# =====================================================================
def load_config() -> configparser.ConfigParser:
    """Read settings.ini and fail clearly if it is missing."""
    config = configparser.ConfigParser()  # empty settings holder
    # read() returns the list of files it managed to read; empty list = file missing
    if not config.read(CONFIG_FILE, encoding="utf-8"):
        raise FileNotFoundError(f"Config file not found: {CONFIG_FILE}")
    return config


# =====================================================================
# PART A - STEP 1 : Configuration - makes sure the logs/ and output/ folders exist
# =====================================================================
def create_directories(config: configparser.ConfigParser) -> None:
    """Create the folders that will receive the log file and the review CSV."""
    for key in ("log_file", "manual_review_csv"):
        # parent of the configured file = its folder; parents=True builds missing levels
        (PROJECT_ROOT / config["paths"][key]).parent.mkdir(parents=True, exist_ok=True)


# =====================================================================
# PART A - STEP 1 : Logging - builds the log file path: the folder from
#                   settings.ini + script name + today's date
# =====================================================================
def build_log_path(config: configparser.ConfigParser) -> Path:
    """Return e.g. logs/standardize_vendors_20261222.log."""
    log_dir = (PROJECT_ROOT / config["paths"]["log_file"]).parent  # the logs/ folder
    return log_dir / f"{Path(__file__).stem}_{datetime.now().strftime('%Y%m%d')}.log"


# =====================================================================
# PART A - STEP 1 : Logging - sends every log message to both the console
#                   and the log file
# =====================================================================
def setup_logging(log_file: Path) -> None:
    """Configure logging to stdout and to the log file."""
    logging.basicConfig(
        level=logging.INFO,  # show INFO, WARNING and ERROR messages
        format="%(asctime)s | %(levelname)s | %(message)s",  # required log layout (pipes)
        handlers=[
            logging.StreamHandler(sys.stdout),  # destination 1: the console
            logging.FileHandler(log_file, encoding="utf-8"),  # destination 2: the log file
        ],
    )


# =====================================================================
# PART A - STEP 2 : Schema Initialization - builds the connection URL,
#                   creates the SQLAlchemy engine and tests the connection
# =====================================================================
def create_db_engine(config: configparser.ConfigParser) -> Engine:
    """Build the engine and check that the database is reachable."""
    db = config["database"]  # the [database] section
    # Connection address: postgresql+driver://user:password@host:port/database
    url = (
        f"postgresql+psycopg2://{db['user']}:{db['password']}"
        f"@{db['host']}:{db['port']}/{db['dbname']}"
    )
    engine = create_engine(url)  # prepares the connection manager (no login yet)
    with engine.connect():  # real login: a wrong password or stopped server fails here
        logging.info("Connected to database: %s", db["dbname"])
    return engine


# =====================================================================
# PART A - STEP 2 : Schema Initialization - runs create_vendor_match_tables.sql
#                   inside a transaction so the table exists before loading
# =====================================================================
def init_schema(engine: Engine, sql_file_path: Path) -> None:
    """Create the destination table if it does not exist."""
    if not sql_file_path.exists():  # fail clearly if the SQL file is missing
        raise FileNotFoundError(f"SQL file not found: {sql_file_path}")
    sql_script = sql_file_path.read_text(encoding="utf-8")  # file -> one text string
    with engine.begin() as conn:  # transaction: all statements saved, or none
        conn.exec_driver_sql(sql_script)  # send the raw SQL to PostgreSQL
    logging.info("Successfully executed SQL script: %s", sql_file_path.name)


# =====================================================================
# PART B - STEP 3 : Regex Normalization - the pure cleaning function.
#                   Used for BOTH invoice names and master names so they
#                   are compared in the same clean form.
# =====================================================================
def normalize_vendor_name(text: str) -> str:
    """Return the cleaned, lowercase, noise-free version of a vendor name."""
    cleaned = str(text).lower().strip()  # 1. lowercase and trim the ends
    for pattern, replacement in ABBREVIATIONS:  # 2. expand pharma, res ...
        cleaned = pattern.sub(replacement, cleaned)
    cleaned = LEGAL_SUFFIX_PATTERN.sub("", cleaned)  # 3. remove Pvt, Ltd, Inc, AG, GmbH ...
    cleaned = NOISE_PATTERN.sub(" ", cleaned)  # 4. punctuation becomes a space
    return WHITESPACE_PATTERN.sub(" ", cleaned).strip()  # 5. collapse spaces and trim


# =====================================================================
# PART C - STEP 3 : Fuzzy Matching - reads master_vendors.csv and builds the
#                   lookup dictionary {cleaned name: (vendor_id, vendor_name)}
# =====================================================================
def build_master_lookup(master_csv: Path) -> dict[str, tuple[str, str]]:
    """Return the normalized master lookup."""
    if not master_csv.exists():  # fail clearly if the file is missing
        raise FileNotFoundError(f"Master vendor file not found: {master_csv}")
    master_df = pd.read_csv(master_csv, dtype=str)  # keep everything as text
    lookup: dict[str, tuple[str, str]] = {}  # the result
    for row in master_df.itertuples(index=False):  # one master vendor at a time
        key = normalize_vendor_name(row.vendor_name)  # cleaned name is the dictionary key
        if not key:  # a name that is empty after cleaning cannot be matched
            logging.warning("Skipped master vendor %s: name is empty after normalization", row.vendor_id)
            continue
        if key in lookup:  # two master names that clean to the same text
            logging.warning("Duplicate master name after normalization: %s (kept the first)", key)
            continue
        lookup[key] = (row.vendor_id.strip(), row.vendor_name.strip())
    logging.info("Master vendor lookup built: %d entit(ies)", len(lookup))
    return lookup


# =====================================================================
# PART C - STEP 4 : Fuzzy Matching - finds the best master vendor for one
#                   cleaned name. Returns (vendor_id, vendor_name, score, method),
#                   or None if there is nothing to compare with.
# =====================================================================
def match_vendor(clean_name: str, lookup: dict[str, tuple[str, str]]) -> tuple[str, str, float, str] | None:
    """Exact match first, then rapidfuzz token_sort_ratio."""
    if clean_name in lookup:  # identical after cleaning -> EXACT
        vendor_id, vendor_name = lookup[clean_name]
        return vendor_id, vendor_name, 100.0, "EXACT"
    # extractOne returns (best_key, score, index), or None when the choices are empty
    result = process.extractOne(clean_name, list(lookup.keys()), scorer=fuzz.token_sort_ratio)
    if result is None:  # always check before unpacking
        return None
    best_key, score, _index = result  # unpack the three values
    vendor_id, vendor_name = lookup[best_key]
    return vendor_id, vendor_name, round(float(score), 2), "FUZZY"


# =====================================================================
# PART C - STEP 3 : Fuzzy Matching - reads the raw invoices and converts the
#                   amount and date. Rows that cannot be converted are
#                   returned separately so they go to manual review.
# =====================================================================
def read_invoices(invoice_csv: Path) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Return (valid_invoices, unusable_invoices)."""
    if not invoice_csv.exists():  # fail clearly if the file is missing
        raise FileNotFoundError(f"Invoice file not found: {invoice_csv}")
    df = pd.read_csv(invoice_csv, dtype=str)  # keep everything as text first
    df["invoice_id"] = df["invoice_id"].str.strip()  # trim the id
    df["invoice_amount_usd"] = pd.to_numeric(df["invoice_amount_usd"], errors="coerce")  # bad -> NaN
    df["invoice_date"] = pd.to_datetime(df["invoice_date"], format="%Y-%m-%d", errors="coerce")  # bad -> NaT
    # A row is unusable if the id, name, amount or date is missing or invalid
    bad = (
        df["invoice_id"].isna() | df["invoice_id"].eq("")
        | df["raw_vendor_name"].isna() | df["raw_vendor_name"].str.strip().eq("")
        | df["invoice_amount_usd"].isna() | df["invoice_date"].isna()
    )
    valid = df[~bad].copy()
    valid["invoice_date"] = valid["invoice_date"].dt.date  # datetime -> plain date
    before = len(valid)
    valid = valid.drop_duplicates(subset=["invoice_id"], keep="first")  # invoice_id is the primary key
    if len(valid) < before:
        logging.warning("Removed %d duplicate invoice_id row(s)", before - len(valid))
    return valid.reset_index(drop=True), df[bad].copy()


# =====================================================================
# PART C - STEP 4 and 5 : Threshold Routing - matches every invoice and
#                         splits the results into auto-matched rows (database)
#                         and manual review rows (CSV)
# =====================================================================
def route_invoices(invoices: pd.DataFrame, lookup: dict[str, tuple[str, str]], threshold: float) -> tuple[list[dict], list[dict]]:
    """Return (auto_matched_rows, manual_review_rows)."""
    matched: list[dict] = []  # score >= threshold
    review: list[dict] = []  # score < threshold, or no candidate

    for row in invoices.itertuples(index=False):  # one invoice at a time
        clean_name = normalize_vendor_name(row.raw_vendor_name)  # same cleaning as the master
        result = match_vendor(clean_name, lookup) if clean_name else None  # empty name: no match
        base = {  # invoice details common to both outputs
            "invoice_id": row.invoice_id,
            "raw_vendor_name": row.raw_vendor_name,
            "invoice_amount_usd": float(row.invoice_amount_usd),
            "invoice_date": row.invoice_date,
        }
        if result is None:  # nothing to compare with
            review.append({**base, "candidate_vendor_id": None, "candidate_vendor_name": None,
                           "similarity_score": 0.0, "match_method": "REJECTED",
                           "review_reason": "NO_CANDIDATE"})
            continue
        vendor_id, vendor_name, score, method = result
        if score >= threshold:  # high confidence: automatic match
            matched.append({**base, "matched_vendor_id": vendor_id, "matched_vendor_name": vendor_name,
                            "similarity_score": score, "match_method": method})
        else:  # low confidence: a person must decide
            review.append({**base, "candidate_vendor_id": vendor_id, "candidate_vendor_name": vendor_name,
                           "similarity_score": score, "match_method": "REJECTED",
                           "review_reason": f"SCORE_BELOW_{threshold:g}"})
        logging.info("%s | '%s' -> %s | score %.2f | %s", row.invoice_id, row.raw_vendor_name,
                     vendor_name, score, method if score >= threshold else "REJECTED")
    return matched, review


# =====================================================================
# PART D - STEP 6 : Persistence - empties the destination table and inserts
#                   all auto-matched rows in ONE transaction, so a re-run
#                   gives the same result and a failure keeps the old data
# =====================================================================
def load_matches(engine: Engine, matched: list[dict]) -> int:
    """Truncate the table, append the rows and return how many were written."""
    df = pd.DataFrame(matched, columns=DB_COLUMNS)  # list of dictionaries -> table
    with engine.begin() as conn:  # transaction: commit on success, rollback on error
        conn.execute(TRUNCATE_SQL)  # step 1: remove the previous run
        if not df.empty:  # nothing to insert if no invoice matched
            df.to_sql(name=TABLE_NAME, con=conn, if_exists="append", index=False)  # step 2: insert
    return len(df)


# =====================================================================
# PART D - STEP 6 : Review Queue Export - writes the manual review rows to CSV
# =====================================================================
def export_review_queue(review_rows: list[dict], csv_path: Path) -> None:
    """Write the manual review CSV (header only when the queue is empty)."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)  # create output/ if it is missing
    pd.DataFrame(review_rows, columns=REVIEW_COLUMNS).to_csv(csv_path, index=False, encoding="utf-8")
    logging.info("Manual review queue written: %s (%d row(s))", csv_path.name, len(review_rows))


# =====================================================================
# PIPELINE : Runs the steps in order and logs the summary.
#            Returns True on success, False if the run had to stop.
# =====================================================================
def run_pipeline(engine: Engine, config: configparser.ConfigParser) -> bool:
    """Run the full vendor standardization."""
    threshold = config.getfloat("matching", "auto_match_threshold")  # 85.0, not hard-coded

    # PART A - STEP 2 : Schema Initialization
    logging.info("step_2: Creating the destination table started")
    init_schema(engine, PROJECT_ROOT / config["paths"]["sql_init_file"])
    logging.info("step_2: Destination table ready - completed successfully.")

    # PART B/C - STEP 3 : Normalization and reading the input files
    logging.info("step_3: Reading and normalizing vendor names started")
    lookup = build_master_lookup(PROJECT_ROOT / config["paths"]["master_vendors_csv"])
    if not lookup:  # no master list means nothing can be matched
        logging.error("Master vendor list is empty - nothing was loaded and the table was left unchanged")
        return False
    invoices, unusable = read_invoices(PROJECT_ROOT / config["paths"]["raw_invoices_csv"])
    if len(unusable):
        logging.warning("%d invoice row(s) have a missing or invalid id, name, amount or date", len(unusable))
    logging.info("step_3: Reading and normalizing completed successfully - %d invoice(s) read.", len(invoices) + len(unusable))

    # PART C - STEP 4 and 5 : Fuzzy Matching and Threshold Routing
    logging.info("step_4: Fuzzy matching (threshold %.1f) started", threshold)
    matched, review = route_invoices(invoices, lookup, threshold)
    for row in unusable.itertuples(index=False):  # unusable rows also need a person
        review.append({"invoice_id": row.invoice_id, "raw_vendor_name": row.raw_vendor_name,
                       "invoice_amount_usd": None if pd.isna(row.invoice_amount_usd) else row.invoice_amount_usd,
                       "invoice_date": None if pd.isna(row.invoice_date) else row.invoice_date.date(),
                       "candidate_vendor_id": None, "candidate_vendor_name": None,
                       "similarity_score": 0.0, "match_method": "REJECTED",
                       "review_reason": "INVALID_INVOICE_DATA"})
    logging.info("step_4: Fuzzy matching completed successfully.")

    # PART D - STEP 6 : Persistence and Review Queue Export
    logging.info("step_6: Loading %s and exporting the review queue started", TABLE_NAME)
    loaded = load_matches(engine, matched)
    export_review_queue(review, PROJECT_ROOT / config["paths"]["manual_review_csv"])
    logging.info("step_6: Loading and export completed successfully.")

    # PART D - STEP 7 : Operational summary
    exact = sum(1 for row in matched if row["match_method"] == "EXACT")
    fuzzy = sum(1 for row in matched if row["match_method"] == "FUZZY")
    logging.info(
        "Summary: %d invoice(s) processed, %d exact match(es), %d fuzzy automated match(es), "
        "%d routed to manual review (%d loaded into %s)",
        len(invoices) + len(unusable), exact, fuzzy, len(review), loaded, TABLE_NAME,
    )
    return True


# =====================================================================
# MAIN : Sets up configuration, logging and the database connection, runs
#        the pipeline and returns the exit code (0 = success, 1 = failure)
# =====================================================================
def main() -> int:
    # PART A - STEP 1 : Configuration & Logging
    config = load_config()
    create_directories(config)
    setup_logging(build_log_path(config))
    logging.info("standardize_vendors.py started at %s", datetime.now().strftime("%d/%m/%Y %H:%M:%S"))
    logging.info("step_1: Configuration loaded and logging initialised - completed successfully.")

    try:
        engine = create_db_engine(config)  # connect to PostgreSQL
        succeeded = run_pipeline(engine, config)  # run every step
    except Exception:
        logging.exception("Pipeline failed - see the error above")  # logs the full error
        return 1  # non-zero exit code tells the caller that the run failed
    if not succeeded:
        logging.error("Pipeline stopped before loading - see the messages above")
        return 1
    logging.info("Pipeline finished successfully.")
    return 0  # exit code 0 = success


# =====================================================================
# SCRIPT START : Runs main() only when this file is run directly and
#                passes its return value to the operating system as the
#                exit status
# =====================================================================
if __name__ == "__main__":
    sys.exit(main())
