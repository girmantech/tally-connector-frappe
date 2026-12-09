<div align="center">

# Tally Connector

**ERPNext and TallyPrime in step, without double entry.**

Send masters and vouchers from ERPNext to Tally, verify what Tally actually saved, and bring Tally payments back, for businesses that run on both.

![Frappe v16](https://img.shields.io/badge/Frappe-v16-0089FF)
![ERPNext v16](https://img.shields.io/badge/ERPNext-v16-0089FF)

</div>

![Tally Connector workspace](.github/screenshots/workspace.jpg)

## One invoice, both systems

<table>
<tr>
<td width="50%" valign="top">
<b>Purchase Invoice in ERPNext</b><br/><br/>
<img src=".github/screenshots/erpnext-purchase-invoice.png" alt="Purchase Invoice in ERPNext with CGST and SGST"/>
</td>
<td width="50%" valign="top">
<b>The same voucher in TallyPrime</b><br/><br/>
<img src=".github/screenshots/tally-purchase-voucher.png" alt="Matching Purchase voucher in TallyPrime"/>
</td>
</tr>
</table>

## What it syncs

| Data | Direction | Trigger |
| --- | --- | --- |
| Supplier, Customer | ERPNext to Tally | When a document needs them, or Sync to Tally on the form |
| Item, Item Group, UOM | ERPNext to Tally | When a document needs them, or Sync to Tally on the form |
| Sales Invoice, Credit Note | ERPNext to Tally | Submit and cancel |
| Purchase Invoice, Debit Note | ERPNext to Tally | Submit and cancel |
| Payment Entry (Pay) | ERPNext to Tally | Submit and cancel |
| Payments and receipts made in Tally | Tally to ERPNext | Every 10 minutes, or on demand |
| Ledgers, groups, godowns, currencies, voucher types | Tally to ERPNext | Daily discovery, or on demand, used for mapping |

Each document has one direction, set in **Tally Settings**.

### What it handles

- **GST.** CGST, SGST and IGST on rate-wise Tally ledgers ("CGST Sales @ 9%"), with the party's GST details on the voucher. India Compliance is used when installed.
- **Foreign currency.** Invoices and payments in USD or any currency Tally knows, posted at the document's exchange rate.
- **Your Tally setup.** Custom voucher types, Manual or automatic numbering, the voucher number and Reference No. of your choice, godowns and batches.
- **Masters already in Tally.** A party, item or unit is looked up in Tally first and linked when found. Whether a missing one is created is your choice: always, never, or only for masters created after your go-live date.
- **Several companies.** One ERPNext site can serve several Tally companies, routed by ERPNext company.
- **Checking the books.** The Tally Balance Comparison report sets each party's balance in ERPNext beside its balance in Tally, by party or bill by bill.

## Why it is safe to run on live books

- **Every voucher is verified.** After Tally accepts a voucher, the connector reads it back and compares ledgers, amounts and batches with what was sent. A voucher that differs is not marked Synced.
- **Tally matches the ERPNext ledger.** Stock lines use Stock Ledger values, so the voucher ties to ERPNext's GL entries, including valuation taxes.
- **GST mistakes are refused.** A CGST row mapped to an IGST ledger, or any other mismatch of duty, stops the push with a clear message. Fix the mapping and retry.
- **Cancellation follows.** Cancelling in ERPNext cancels the same voucher in Tally.
- **Outages are handled.** Failed pushes retry on a schedule. When the gateway is down, a circuit breaker holds the queue, so a batch of documents does not produce a batch of alerts.
- **Errors say what to fix.** A refusal names the cause, for example a voucher type that numbers by hand and got no number, or a master that has to be mapped first.
- **Everything is on record.** Each document has a Sync Log with its status, Tally identifiers, the XML exchanged and an event history.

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
    C->>C: Compare with what was sent
    C->>E: Mark Synced, or Failed with the reason
    end

    rect rgba(0, 170, 100, 0.08)
    Note over E,T: Pull, every 10 minutes
    C->>T: Ask for payment and receipt vouchers
    T-->>C: Payments and receipts made in Tally
    C->>E: Create Payment Entry
    end
```

The connector talks to Tally's XML gateway over HTTP, on the local network or through a tunnel when ERPNext cannot reach the Tally machine directly. One ERPNext site can serve several Tally companies, with work routed by ERPNext company.

### ERPNext on Frappe Cloud

TallyPrime runs on a computer in your office, and a site on Frappe Cloud cannot reach it directly. Expose Tally's gateway through a tunnel (for example Cloudflare Tunnel or ngrok) and use the tunnel's HTTPS address as the Tally Base URL. A public address must use HTTPS and edge authentication (Basic Auth or a custom header), which Tally Settings asks for. Keep the Tally computer on and the company open while ERPNext syncs.

## Screens

<table>
<tr>
<td width="50%" valign="top">
<b>Connection</b><br/>Point the app at the gateway and test it from the form.<br/><br/>
<img src=".github/screenshots/settings-connection.jpg" alt="Tally Settings connection tab"/>
</td>
<td width="50%" valign="top">
<b>Sync rules</b><br/>Choose which documents move, and in which direction.<br/><br/>
<img src=".github/screenshots/settings-documents.jpg" alt="Tally Settings sync rules"/>
</td>
</tr>
<tr>
<td width="50%" valign="top">
<b>Ledger mapping</b><br/>Map accounts by hand, with Auto-Match, or through CSV.<br/><br/>
<img src=".github/screenshots/ledger-map.jpg" alt="Tally Ledger Map"/>
</td>
<td width="50%" valign="top">
<b>On the document</b><br/>Open the log or push again from the Tally menu.<br/><br/>
<img src=".github/screenshots/purchase-invoice-menu.jpg" alt="Tally menu on a Purchase Invoice"/>
</td>
</tr>
<tr>
<td width="50%" valign="top">
<b>Sync Log</b><br/>See what reached Tally at a glance.<br/><br/>
<img src=".github/screenshots/sync-log-list.jpg" alt="Tally Sync Log list"/>
</td>
<td width="50%" valign="top">
<b>One document, in full</b><br/>Status, Tally's identifiers, payload, XML and history.<br/><br/>
<img src=".github/screenshots/sync-log-detail.jpg" alt="Tally Sync Log detail"/>
</td>
</tr>
</table>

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

## Known limitations

These are known and planned. In each case the connector refuses or skips with a message; it does not post a wrong voucher, except where noted.

- **Not synced yet:** Stock Entry, Journal Entry, Delivery Note and Purchase Receipt. A return made through a Delivery Note or Purchase Receipt is refused; a Credit or Debit Note with stock items must have Update Stock on.
- **Payments from Tally:** a payment against a bill must match a submitted ERPNext invoice. Supplier advances and on-account payments are not imported yet; a customer receipt with no bill comes in as an unallocated advance. Party journals and vouchers with several parties are not imported yet. Bank charges deducted from a receipt are imported as a deduction.
- **One voucher type per document.** A Sync Rule names one Tally voucher type for, say, all Purchase Invoices. A business that uses different types (for example one for imports and one for expenses) gets one of them.
- **A party that is both customer and supplier on one Tally ledger.** Receipts from a ledger that sits under Sundry Creditors are skipped, and the balance report shows its Tally balance on the supplier row only.
- **Bill names Tally already holds.** If the party already has a bill with the same name in Tally, Tally adds the new invoice to that bill (it turns New Ref into Agst Ref) without an error. Use invoice numbers that are unique for the party.
- **One site per Tally company.** Voucher identity comes from the Tally company and the document name, so two sites producing the same document name overwrite each other's voucher in Tally. Resetting a naming series has the same effect.
- **Exports with GST paid in a foreign currency.** ERPNext adds the GST to the invoice's foreign-currency total, while Tally keeps the bill at the goods value. After the customer pays, ERPNext shows the GST part as outstanding and the balance report shows the difference.
- **Not tested:** cess. Reverse charge accounts are matched only to ledgers named for reverse charge.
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
