#!/usr/bin/env python3
"""Fail closed: check the data files before the workflow commits them.

Checks every resource in datapackage.json:
  - the file exists, has no BOM and no HTML / error-page text
  - it parses as CSV and its header equals the schema's field names
  - every row has the right number of fields
  - the row count is at least MIN_ROWS and at least FLOOR of the row
    count in the baseline git ref (default HEAD, the last committed data)
  - keys that must be unique are unique, and no more than MAX_REMOVED of
    the baseline's keys have disappeared
  - per-field patterns and required (non-empty) fields, and the patterns
    in the datapackage.json schema (the UNECE source breaks a handful of
    these, so up to SCHEMA_PATTERN_TOLERANCE misses per field are allowed)

Exits non-zero on any failure, so the workflow step goes red and nothing
is committed.

usage: python3 scripts/validate.py [--root DIR] [--baseline-ref REF]
"""
import argparse
import csv
import io
import json
import re
import subprocess
import sys
from pathlib import Path

FLOOR = 0.9  # new row count must be >= 90% of the baseline's
MAX_REMOVED = 0.05  # at most 5% of the baseline's keys may disappear
MIN_REMOVED_ALLOWED = 2  # small tables may always lose this many keys
SCHEMA_PATTERN_TOLERANCE = 20  # misses allowed per field for schema patterns

# Absolute minimums, in case the baseline itself is bad.
MIN_ROWS = {
    "code-list": 100000,
    "country-codes": 240,
    "function-classifiers": 8,
    "status-indicators": 10,
    "subdivision-codes": 4000,
    "alias": 20,
}

# Markup that means an HTML (error) page was saved as data. Plain phrases
# such as "access denied" are left out: they could be real Remarks text.
BAD_CONTENT = re.compile(r"<html|<!doctype|<head>|<body", re.IGNORECASE)

# Value must match when non-empty, per resource. No misses allowed.
PATTERNS = {
    "code-list": {
        "Change": r"[+|#!X=¦]",
        "Country": r"[A-Z]{2}",
        "Location": r"[A-Z0-9]{3}",
        "Status": r"[A-Z]{2}",
        "Function": r"[0-9B-]{8}",
        "Date": r"\d{4}",
    },
    "country-codes": {"CountryCode": r"[A-Z]{2}"},
    "status-indicators": {"STStatus": r"[A-Z]{2}"},
    "subdivision-codes": {"SUCountry": r"[A-Z]{2}"},
    "alias": {"Country": r"[A-Z]{2}"},
}

# Fields that must be non-empty, per resource.
REQUIRED = {
    "code-list": ["Country", "Location", "Name", "NameWoDiacritics", "Function"],
    "country-codes": ["CountryCode", "CountryName"],
    "function-classifiers": ["FunctionCode", "FunctionDescription"],
    "status-indicators": ["STStatus", "STDescription"],
    "subdivision-codes": ["SUCountry", "SUCode", "SUName"],
    "alias": ["Country", "Name"],
}

# Key fields per resource, compared with the baseline, and whether the key
# must be unique. Country + Location is not unique in code-list (an old and
# a changed name can share a code), see README "Known limitations".
KEYS = {
    "code-list": (["Country", "Location"], False),
    "country-codes": (["CountryCode"], True),
    "function-classifiers": (["FunctionCode"], True),
    "status-indicators": (["STStatus"], True),
    "subdivision-codes": (["SUCountry", "SUCode"], False),
    # alias: no key; aliases are renamed often and the table is tiny.
}


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)


def baseline_text(root, ref, path):
    # None only when the file is not in ref (a new resource); a bad ref
    # is caught in main().
    r = git(root, "show", f"{ref}:{path}")
    return r.stdout if r.returncode == 0 else None


def schema_patterns(res):
    out = {}
    for f in res["schema"]["fields"]:
        pat = f.get("pattern") or f.get("constraints", {}).get("pattern")
        if pat:
            out[f["name"]] = pat
    return out


def data_rows(text):
    rows = list(csv.reader(io.StringIO(text), strict=True))
    return [r for r in rows[1:] if r]


def check_resource(res, root, ref):
    name, path = res["name"], res["path"]
    fields = [f["name"] for f in res["schema"]["fields"]]
    errors = []
    file = root / path
    if not file.is_file():
        return [f"{path}: missing"]
    try:
        text = file.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        return [f"{path}: not UTF-8 ({e})"]

    if "﻿" in text:
        errors.append(f"{path}: contains a byte order mark")
    m = BAD_CONTENT.search(text)
    if m:
        errors.append(f"{path}: looks like an error page (found {m.group(0)!r})")

    try:
        rows = list(csv.reader(io.StringIO(text), strict=True))
    except csv.Error as e:
        return errors + [f"{path}: malformed CSV ({e})"]
    if not rows or rows[0] != fields:
        errors.append(f"{path}: header {rows[0] if rows else None} != schema {fields}")
        return errors
    body = [r for r in rows[1:] if r]

    patterns = PATTERNS.get(name, {})
    soft = schema_patterns(res)
    misses = {f: [] for f in soft}
    for i, row in enumerate(body, start=2):
        if len(row) != len(fields):
            errors.append(f"{path}:{i}: {len(row)} fields, expected {len(fields)}")
            continue
        rec = dict(zip(fields, row))
        for f in REQUIRED.get(name, []):
            if not rec[f].strip():
                errors.append(f"{path}:{i}: empty {f}")
        for f, pat in patterns.items():
            if rec[f] and not re.fullmatch(pat, rec[f]):
                errors.append(f"{path}:{i}: {f}={rec[f]!r} does not match {pat}")
        for f, pat in soft.items():
            if rec[f] and not re.fullmatch(pat, rec[f]):
                misses[f].append(rec[f])
        if len(errors) > 20:
            errors.append(f"{path}: too many errors, stopping")
            return errors

    for f, bad in misses.items():
        if bad:
            print(f"     {path}: {len(bad)} {f} values break schema pattern {soft[f]}: {bad[:5]}")
        if len(bad) > SCHEMA_PATTERN_TOLERANCE:
            errors.append(f"{path}: {len(bad)} {f} values break schema pattern {soft[f]} (max {SCHEMA_PATTERN_TOLERANCE})")

    key_fields, unique = KEYS.get(name, ([], False))

    def keys_of(header, rs):
        idx = [header.index(k) for k in key_fields]
        return [tuple(r[j] for j in idx) for r in rs if len(r) == len(header)]

    keys = keys_of(fields, body) if key_fields else []
    if unique:
        seen, dups = set(), set()
        for k in keys:
            (dups if k in seen else seen).add(k)
        if dups:
            errors.append(f"{path}: duplicate {key_fields}: {sorted(dups)[:10]}")

    n = len(body)
    minimum = MIN_ROWS.get(name, 1)
    if n < minimum:
        errors.append(f"{path}: {n} rows, minimum is {minimum}")
    base = baseline_text(root, ref, path) if ref else None
    if base is not None:
        b = len(data_rows(base))
        if n < FLOOR * b:
            errors.append(f"{path}: {n} rows, below {FLOOR:.0%} of {b} in {ref}")
        bh = next(csv.reader(io.StringIO(base)), [])
        if key_fields and all(k in bh for k in key_fields):
            old = set(keys_of(bh, data_rows(base)))
            removed = sorted(old - set(keys))
            if removed:
                print(f"     {path}: {len(removed)} keys removed since {ref}: {removed[:10]}")
            if old and len(removed) > max(MAX_REMOVED * len(old), MIN_REMOVED_ALLOWED):
                errors.append(f"{path}: {len(removed)} of {len(old)} {key_fields} keys removed since {ref}")
    else:
        b = "n/a"

    print(f"{'FAIL' if errors else 'ok  '} {path}: {n} rows (baseline {b})")
    return errors


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".", help="directory holding datapackage.json and data/")
    ap.add_argument("--baseline-ref", default="HEAD", help="git ref to compare against ('' to skip)")
    args = ap.parse_args()
    root = Path(args.root)
    pkg = json.loads((root / "datapackage.json").read_text(encoding="utf-8"))
    if args.baseline_ref and git(root, "rev-parse", "--verify", "--quiet", args.baseline_ref + "^{commit}").returncode:
        print(f"Validation FAILED: baseline ref {args.baseline_ref!r} not found in {root}", file=sys.stderr)
        return 1

    errors = []
    for res in pkg["resources"]:
        errors += check_resource(res, root, args.baseline_ref)
    if errors:
        print("\nValidation FAILED, not committing:", file=sys.stderr)
        for e in errors:
            print(f"  {e}", file=sys.stderr)
        return 1
    print("Validation passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
