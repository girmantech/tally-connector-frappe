<div align="center">

# Tally Connector

**ERPNext and TallyPrime in step, without double entry.**

![Frappe v16](https://img.shields.io/badge/Frappe-v16-0089FF)
![ERPNext v16](https://img.shields.io/badge/ERPNext-v16-0089FF)
![License: MIT](https://img.shields.io/badge/License-MIT-green)

</div>

![Tally Connector workspace](.github/screenshots/workspace.jpg)

Tally Connector is a Frappe app for businesses that run operations in ERPNext while their accountant keeps the books in TallyPrime. Invoices go to Tally when they are submitted, payments entered in Tally come back as Payment Entries, and a report compares every party's balance on both sides.

## Key features

- **Sales and purchases to Tally.** Sales and Purchase Invoices, Credit and Debit Notes, with the customers, suppliers, items and units they need.
- **Payments back from Tally.** Receipts and payments entered in Tally become Payment Entries, allocated to the invoice bill by bill.
- **GST.** CGST, SGST and IGST on rate-wise Tally ledgers, with the party's GSTIN and place of supply. Works with India Compliance.
- **Verified, not assumed.** Every voucher is read back from Tally and compared with what was sent before it is marked Synced. A tax row mapped to the wrong GST ledger is refused before anything is posted.
- **Fits your Tally.** Custom voucher types, manual or automatic numbering, godowns, batches, foreign currency and several companies.
- **Masters already in Tally.** Parties, items and units are matched to existing Tally masters first; whether missing ones are created is your choice.
- **Balance check.** The Tally Balance Comparison report sets each party's balance in ERPNext beside its balance in Tally.

## What it syncs

| Data | Direction | When |
| --- | --- | --- |
| Customer, Supplier, Item, Item Group, UOM | ERPNext to Tally | When a document needs them, or **Sync to Tally** on the form |
| Sales Invoice, Credit Note, Purchase Invoice, Debit Note | ERPNext to Tally | On submit and cancel |
| Receipts and payments made in Tally | Tally to ERPNext | Every 10 minutes, or on demand |
| Ledgers, groups, godowns, currencies, voucher types | Tally to ERPNext | Daily, or on demand, for mapping |

## How it works

```mermaid
sequenceDiagram
    participant E as ERPNext
    participant C as Tally Connector
    participant T as TallyPrime

    rect rgba(0, 137, 255, 0.08)
    Note over E,T: Push, when a document is submitted
    E->>C: Document submitted
    C->>C: Create Sync Log, check mappings and GST ledgers
    C->>T: Post voucher XML
    T-->>C: Accepted, with voucher ID
    C->>T: Read the same voucher back
    T-->>C: Voucher as saved in Tally
    C->>E: Mark Synced, or Failed with the reason
    end

    rect rgba(0, 170, 100, 0.08)
    Note over E,T: Pull, every 10 minutes
    C->>T: Ask for payment and receipt vouchers
    T-->>C: Payments and receipts made in Tally
    C->>E: Create Payment Entry
    end
```

The connector talks to TallyPrime's XML gateway over HTTP, on the office network or through a tunnel. Each document gets a **Tally Sync Log** with its status, Tally's identifiers, the XML exchanged and its history. Failed pushes retry on a schedule; while Tally is unreachable, the queue waits instead of sending an alert per document.

## Screenshots

<table>
<tr>
<td width="50%" valign="top">
<b>Sales Invoice in ERPNext</b><br/>Synced, and paid from a receipt entered in Tally.<br/><br/>
<img src=".github/screenshots/sales-invoice-menu.jpg" alt="Sales Invoice in ERPNext with the Tally menu open"/>
</td>
<td width="50%" valign="top">
<b>The same voucher in TallyPrime</b><br/>Items, rates, CGST and SGST.<br/><br/>
<img src=".github/screenshots/tally-sales-voucher.png" alt="Matching Sales voucher in TallyPrime"/>
</td>
</tr>
<tr>
<td width="50%" valign="top">
<b>Receipt entered in Tally</b><br/>Against the invoice's bill.<br/><br/>
<img src=".github/screenshots/tally-receipt.png" alt="Receipt voucher in TallyPrime against the invoice's bill"/>
</td>
<td width="50%" valign="top">
<b>Balances side by side</b><br/>Each party, in ERPNext and in Tally.<br/><br/>
<img src=".github/screenshots/balance-comparison.jpg" alt="Tally Balance Comparison report"/>
</td>
</tr>
</table>

<details>
<summary>More screenshots</summary>
<br/>
<table>
<tr>
<td width="50%" valign="top">
<b>Inter-state sale with IGST</b><br/><br/>
<img src=".github/screenshots/tally-igst-voucher.png" alt="Sales voucher with Output IGST in TallyPrime"/>
</td>
<td width="50%" valign="top">
<b>The party's GST details on the voucher</b><br/><br/>
<img src=".github/screenshots/tally-igst-party-details.png" alt="Party Details of the voucher in TallyPrime with GSTIN and place of supply"/>
</td>
</tr>
<tr>
<td width="50%" valign="top">
<b>Payment Entry created from the receipt</b><br/><br/>
<img src=".github/screenshots/payment-entry-from-tally.jpg" alt="Payment Entry created from the Tally receipt"/>
</td>
<td width="50%" valign="top">
<b>Connection settings</b><br/><br/>
<img src=".github/screenshots/settings-connection.jpg" alt="Tally Settings connection tab"/>
</td>
</tr>
<tr>
<td width="50%" valign="top">
<b>Sync rules</b><br/><br/>
<img src=".github/screenshots/settings-documents.jpg" alt="Tally Settings sync rules"/>
</td>
<td width="50%" valign="top">
<b>Ledger mapping</b><br/><br/>
<img src=".github/screenshots/ledger-map.jpg" alt="Tally Ledger Map"/>
</td>
</tr>
<tr>
<td width="50%" valign="top">
<b>Sync Log</b><br/><br/>
<img src=".github/screenshots/sync-log-list.jpg" alt="Tally Sync Log list"/>
</td>
<td width="50%" valign="top">
<b>One document in full</b><br/><br/>
<img src=".github/screenshots/sync-log-detail.jpg" alt="Tally Sync Log detail"/>
</td>
</tr>
</table>
</details>

## Requirements

- Frappe and ERPNext v16, Python 3.14
- TallyPrime with its gateway on (**F1 > Settings > Connectivity**, acting as Server, port 9000 by default) and the company open
- India Compliance, optional: when installed, its GST tags are used to check GST ledgers

## Installation

```bash
bench get-app https://github.com/girmantech/tally-connector-frappe --branch version-16
bench --site your-site install-app tally_connector
```

The scheduler and a background worker must be running.

**ERPNext on Frappe Cloud** cannot reach a Tally computer in your office directly. Expose Tally's gateway through a tunnel with HTTPS and a password, and use its address as the Tally Base URL. See [Reach Tally from Frappe Cloud with ngrok](docs/ngrok-tunnel.md).

## Setup

1. In **Tally Settings**, enter the Tally Base URL and click **Test Connection**.
2. On **Companies**, click **Fetch Companies from Tally** and link each one to its ERPNext company.
3. On **Masters**, click **Discover Ledgers**.
4. Map accounts in **Tally Ledger Map** and warehouses in **Tally Godown Map**. Auto-Match and CSV import do most of it.
5. On **Documents**, add the sync rules you need, tick **Enabled** and save.
6. Submit a document and follow it in **Tally Sync Log**.

## Known limitations

The connector refuses or skips with a message rather than post a wrong voucher, except where noted.

- **Not synced yet:** Stock Entry, Journal Entry, Delivery Note and Purchase Receipt. A Credit or Debit Note with stock items needs Update Stock on.
- **Payments from Tally:** a payment against a bill must match a submitted ERPNext invoice. Supplier advances, on-account payments, party journals and multi-party vouchers are not imported yet. A customer receipt with no bill comes in as an unallocated advance.
- **One voucher type per document type.** A sync rule names one Tally voucher type, for example for all Purchase Invoices.
- **A party that is both customer and supplier on one Tally ledger:** receipts from a ledger under Sundry Creditors are skipped, and the balance report shows its Tally balance on the supplier row only.
- **Bill names already in Tally:** Tally silently adds a new invoice to an existing bill of the same name. Keep invoice numbers unique per party.
- **One site per Tally company.** Two sites, or a reset naming series, producing the same document name overwrite each other's voucher.
- **Exports with GST in a foreign currency:** after payment, ERPNext shows the GST part as outstanding, and the balance report shows the difference.
- **Not tested:** cess. Reverse charge accounts match only ledgers named for reverse charge.
- After a cancellation the Sync Log status stays Synced; **Last Result** records the cancellation.

## Development

```bash
bench --site your-test-site set-config allow_tests true
bench --site your-test-site run-tests --app tally_connector
```

The tests are in [`tally_connector/tally_connector/tests`](tally_connector/tally_connector/tests). They run against a fake Tally built from responses captured from a real TallyPrime, so no Tally is needed.

This app uses [pre-commit](https://pre-commit.com/#installation) for ruff, eslint and prettier:

```bash
cd apps/tally_connector
pre-commit install
```

## License

[MIT](license.txt)
