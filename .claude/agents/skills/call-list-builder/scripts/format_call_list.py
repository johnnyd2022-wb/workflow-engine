#!/usr/bin/env python3
"""Turn raw venue research (CSV) into the standard call-list schema, sorted and deduped.

Input CSV (from web research) must have a name column ("Store Name" or "Bar Name"),
"Address", "Priority" (High/Medium/Low), "Suburb", and either "Phone" or "Phone Number".
"Source Note" is optional but strongly recommended for spot-checking.
UTF-8, with or without the byte-order mark Excel's "CSV UTF-8" adds. A file with a required
column missing, or in another encoding, is refused (exit 2) and nothing is written.

Output CSV matches the fixed 15-column call-list template used for every sheet this
skill publishes, sorted High -> Medium -> Low, then Suburb, then name, and deduped on
(name, address) case-insensitively.

Usage:
    python3 format_call_list.py raw.csv --region Auckland --type "Liquor Store" > out.csv
    python3 format_call_list.py raw_bars.csv --region Auckland --type "Bar/Restaurant" > out.csv

If the raw CSV has a per-row type column (e.g. "Store Type"), that value wins over
--type. --type is only the default for rows that don't specify one.

Prints a summary (row count, priority breakdown, blank-phone rows) to stderr so the
skill can quote it in its report without re-deriving it.
"""
import argparse
import csv
import sys

OUTPUT_HEADERS = [
    "Store Name", "Store Type", "Address", "Region", "Contact Name", "Phone",
    "Email", "Website", "Source", "Call Status", "Priority",
    "Date of Last Contact", "Next Follow-Up Date", "Converted (Y/N)", "Notes",
]

PRIORITY_RANK = {"High": 0, "Medium": 1, "Low": 2}

NAME_KEYS = ["Store Name", "Bar Name", "Name", "Venue Name"]
PHONE_KEYS = ["Phone", "Phone Number"]
TYPE_KEYS = ["Store Type", "Type"]


def first_present(row, keys):
    """The first of these columns that holds something, trimmed. Spaces alone are nothing."""
    for k in keys:
        if value := (row.get(k) or "").strip():
            return value
    return ""


def missing_columns(headers):
    """The required columns this file lacks, in the order the docstring lists them."""
    required = [NAME_KEYS, ["Address"], ["Priority"], ["Suburb"], PHONE_KEYS]
    return [" or ".join(names) for names in required if not set(names) & set(headers)]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("raw_csv")
    ap.add_argument("--region", required=True, help="Region value for every row, e.g. Auckland")
    ap.add_argument("--type", default="Liquor Store", help="Default Store Type when the raw CSV has none per-row")
    ap.add_argument("--source-default", default="Directory/List", help="Value for the Source column (lead-gen channel, not the research note)")
    args = ap.parse_args()

    # utf-8-sig drops a leading byte-order mark. Left on, it joins the first heading and every row looks nameless.
    try:
        with open(args.raw_csv, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f, restval="")
            if missing := missing_columns(reader.fieldnames or []):
                ap.error(f"{args.raw_csv} has no column for: {', '.join(missing)}. Found: {reader.fieldnames or 'nothing'}")
            all_rows = list(reader)
    except UnicodeDecodeError:
        ap.error(f"{args.raw_csv} is not UTF-8. Save it as UTF-8 CSV and try again.")
    raw_rows = [r for r in all_rows if first_present(r, NAME_KEYS)]

    seen = set()
    rows = []
    for r in raw_rows:
        name = first_present(r, NAME_KEYS)
        address = r.get("Address", "").strip()
        key = (name.lower(), address.lower())
        if key in seen:
            continue
        seen.add(key)
        rows.append(r)

    dupes = len(raw_rows) - len(rows)

    priority_rank_fn = lambda r: (
        PRIORITY_RANK.get(r.get("Priority", "").strip(), 3),
        r.get("Suburb", "").strip(),
        first_present(r, NAME_KEYS),
    )
    rows.sort(key=priority_rank_fn)

    writer = csv.writer(sys.stdout)
    writer.writerow(OUTPUT_HEADERS)

    priority_counts = {"High": 0, "Medium": 0, "Low": 0, "": 0}
    blank_phone = []

    for r in rows:
        name = first_present(r, NAME_KEYS)
        store_type = first_present(r, TYPE_KEYS) or args.type
        address = r.get("Address", "").strip()
        phone = first_present(r, PHONE_KEYS)
        priority = r.get("Priority", "").strip()
        suburb = r.get("Suburb", "").strip()
        source_note = r.get("Source Note", "").strip()

        priority_counts[priority if priority in priority_counts else ""] += 1
        if not phone:
            blank_phone.append(name)

        notes_bits = []
        if suburb:
            notes_bits.append(f"Suburb: {suburb}")
        if source_note:
            notes_bits.append(f"Source: {source_note}")
        notes = " | ".join(notes_bits)

        writer.writerow([
            name, store_type, address, args.region, "", phone, "", "",
            args.source_default, "Not Contacted", priority, "", "", "", notes,
        ])

    print(f"rows_written={len(rows)} duplicates_dropped={dupes}", file=sys.stderr)
    if unnamed := len(all_rows) - len(raw_rows):
        print(f"rows_without_a_name_dropped={unnamed}", file=sys.stderr)
    print(f"priority_breakdown={dict(priority_counts)}", file=sys.stderr)
    if blank_phone:
        print(f"blank_phone_count={len(blank_phone)}", file=sys.stderr)
        for n in blank_phone:
            print(f"  - {n}", file=sys.stderr)


if __name__ == "__main__":
    main()
