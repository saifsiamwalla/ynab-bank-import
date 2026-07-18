#!/usr/bin/env python3
"""
ynab-bank-import
================
Reads bank export files (CSV / OFX / QFX / QBO) from a folder, routes each one
to the correct YNAB account, and posts the transactions via the YNAB API.

Accounts and file-routing rules are defined in accounts.json.
Credentials live in .env. Neither is committed - see .env.example and
accounts.example.json for templates.

Usage:
  python ynab_import.py              # parse, summarize, confirm, post, archive
  python ynab_import.py --dry-run    # parse and summarize only (nothing posted)
  python ynab_import.py -y           # skip the confirmation prompt
  python ynab_import.py --folder DIR # use a different import folder
"""

import argparse
import csv
import json
import os
import re
import shutil
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import requests

SCRIPT_DIR = Path(__file__).resolve().parent
IMPORT_DIR = SCRIPT_DIR / "import"
CONFIG_FILE = SCRIPT_DIR / "accounts.json"
YNAB_API_BASE = "https://api.ynab.com/v1"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def load_env(path: Path) -> dict:
    """Minimal .env loader (KEY=VALUE lines, # comments allowed)."""
    env = {}
    if not path.exists():
        return env
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def get_config() -> dict:
    env_file = load_env(SCRIPT_DIR / ".env")

    def cfg(key, required=True):
        val = os.environ.get(key) or env_file.get(key)
        if required and not val:
            sys.exit(f"ERROR: Missing required config value: {key}\n"
                     f"  Set it in .env (copy .env.example to get started).")
        return val

    if not CONFIG_FILE.exists():
        sys.exit(f"ERROR: {CONFIG_FILE.name} not found.\n"
                 f"  Copy accounts.example.json to accounts.json and fill in "
                 f"your account IDs and routing rules.")
    try:
        accounts = json.loads(CONFIG_FILE.read_text())["accounts"]
    except (json.JSONDecodeError, KeyError) as e:
        sys.exit(f"ERROR: Could not parse {CONFIG_FILE.name}: {e}")

    for i, acct in enumerate(accounts):
        for field in ("name", "ynab_account_id", "format", "match"):
            if field not in acct:
                sys.exit(f"ERROR: accounts.json entry {i} is missing '{field}'")
        if acct["format"] not in PARSERS:
            sys.exit(f"ERROR: accounts.json entry '{acct['name']}' has unknown "
                     f"format '{acct['format']}'. Valid: {sorted(PARSERS)}")

    return {
        "token": cfg("YNAB_TOKEN"),
        "plan_id": cfg("YNAB_PLAN_ID"),
        "accounts": accounts,
        "approved": (cfg("YNAB_MARK_APPROVED", required=False) or "false").lower() == "true",
    }


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def to_milliunits(amount_str: str) -> int:
    """Convert a decimal dollar string ('-14.78') to YNAB milliunits (-14780).

    Uses string math rather than float to avoid binary rounding error.
    """
    amt = amount_str.replace(",", "").replace("$", "").replace("(", "-").replace(")", "").strip()
    negative = amt.startswith("-")
    amt = amt.lstrip("+-")
    if "." in amt:
        dollars, cents = amt.split(".", 1)
        cents = (cents + "000")[:3]
    else:
        dollars, cents = amt, "000"
    value = int(dollars or "0") * 1000 + int(cents or "0")
    return -value if negative else value


def clean_text(name: str) -> str:
    """Trim, collapse whitespace, cap at YNAB's 200-char field limit."""
    return re.sub(r"\s+", " ", name or "").strip()[:200]


def find_header_row(lines: list, marker: str) -> int:
    """Locate the header row in a CSV that has metadata lines above it."""
    for i, line in enumerate(lines[:25]):
        if marker in line:
            return i
    raise ValueError(f"header row containing {marker!r} not found in first 25 lines")


# ---------------------------------------------------------------------------
# Format parsers
#
# Each returns a list of dicts: {date, amount (milliunits), payee, memo, cleared}
# and takes (path, account_config) so column names and date formats stay
# configurable per account.
# ---------------------------------------------------------------------------

def parse_csv_signed(path: Path, acct: dict) -> list:
    """CSV with a single signed amount column (negative = outflow).

    Config:
      columns: {date, payee, amount, memo?, status?}
      date_format:   strptime format (default "%Y-%m-%d")
      cleared_when:  value of the status column meaning 'cleared' (optional)
      header_row_contains: marker string if metadata precedes the header
    """
    cols = acct.get("columns", {})
    c_date = cols.get("date", "Date")
    c_payee = cols.get("payee", "Description")
    c_amount = cols.get("amount", "Amount")
    c_memo = cols.get("memo")
    c_status = cols.get("status")
    date_fmt = acct.get("date_format", "%Y-%m-%d")
    cleared_when = acct.get("cleared_when")

    lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    marker = acct.get("header_row_contains")
    start = find_header_row(lines, marker) if marker else 0

    reader = csv.DictReader(lines[start:])
    missing = {c_date, c_payee, c_amount} - set(reader.fieldnames or [])
    if missing:
        raise ValueError(f"{path.name}: missing expected column(s) {sorted(missing)}; "
                         f"found {reader.fieldnames}")

    txns = []
    for row in reader:
        if not (row.get(c_date) or "").strip():
            continue
        raw = (row.get(c_amount) or "").strip()
        if not raw:
            continue
        status = (row.get(c_status) or "").strip().lower() if c_status else None
        txns.append({
            "date": datetime.strptime(row[c_date].strip(), date_fmt).strftime("%Y-%m-%d"),
            "amount": to_milliunits(raw),
            "payee": clean_text(row.get(c_payee)),
            "memo": clean_text(row.get(c_memo)) or None if c_memo else None,
            "cleared": ("cleared" if not cleared_when or status == cleared_when.lower()
                        else "uncleared"),
        })
    if not txns:
        raise ValueError(f"{path.name}: no transaction rows parsed")
    return txns


def parse_csv_split(path: Path, acct: dict) -> list:
    """CSV with separate debit and credit amount columns.

    Config:
      columns: {date, payee, debit, credit, memo?}
      date_format: strptime format (default "%m/%d/%Y")
      header_row_contains: marker string if metadata precedes the header
      debits_are_positive: true if the debit column omits the minus sign
    """
    cols = acct.get("columns", {})
    c_date = cols.get("date", "Date")
    c_payee = cols.get("payee", "Description")
    c_debit = cols.get("debit", "Amount Debit")
    c_credit = cols.get("credit", "Amount Credit")
    c_memo = cols.get("memo")
    date_fmt = acct.get("date_format", "%m/%d/%Y")

    lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    marker = acct.get("header_row_contains", c_debit)
    start = find_header_row(lines, marker)

    reader = csv.DictReader(lines[start:])
    missing = {c_date, c_payee, c_debit, c_credit} - set(reader.fieldnames or [])
    if missing:
        raise ValueError(f"{path.name}: missing expected column(s) {sorted(missing)}; "
                         f"found {reader.fieldnames}")

    txns = []
    for row in reader:
        if not (row.get(c_date) or "").strip():
            continue
        debit = (row.get(c_debit) or "").strip()
        credit = (row.get(c_credit) or "").strip()
        if debit and credit:
            raise ValueError(f"{path.name}: row has both a debit and a credit "
                             f"value, which is ambiguous: {row}")
        raw = debit or credit
        if not raw:
            continue
        amount = to_milliunits(raw)
        if debit and amount > 0:
            amount = -amount  # normalize: debits are always outflows
        txns.append({
            "date": datetime.strptime(row[c_date].strip(), date_fmt).strftime("%Y-%m-%d"),
            "amount": amount,
            "payee": clean_text(row.get(c_payee)),
            "memo": clean_text(row.get(c_memo)) or None if c_memo else None,
            "cleared": "cleared",
        })
    if not txns:
        raise ValueError(f"{path.name}: no transaction rows parsed")
    return txns


STMTTRN_BLOCK = re.compile(r"<STMTTRN>(.*?)</STMTTRN>", re.DOTALL | re.IGNORECASE)


def _ofx_field(block: str, tag: str):
    """Read a field from an OFX transaction block.

    Handles XML-style (<TAG>value</TAG>, OFX 2.x) and SGML-style
    (<TAG>value, newline-terminated, OFX 1.x) alike.
    """
    m = re.search(rf"<{tag}>([^<\r\n]*)", block, re.IGNORECASE)
    return m.group(1).strip() if m else None


def _ofx_date_to_iso(dt: str) -> str:
    """'20260716000000.000' or '20260713000000[-8:PST]' -> '2026-07-16'."""
    m = re.match(r"(\d{8})", dt.strip())
    if not m:
        raise ValueError(f"unparseable OFX date: {dt!r}")
    d = m.group(1)
    return f"{d[0:4]}-{d[4:6]}-{d[6:8]}"


def parse_ofx(path: Path, acct: dict) -> list:
    """OFX / QFX / QBO. Works for both OFX 1.x (SGML) and 2.x (XML)."""
    text = path.read_text(encoding="utf-8", errors="replace")
    txns = []
    for block_match in STMTTRN_BLOCK.finditer(text):
        block = block_match.group(1)
        dtposted = _ofx_field(block, "DTPOSTED")
        trnamt = _ofx_field(block, "TRNAMT")
        if not dtposted or not trnamt:
            continue
        name = _ofx_field(block, "NAME") or _ofx_field(block, "PAYEE") or ""
        memo = _ofx_field(block, "MEMO")
        # Some institutions duplicate NAME into MEMO; drop the redundancy
        if memo and clean_text(memo) == clean_text(name):
            memo = None
        txns.append({
            "date": _ofx_date_to_iso(dtposted),
            "amount": to_milliunits(trnamt),
            "payee": clean_text(name),
            "memo": clean_text(memo) if memo else None,
            "cleared": "cleared",
        })
    if not txns:
        raise ValueError(f"{path.name}: no <STMTTRN> blocks found")
    return txns


PARSERS = {
    "csv_signed": parse_csv_signed,
    "csv_split": parse_csv_split,
    "ofx": parse_ofx,
}


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------

IGNORED_FILES = {".ds_store", "thumbs.db", "desktop.ini"}


def _peek(path: Path, lines: int = 25) -> str:
    try:
        with path.open(encoding="utf-8-sig", errors="replace") as f:
            return "".join(f.readline() for _ in range(lines))
    except OSError as e:
        raise ValueError(f"cannot read {path.name}: {e}")


def route_file(path: Path, accounts: list):
    """Match a file to an account config. Returns the config, or None to skip.

    Match rules are evaluated in the order accounts appear in accounts.json,
    and within each account in this order of specificity:

      filename_contains  - case-insensitive substring of the filename
      content_contains   - all strings must appear in the file's first 25 lines
      extension          - file extension, e.g. ".qfx"

    Filename matching is a substring test rather than a prefix test so that
    archived copies (which carry a timestamp prefix) still route correctly.
    """
    lower = path.name.lower()
    if lower in IGNORED_FILES or lower.startswith("."):
        return None

    head = None  # read lazily; only needed for content_contains rules
    for acct in accounts:
        match = acct["match"]

        if "filename_contains" in match:
            needles = match["filename_contains"]
            if isinstance(needles, str):
                needles = [needles]
            if any(n.lower() in lower for n in needles):
                return acct

        if "content_contains" in match:
            needles = match["content_contains"]
            if isinstance(needles, str):
                needles = [needles]
            if head is None:
                head = _peek(path)
            if all(n in head for n in needles):
                return acct

        if "extension" in match:
            exts = match["extension"]
            if isinstance(exts, str):
                exts = [exts]
            if any(lower.endswith(e.lower()) for e in exts):
                return acct

    raise ValueError(
        f"No account rule matches: {path.name}\n"
        f"  Add a rule to accounts.json, or move the file out of the import "
        f"folder.\n"
        f"  Refusing to guess - a misrouted file posts real money to the "
        f"wrong account.")


# ---------------------------------------------------------------------------
# Duplicate protection
# ---------------------------------------------------------------------------

def assign_import_ids(txns: list):
    """Attach YNAB's deterministic import_id: 'YNAB:{amount}:{date}:{n}'.

    This is YNAB's own convention. Because it is derived from the transaction
    rather than the file, re-importing an overlapping date range produces the
    same ids and YNAB rejects them as duplicates.

    The trailing counter distinguishes genuinely repeated charges (same payee,
    amount and day). It is scoped per account.

    Caveat: because the counter makes a second identical transaction look
    legitimate, importing two files that cover the same account and overlapping
    dates - e.g. that account's CSV and OFX export - will double-post the
    overlap. Use one file per account per run.
    """
    counter = defaultdict(int)
    for t in txns:
        key = (t["account_id"], t["amount"], t["date"])
        counter[key] += 1
        t["import_id"] = f"YNAB:{t['amount']}:{t['date']}:{counter[key]}"


# ---------------------------------------------------------------------------
# YNAB API
# ---------------------------------------------------------------------------

def post_transactions(cfg: dict, txns: list) -> dict:
    url = f"{YNAB_API_BASE}/plans/{cfg['plan_id']}/transactions"
    payload = {"transactions": [
        {
            "account_id": t["account_id"],
            "date": t["date"],
            "amount": t["amount"],
            "payee_name": t["payee"] or None,
            "memo": t["memo"],
            "cleared": t["cleared"],
            "approved": cfg["approved"],
            "import_id": t["import_id"],
        }
        for t in txns
    ]}
    try:
        resp = requests.post(
            url, json=payload, timeout=60,
            headers={"Authorization": f"Bearer {cfg['token']}",
                     "Content-Type": "application/json"},
        )
    except requests.RequestException as e:
        sys.exit(f"ERROR: Could not reach the YNAB API: {e}")

    if resp.status_code == 401:
        sys.exit("ERROR: YNAB rejected the token (401). Check YNAB_TOKEN in .env.")
    if resp.status_code == 404:
        sys.exit("ERROR: Plan not found (404). Check YNAB_PLAN_ID in .env.")
    if resp.status_code == 429:
        sys.exit("ERROR: YNAB rate limit reached (200 requests/hour). Wait and "
                 "re-run - import_ids prevent duplicates.")
    if not resp.ok:
        sys.exit(f"ERROR: YNAB API returned {resp.status_code}: {resp.text}")
    return resp.json()["data"]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(
        description="Import bank export files into YNAB.")
    ap.add_argument("--dry-run", action="store_true",
                    help="parse and summarize only; post nothing, move nothing")
    ap.add_argument("-y", "--yes", action="store_true",
                    help="skip the confirmation prompt")
    ap.add_argument("--folder", default=None,
                    help="import folder to read (default: ./import)")
    args = ap.parse_args()

    cfg = get_config()
    import_dir = Path(args.folder) if args.folder else IMPORT_DIR
    done_dir = import_dir / "done"

    if not import_dir.exists():
        sys.exit(f"ERROR: Import folder not found: {import_dir}")

    files = sorted(p for p in import_dir.iterdir() if p.is_file())
    if not files:
        sys.exit(f"No files found in {import_dir}\n"
                 f"  Drop your bank exports there and re-run.")

    all_txns, parsed_files = [], []
    files_per_account = defaultdict(list)
    print(f"\nScanning {import_dir}\n" + "=" * 64)

    for path in files:
        try:
            acct = route_file(path, cfg["accounts"])
        except ValueError as e:
            sys.exit(f"\nERROR: {e}")
        if acct is None:
            continue  # OS junk

        parser = PARSERS[acct["format"]]
        try:
            txns = parser(path, acct)
        except Exception as e:
            sys.exit(f"\nERROR parsing {path.name} as '{acct['format']}' "
                     f"for account '{acct['name']}':\n  {e}")

        for t in txns:
            t["account_id"] = acct["ynab_account_id"]
            t["account_label"] = acct["name"]
        all_txns.extend(txns)
        parsed_files.append(path)
        files_per_account[acct["name"]].append(path.name)

        net = sum(t["amount"] for t in txns) / 1000
        print(f"  OK    {path.name}")
        print(f"        -> {acct['name']}: {len(txns)} transactions, net {net:+,.2f}")

    if not all_txns:
        sys.exit("\nNo transactions parsed. Nothing to do.")

    assign_import_ids(all_txns)

    # Two exports of the same account with overlapping date ranges would
    # double-post the overlap - see assign_import_ids().
    multi = {k: v for k, v in files_per_account.items() if len(v) > 1}

    print("\nSummary\n" + "=" * 64)
    by_account = defaultdict(list)
    for t in all_txns:
        by_account[t["account_label"]].append(t)
    for label, txns in by_account.items():
        dates = sorted(t["date"] for t in txns)
        net = sum(t["amount"] for t in txns) / 1000
        print(f"  {label}: {len(txns)} txns, {dates[0]} to {dates[-1]}, "
              f"net {net:+,.2f}")
    print(f"  TOTAL: {len(all_txns)} transactions")

    if multi:
        print("\n  WARNING: more than one file routed to the same account:")
        for label, names in multi.items():
            print(f"    {label}: {', '.join(names)}")
        print("  If their date ranges overlap, the overlapping transactions "
              "will post twice.\n  Use one file per account per run.")

    if args.dry_run:
        print("\n--dry-run: nothing posted, files left in place.")
        print("\nSample of parsed transactions:")
        for label, txns in by_account.items():
            print(f"\n  [{label}]")
            for t in txns[:3]:
                print(f"    {t['date']}  {t['amount']/1000:>12,.2f}  {t['payee']}")
        return

    if not args.yes:
        answer = input(f"\nPost {len(all_txns)} transactions to YNAB? [y/N] ")
        if answer.strip().lower() != "y":
            print("Aborted. Nothing posted.")
            return

    print(f"\nSending {len(all_txns)} transactions to YNAB...")
    data = post_transactions(cfg, all_txns)

    # The response lists newly created transactions AND any pre-existing ones
    # that YNAB matched our imports into. YNAB marks this explicitly via the
    # matched_transaction_id field on each returned transaction (documented:
    # "If transaction is matched, the id of the matched transaction"), so we
    # read that directly rather than inferring it indirectly.
    returned = data.get("transactions", []) or []
    dupes = data.get("duplicate_import_ids", []) or []
    matched = [t for t in returned if t.get("matched_transaction_id")]
    created = [t for t in returned if not t.get("matched_transaction_id")]

    print(f"  Created as new:               {len(created)}")
    if matched:
        print(f"  Matched to existing in YNAB:  {len(matched)}")
    if dupes:
        print(f"  Skipped (already imported):   {len(dupes)}")
    accounted = len(returned) + len(dupes)
    if accounted != len(all_txns):
        print(f"  WARNING: sent {len(all_txns)} but the response accounts for "
              f"{accounted} - verify in YNAB")

    done_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for path in parsed_files:
        shutil.move(str(path), str(done_dir / f"{stamp}_{path.name}"))
    print(f"\nArchived {len(parsed_files)} file(s) to {done_dir}")
    print("Done.")


if __name__ == "__main__":
    main()
