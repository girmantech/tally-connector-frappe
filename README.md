# Tally Connector

Keep ERPNext and TallyPrime in step, without double entry.

Tally Connector is a Frappe app for businesses that run ERPNext for operations and TallyPrime for their books. It sends masters and vouchers from ERPNext to Tally, checks each voucher against what Tally actually saved, and brings payments made in Tally back into ERPNext.

![Tally Connector workspace](.github/screenshots/workspace.jpg)

## What it syncs

| Data | Direction | Trigger |
| --- | --- | --- |
| Supplier, Customer | ERPNext to Tally | Save, or from the form |
| Item, Item Group, UOM | ERPNext to Tally | Save, or from the form |
| Purchase Invoice | ERPNext to Tally | Submit and cancel |
| Debit Note (Purchase Return) | ERPNext to Tally | Submit and cancel |
| Payment Entry (Pay) | ERPNext to Tally | Submit and cancel |
| Payments made in Tally | Tally to ERPNext | Every 10 minutes, or on demand |
| Ledgers and groups | Tally to ERPNext | Discovery, used for mapping |

Each document has one direction, set in **Tally Settings**.

## Why it is safe to run on live books

- **Every voucher is verified.** After Tally accepts a voucher, the connector reads it back and compares ledgers, amounts and batches with what was sent. A voucher that differs is not marked Synced.
- **Tally matches the ERPNext ledger.** Stock lines use Stock Ledger values, so the voucher ties to ERPNext's GL entries, including valuation taxes.
- **GST mistakes are refused.** A CGST row mapped to an IGST ledger, or any other mismatch of duty, stops the push with a clear message. Fix the mapping and retry.
- **Cancellation follows.** Cancelling in ERPNext cancels the same voucher in Tally.
- **Outages are handled.** Failed pushes retry on a schedule. When the gateway is down, a circuit breaker holds the queue, so a batch of documents does not produce a batch of alerts.
- **Everything is on record.** Each document has a Sync Log with its status, Tally identifiers, the XML exchanged and an event history.

## How it works

```mermaid
flowchart LR
    A[Document submitted<br/>in ERPNext] --> B[Sync Log<br/>and background job]
    B --> C[Check mappings<br/>and GST ledgers]
    C --> D[Build voucher XML]
    D --> E[TallyPrime<br/>XML gateway]
    E --> F[Read voucher back<br/>and compare]
    F --> G[Synced, or Failed<br/>with the reason]
    E -. payments every 10 min .-> H[Payment Entry<br/>in ERPNext]
```

The connector talks to Tally's XML gateway over HTTP, on the local network or through a tunnel when ERPNext cannot reach the Tally machine directly. One ERPNext site can serve several Tally companies, with work routed by ERPNext company.

## Screens

**Connection.** Point the app at the gateway and test it from the form.

![Tally Settings connection tab](.github/screenshots/settings-connection.jpg)

**Sync rules.** Choose which documents move, and in which direction.

![Tally Settings sync rules](.github/screenshots/settings-documents.jpg)

**Ledger mapping.** Map ERPNext accounts to Tally ledgers by hand, with Auto-Match, or through CSV.

![Tally Ledger Map](.github/screenshots/ledger-map.jpg)

**On the document.** Open the log or push again from the Tally menu.

![Tally menu on a Purchase Invoice](.github/screenshots/purchase-invoice-menu.jpg)

**Sync Log.** See what reached Tally at a glance.

![Tally Sync Log list](.github/screenshots/sync-log-list.jpg)

**One document, in full.** Status, Tally's own identifiers, payload, XML and history.

![Tally Sync Log detail](.github/screenshots/sync-log-detail.jpg)

## Requirements

- Frappe and ERPNext version 16
- Python 3.14
- TallyPrime with its XML gateway enabled (port 9000 by default), and the target company open
- India Compliance is optional. When installed, its GST tags on tax rows are used for the GST ledger checks.

## Installation

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app https://github.com/girmantech/tally-connector-frappe --branch version-16
bench --site your-site install-app tally_connector
```

The scheduler and a background worker must be running.

## Setup

1. Open **Tally Connector > Tally Settings**, enter the Tally Base URL, and click **Test Connection**.
2. On the **Companies** tab, click **Fetch Companies from Tally** and link each one to its ERPNext company.
3. On the **Masters** tab, click **Discover Ledgers** to bring in Tally's ledgers and groups.
4. Map accounts in **Tally Ledger Map** and warehouses in **Tally Godown Map**.
5. On the **Documents** tab, add the sync rules you need, then tick **Enabled** and save.
6. Submit a document and follow it in **Tally Sync Log**.

## Current limitations

- Sales Invoice and Stock Entry are not synced yet.
- Point only one ERPNext site at a Tally company. Voucher identity comes from the Tally company and the document name, so two sites producing the same document name overwrite each other's voucher in Tally. Resetting a naming series has the same effect.
- A purchase return with stock items must have Update Stock on. Otherwise it is refused.
- GST has been exercised with CGST, SGST and IGST. Reverse charge and cess are not tested.
- After a cancellation, the Sync Log status stays Synced. The Last Result field records the cancellation.

## Tests

```bash
bench --site your-test-site set-config allow_tests true
bench --site your-test-site run-tests --app tally_connector
```

The suite uses a fake Tally and fixtures captured from a real TallyPrime instance.

## Contributing

This app uses `pre-commit` for formatting and linting. Please [install pre-commit](https://pre-commit.com/#installation) and enable it for this repository:

```bash
cd apps/tally_connector
pre-commit install
```

Pre-commit runs ruff, eslint, prettier and pyupgrade.

## License

MIT
