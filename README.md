# ynab-bank-import

Import bank export files into [YNAB](https://www.ynab.com/) from the command line. Drop your exports in a folder, run one command, and every transaction posts to the right account.

Supports CSV (signed-amount and split debit/credit layouts), OFX, QFX, and QBO. Banks and routing rules are defined in a config file, so adding one is a JSON edit rather than a code change.

## Why

YNAB's direct import doesn't cover every institution, and file-by-file manual import gets tedious once you have several accounts. This does all of them in one pass, with duplicate protection, and tells you exactly what happened.

## How it works

1. Download transaction exports from your banks into `import/`.
2. Run `python ynab_import.py`.
3. Each file is matched to an account, parsed, and posted via the YNAB API.
4. Processed files are moved to `import/done/` with a timestamp.

## Setup

```bash
git clone https://github.com/YOUR_USERNAME/ynab-bank-import.git
cd ynab-bank-import
pip install -r requirements.txt

cp .env.example .env
cp accounts.example.json accounts.json
```

**`.env`** holds your credentials:

```
YNAB_TOKEN=your_personal_access_token
YNAB_PLAN_ID=your_plan_id
YNAB_MARK_APPROVED=false
```

Get a token from YNAB under Account Settings → Developer Settings → New Token.

Find your plan ID and account IDs:

```bash
curl -H "Authorization: Bearer $YNAB_TOKEN" https://api.ynab.com/v1/plans
curl -H "Authorization: Bearer $YNAB_TOKEN" https://api.ynab.com/v1/plans/{plan_id}/accounts
```

**`accounts.json`** maps files to accounts. Rules are evaluated top to bottom, first match wins:

```json
{
  "accounts": [
    {
      "name": "Bank A Checking",
      "ynab_account_id": "00000000-0000-0000-0000-000000000001",
      "format": "csv_signed",
      "match": { "filename_contains": "BankA-Checking" },
      "columns": { "date": "Date", "payee": "Description", "amount": "Amount" },
      "date_format": "%Y-%m-%d"
    },
    {
      "name": "Bank B Credit Card",
      "ynab_account_id": "00000000-0000-0000-0000-000000000003",
      "format": "ofx",
      "match": { "extension": ".qfx" }
    }
  ]
}
```

Both files are gitignored.

## Usage

```bash
python ynab_import.py --dry-run    # parse and summarize; post nothing
python ynab_import.py              # parse, confirm, post, archive
python ynab_import.py -y           # skip the confirmation prompt
python ynab_import.py --folder DIR # read a different folder
```

Start with `--dry-run`. It shows transaction counts, date ranges, and net totals per account without touching YNAB.

## Configuration reference

### `match` — how a file is identified

| Key | Value | Notes |
|---|---|---|
| `filename_contains` | string or list | Case-insensitive substring. Matches archived copies too, since it isn't anchored to the start. |
| `content_contains` | string or list | All strings must appear in the first 25 lines. Use when the filename carries no bank identifier. |
| `extension` | string or list | e.g. `".qfx"` or `[".ofx", ".qbo"]` |

A file matching no rule stops the run with an error. This is deliberate: a misrouted file posts real money to the wrong account, so guessing is worse than failing.

### `format` — how a file is parsed

**`csv_signed`** — one amount column, negative for outflows.

| Key | Default | |
|---|---|---|
| `columns.date` | `Date` | |
| `columns.payee` | `Description` | |
| `columns.amount` | `Amount` | |
| `columns.memo` | — | optional |
| `columns.status` | — | optional |
| `date_format` | `%Y-%m-%d` | [strptime](https://strftime.org/) format |
| `cleared_when` | — | status value meaning cleared, e.g. `"posted"`. Omit to mark everything cleared. |
| `header_row_contains` | — | marker string, if metadata lines precede the header |

**`csv_split`** — separate debit and credit columns.

| Key | Default | |
|---|---|---|
| `columns.date` | `Date` | |
| `columns.payee` | `Description` | |
| `columns.debit` | `Amount Debit` | |
| `columns.credit` | `Amount Credit` | |
| `columns.memo` | — | optional |
| `date_format` | `%m/%d/%Y` | |
| `header_row_contains` | debit column name | |

Debits are normalized to negative whether or not the export includes the minus sign.

**`ofx`** — OFX, QFX, QBO. Handles both OFX 1.x (SGML) and 2.x (XML). Reads `DTPOSTED`, `TRNAMT`, `NAME`, and `MEMO`; no configuration needed. A `MEMO` identical to `NAME` is dropped rather than duplicated into YNAB.

## Duplicate protection

Each transaction gets an `import_id` following YNAB's own convention:

```
YNAB:{milliunit_amount}:{iso_date}:{occurrence}
```

Because it's derived from the transaction rather than the file, re-running the same export — or re-downloading an overlapping date range — produces the same ids, and YNAB rejects them. They're reported as skipped.

**One file per account per run.** The occurrence counter exists so that two genuinely identical charges on the same day both import. That also means two *different exports of the same account* covering overlapping dates (a CSV and an OFX, say) will double-post the overlap. The script warns when more than one file routes to the same account.

## What the output means

```
Sending 80 transactions to YNAB...
  Created as new:               64
  Matched to existing in YNAB:  16
```

**Created as new** — transactions YNAB didn't have.

**Matched to existing** — YNAB found a transaction it already had (from direct import or manual entry) with the same amount within a few days, and merged the import into it rather than creating a second copy. This is normal and desirable. It's read from the `matched_transaction_id` field YNAB returns, not inferred.

**Skipped** — an exact `import_id` collision; already imported previously.

If the three don't add up to the number sent, the script says so rather than reporting a number it can't account for.

## Notes

- Amounts are converted to milliunits with string math, not floats, so there's no rounding drift.
- `YNAB_MARK_APPROVED=false` (the default) leaves imports unapproved for review in YNAB. Recommended, especially at first — it's your checkpoint on the matching behavior.
- Transfers between two of your own accounts post as ordinary transactions on both sides with their original payee names. YNAB may link them into a transfer pair on its own.
- YNAB's rate limit is 200 requests/hour. This sends one bulk request per run.

## Requirements

Python 3.8+ and `requests`.

## License

MIT
