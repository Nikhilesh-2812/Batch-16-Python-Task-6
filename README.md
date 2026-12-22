# Fuzzy Vendor Matching

Standardizes messy supplier names on invoices against an approved master vendor list.

- `normalize_vendor_name` cleans names with regular expressions (case, abbreviations,
  legal suffixes, punctuation, spaces) - the same cleaning for invoices and master names.
- An identical cleaned name is an `EXACT` match (100). Otherwise `rapidfuzz` `token_sort_ratio`
  finds the closest master vendor (`FUZZY`).
- Score >= `auto_match_threshold` (85.0) is loaded into `stg_standardized_vendor_invoices`;
  everything below goes to `output/manual_review_vendors.csv`.
- The table is emptied and reloaded in one transaction, so the script is safe to re-run.
  Exit code 0 on success, 1 on failure.

## Setup
1. Create the database and user (see `config/settings.example.ini`).
2. Copy `config/settings.example.ini` to `config/settings.ini` and fill in the real values.
3. `pip install -r requirements.txt`
4. `python src/standardize_vendors.py`
