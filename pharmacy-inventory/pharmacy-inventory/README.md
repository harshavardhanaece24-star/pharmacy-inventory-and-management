# PharmaStock – pharmacy inventory management (multi-branch)

Python (Flask + SQLite) backend and a single-file HTML/JS front end. No build step, no CDN, works offline.

## Run
```bash
pip install -r requirements.txt
python seed.py          # optional demo data (3 branches, 24 products, alerts, sample sales)
python app.py           # http://127.0.0.1:5000
python -m unittest -v test_app    # 22 API tests
```
Use `python seed.py --reset` to wipe and reload the demo data. Database file: `pharmacy.db` (override with `PHARMACY_DB`).

## What it does
| Area | Behaviour |
|---|---|
| Batch & expiry | Stock is held per batch per branch. Sales allocate earliest-expiry-first (FEFO); expired batches can never be sold or transferred. Expiry entered as `YYYY-MM` means the last day of that month. Dashboard shows expired / near-expiry (configurable window) / low stock, with write-off. |
| Purchases | Purchase orders → goods receipt (GRN) with batch, expiry, MRP, cost. Partial receipts, over-receipt and already-expired batches are rejected. Low-stock items ignore quantities already on open POs. |
| Billing & GST | MRP is GST-inclusive; tax is extracted per line at the product's GST rate and split CGST/SGST. Line discounts, round-off, printable invoice, void (restores stock). |
| Prescriptions | Schedule H/H1/X/NDPS sales require patient + prescriber name and registration no. H1/X/NDPS also require patient address and prescription no. |
| Controlled register | Every H1/X/NDPS receipt, sale, return, transfer, adjustment and destruction is written automatically with a running balance. CSV export. |
| Transfers | Source stock leaves immediately (FEFO), destination confirms receipt and gets the same batch numbers/expiries. Cancel returns stock. |
| Reports | Sales by day, top products, indicative GST output vs input, stock valuation, stock movement ledger. |

## Before real use
- **No login or roles.** The "Pharmacist / user" box only stamps entries (`X-Actor` header). Put it behind authentication (and HTTPS) before multi-user use.
- **GST rates are per product.** Seed rates are examples; set each product's HSN and rate from the current GST notification. The GST report is a summary, not a return.
- **Register format.** The register captures the data fields commonly required for Schedule H1 (patient, address, prescriber, drug, quantity, date) with 3-year-minimum retention noted in the UI. Confirm the exact format, retention and NDPS requirements with your drug inspector / licence conditions.
- Flask's built-in server is for development; use gunicorn/waitress for production, and back up `pharmacy.db`.
- Not included: returns to supplier, credit/ledger accounts, barcode scanning, user management.

## API
All endpoints are under `/api` (JSON). Key ones: `GET /stock`, `/alerts`, `/reorder-suggestions`, `POST /sales`, `/sales/<id>/void`, `/purchase-orders`, `/purchase-orders/<id>/receive`, `/transfers`, `/transfers/<id>/receive`, `GET /controlled-register?format=csv`, `/reports/*`. Most reads take `?branch_id=`.
