"""API tests (stdlib unittest):  python -m unittest -v test_app"""
import os
import tempfile
import unittest
from contextlib import closing
from datetime import date, timedelta

_tmp = tempfile.mkdtemp()
os.environ["PHARMACY_DB"] = os.path.join(_tmp, "test.db")

import app as pharmacy  # noqa: E402


def iso(days):
    return (date.today() + timedelta(days=days)).isoformat()


class PharmacyTests(unittest.TestCase):
    def setUp(self):
        if os.path.exists(pharmacy.DB_PATH):
            os.remove(pharmacy.DB_PATH)
        pharmacy.init_db()
        self.c = pharmacy.app.test_client()
        self.a = self.post("/api/branches", {"code": "A1", "name": "Alpha"}).get_json()["id"]
        self.b = self.post("/api/branches", {"code": "B1", "name": "Beta"}).get_json()["id"]
        self.sup = self.post("/api/suppliers", {"name": "Sup"}).get_json()["id"]
        self.para = self.product("PARA", "Paracetamol", "OTC", gst=5)
        self.abx = self.product("ABX", "Azithro", "H", gst=5)
        self.alp = self.product("ALP", "Alprazolam", "H1", gst=5)

    def post(self, url, data=None, **kw):
        return self.c.post(url, json=data or {}, **kw)

    def product(self, sku, name, schedule, gst=5):
        r = self.post("/api/products", {"sku": sku, "name": name, "schedule": schedule, "gst_rate": gst,
                                        "reorder_level": 10, "reorder_qty": 50})
        self.assertEqual(r.status_code, 201, r.get_json())
        return r.get_json()["id"]

    def batch(self, branch, product, batch_no, days, qty, mrp=100.0):
        with closing(pharmacy.connect()) as db:
            db.execute("INSERT INTO batches (product_id, branch_id, batch_no, expiry_date, mrp, purchase_price,"
                       " qty_on_hand) VALUES (?,?,?,?,?,?,?)",
                       (product, branch, batch_no, iso(days), mrp, mrp * 0.7, qty))
            return db.execute("SELECT id FROM batches WHERE batch_no=? AND branch_id=? AND product_id=?",
                              (batch_no, branch, product)).fetchone()[0]

    def qty(self, batch_id):
        with closing(pharmacy.connect()) as db:
            return db.execute("SELECT qty_on_hand FROM batches WHERE id=?", (batch_id,)).fetchone()[0]

    # ---------------------------------------------------------------- FEFO / expiry
    def test_fefo_sells_earliest_expiry_first_and_skips_expired(self):
        old = self.batch(self.a, self.para, "OLD", -5, 50)           # expired
        soon = self.batch(self.a, self.para, "SOON", 30, 5, mrp=100)
        late = self.batch(self.a, self.para, "LATE", 400, 50, mrp=100)
        r = self.post("/api/sales", {"branch_id": self.a, "items": [{"product_id": self.para, "qty": 8}]})
        self.assertEqual(r.status_code, 201, r.get_json())
        items = {i["batch_no"]: i["qty"] for i in r.get_json()["items"]}
        self.assertEqual(items, {"SOON": 5, "LATE": 3})
        self.assertEqual((self.qty(old), self.qty(soon), self.qty(late)), (50, 0, 47))

    def test_cannot_sell_expired_stock_even_if_batch_chosen(self):
        old = self.batch(self.a, self.para, "OLD", -1, 50)
        r = self.post("/api/sales", {"branch_id": self.a, "items": [{"product_id": self.para, "qty": 1}]})
        self.assertEqual(r.status_code, 409)
        r = self.post("/api/sales", {"branch_id": self.a,
                                     "items": [{"product_id": self.para, "qty": 1, "batch_id": old}]})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.qty(old), 50)

    def test_insufficient_stock_rolls_back_whole_bill(self):
        p = self.batch(self.a, self.para, "P1", 100, 5)
        x = self.batch(self.a, self.abx, "A1", 100, 1)
        r = self.post("/api/sales", {"branch_id": self.a, "doctor_name": "Dr X", "doctor_reg_no": "R1",
                                     "customer_name": "P", "items": [{"product_id": self.para, "qty": 3},
                                                                     {"product_id": self.abx, "qty": 2}]})
        self.assertEqual(r.status_code, 409)
        self.assertEqual((self.qty(p), self.qty(x)), (5, 1))

    def test_same_product_on_two_lines_cannot_oversell(self):
        p = self.batch(self.a, self.para, "P1", 100, 5)
        r = self.post("/api/sales", {"branch_id": self.a, "items": [{"product_id": self.para, "qty": 3},
                                                                    {"product_id": self.para, "qty": 3}]})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.qty(p), 5)

    # ---------------------------------------------------------------- GST
    def test_gst_is_extracted_from_mrp_with_cgst_sgst_split(self):
        self.batch(self.a, self.para, "P1", 100, 20, mrp=105.0)
        s = self.post("/api/sales", {"branch_id": self.a, "items": [{"product_id": self.para, "qty": 2}]}).get_json()
        self.assertEqual(s["gross"], 210.0)
        self.assertEqual(s["taxable"], 200.0)             # 210 / 1.05
        self.assertEqual(round(s["cgst"] + s["sgst"], 2), 10.0)
        self.assertEqual(s["cgst"], 5.0)
        self.assertEqual(s["total"], 210.0)
        self.assertTrue(s["invoice_no"].startswith("INV/A1/"))

    def test_discount_and_round_off(self):
        self.batch(self.a, self.para, "P1", 100, 20, mrp=33.33)
        s = self.post("/api/sales", {"branch_id": self.a,
                                     "items": [{"product_id": self.para, "qty": 3, "discount_pct": 10}]}).get_json()
        net = round(33.33 * 3 * 0.9, 2)
        self.assertAlmostEqual(s["total"] - s["round_off"], net, places=2)
        self.assertEqual(s["total"], round(s["total"]))

    # ---------------------------------------------------------------- Rx / controlled
    def test_prescription_drug_requires_prescriber(self):
        self.batch(self.a, self.abx, "A1", 100, 10)
        r = self.post("/api/sales", {"branch_id": self.a, "items": [{"product_id": self.abx, "qty": 1}]})
        self.assertEqual(r.status_code, 422)
        ok = self.post("/api/sales", {"branch_id": self.a, "customer_name": "Ravi", "doctor_name": "Dr S",
                                      "doctor_reg_no": "KMC-1", "items": [{"product_id": self.abx, "qty": 1}]})
        self.assertEqual(ok.status_code, 201)

    def test_controlled_drug_needs_address_rx_and_writes_register(self):
        b = self.batch(self.a, self.alp, "C1", 100, 10)
        base = {"branch_id": self.a, "customer_name": "Anita", "doctor_name": "Dr M", "doctor_reg_no": "KMC-9",
                "items": [{"product_id": self.alp, "qty": 2}]}
        self.assertEqual(self.post("/api/sales", base).status_code, 422)
        full = {**base, "patient_address": "12 Jayanagar", "prescription_no": "RX-1"}
        s = self.post("/api/sales", full, headers={"X-Actor": "Pharm"}).get_json()
        reg = self.c.get(f"/api/controlled-register?branch_id={self.a}").get_json()
        self.assertEqual(len(reg), 1)
        self.assertEqual((reg[0]["entry_type"], reg[0]["qty"], reg[0]["balance_after"]), ("SALE", -2, 8))
        self.assertEqual((reg[0]["patient_name"], reg[0]["patient_address"], reg[0]["actor"]),
                         ("Anita", "12 Jayanagar", "Pharm"))
        # void restores stock and logs a RETURN
        v = self.post(f"/api/sales/{s['id']}/void", {"reason": "wrong patient"})
        self.assertEqual(v.status_code, 200)
        self.assertEqual(self.qty(b), 10)
        reg = self.c.get(f"/api/controlled-register?branch_id={self.a}").get_json()
        self.assertEqual((reg[0]["entry_type"], reg[0]["balance_after"]), ("RETURN", 10))
        self.assertEqual(self.post(f"/api/sales/{s['id']}/void", {"reason": "again"}).status_code, 409)

    def test_non_controlled_sales_do_not_touch_register(self):
        self.batch(self.a, self.para, "P1", 100, 10)
        self.post("/api/sales", {"branch_id": self.a, "items": [{"product_id": self.para, "qty": 1}]})
        self.assertEqual(self.c.get(f"/api/controlled-register?branch_id={self.a}").get_json(), [])

    def test_register_csv_export(self):
        self.batch(self.a, self.alp, "C1", 100, 10)
        r = self.c.get(f"/api/controlled-register?branch_id={self.a}&format=csv")
        self.assertEqual(r.mimetype, "text/csv")
        self.assertTrue(r.get_data(as_text=True).startswith("ts,product_name"))

    # ---------------------------------------------------------------- purchasing
    def make_po(self, qty=100):
        po = self.post("/api/purchase-orders", {"branch_id": self.a, "supplier_id": self.sup,
                                                "items": [{"product_id": self.alp, "qty": qty, "rate": 20}]})
        self.assertEqual(po.status_code, 201, po.get_json())
        return po.get_json()

    def test_po_partial_then_full_receipt_creates_batches_gst_and_register(self):
        po = self.make_po(100)
        item = po["items"][0]["id"]
        exp = (date.today() + timedelta(days=400)).strftime("%Y-%m")
        r = self.post(f"/api/purchase-orders/{po['id']}/receive", {"supplier_invoice_no": "S-1", "items": [
            {"po_item_id": item, "qty": 60, "batch_no": "N1", "expiry_date": exp, "mrp": 40, "purchase_price": 20}]})
        self.assertEqual(r.status_code, 201, r.get_json())
        self.assertEqual(r.get_json()["purchase_order"]["status"], "partial")
        r = self.post(f"/api/purchase-orders/{po['id']}/receive", {"items": [
            {"po_item_id": item, "qty": 40, "batch_no": "N1", "expiry_date": exp, "mrp": 40, "purchase_price": 20}]})
        self.assertEqual(r.get_json()["purchase_order"]["status"], "received")
        with closing(pharmacy.connect()) as db:
            self.assertEqual(db.execute("SELECT qty_on_hand FROM batches WHERE batch_no='N1'").fetchone()[0], 100)
        reg = self.c.get(f"/api/controlled-register?branch_id={self.a}").get_json()
        self.assertEqual([x["entry_type"] for x in reg], ["RECEIPT", "RECEIPT"])
        self.assertEqual(reg[0]["balance_after"], 100)
        g = self.c.get(f"/api/reports/gst-summary?branch_id={self.a}").get_json()
        self.assertEqual(g["input"][0]["taxable"], 2000.0)
        self.assertEqual(g["input"][0]["tax"], 100.0)

    def test_receiving_rejects_over_receipt_expired_and_expiry_mismatch(self):
        po = self.make_po(10)
        item = po["items"][0]["id"]
        exp = (date.today() + timedelta(days=400)).strftime("%Y-%m")
        url = f"/api/purchase-orders/{po['id']}/receive"
        mk = lambda **k: {"items": [{"po_item_id": item, "qty": 5, "batch_no": "N1", "expiry_date": exp, "mrp": 9, **k}]}
        self.assertEqual(self.post(url, mk(qty=11)).status_code, 409)
        self.assertEqual(self.post(url, mk(expiry_date="2020-01")).status_code, 422)
        self.assertEqual(self.post(url, mk()).status_code, 201)
        other = (date.today() + timedelta(days=800)).strftime("%Y-%m")
        self.assertEqual(self.post(url, mk(expiry_date=other)).status_code, 409)   # same batch, different expiry

    def test_month_expiry_means_last_day_of_month(self):
        self.assertEqual(pharmacy.parse_expiry("2027-02"), "2027-02-28")
        self.assertEqual(pharmacy.parse_expiry("2028-02"), "2028-02-29")

    def test_cancel_po_only_when_nothing_received(self):
        po = self.make_po(10)
        self.assertEqual(self.post(f"/api/purchase-orders/{po['id']}/cancel").status_code, 200)
        self.assertEqual(self.post(f"/api/purchase-orders/{po['id']}/cancel").status_code, 409)

    # ---------------------------------------------------------------- transfers
    def test_transfer_moves_batches_fefo_and_keeps_register_balanced(self):
        s1 = self.batch(self.a, self.alp, "S1", 40, 6)
        s2 = self.batch(self.a, self.alp, "S2", 300, 10)
        t = self.post("/api/transfers", {"from_branch_id": self.a, "to_branch_id": self.b,
                                         "items": [{"product_id": self.alp, "qty": 8}]})
        self.assertEqual(t.status_code, 201, t.get_json())
        t = t.get_json()
        self.assertEqual({i["batch_no"]: i["qty"] for i in t["items"]}, {"S1": 6, "S2": 2})
        self.assertEqual((self.qty(s1), self.qty(s2)), (0, 8))
        with closing(pharmacy.connect()) as db:   # nothing at destination until received
            self.assertEqual(db.execute("SELECT COUNT(*) FROM batches WHERE branch_id=?", (self.b,)).fetchone()[0], 0)
        r = self.post(f"/api/transfers/{t['id']}/receive")
        self.assertEqual(r.status_code, 200)
        with closing(pharmacy.connect()) as db:
            got = dict(db.execute("SELECT batch_no, qty_on_hand FROM batches WHERE branch_id=?", (self.b,)).fetchall())
        self.assertEqual(got, {"S1": 6, "S2": 2})
        self.assertEqual(self.post(f"/api/transfers/{t['id']}/receive").status_code, 409)
        reg_b = self.c.get(f"/api/controlled-register?branch_id={self.b}").get_json()
        self.assertEqual(reg_b[0]["balance_after"], 8)

    def test_transfer_cancel_returns_stock_and_same_branch_rejected(self):
        s1 = self.batch(self.a, self.para, "S1", 100, 10)
        t = self.post("/api/transfers", {"from_branch_id": self.a, "to_branch_id": self.b,
                                         "items": [{"product_id": self.para, "qty": 4}]}).get_json()
        self.assertEqual(self.qty(s1), 6)
        self.post(f"/api/transfers/{t['id']}/cancel")
        self.assertEqual(self.qty(s1), 10)
        bad = self.post("/api/transfers", {"from_branch_id": self.a, "to_branch_id": self.a,
                                           "items": [{"product_id": self.para, "qty": 1}]})
        self.assertEqual(bad.status_code, 400)

    def test_transfer_cannot_send_expired_or_more_than_available(self):
        self.batch(self.a, self.para, "OLD", -3, 10)
        r = self.post("/api/transfers", {"from_branch_id": self.a, "to_branch_id": self.b,
                                         "items": [{"product_id": self.para, "qty": 1}]})
        self.assertEqual(r.status_code, 409)

    # ---------------------------------------------------------------- alerts & ops
    def test_alerts_reorder_and_near_expiry_setting(self):
        self.batch(self.a, self.para, "EXP", -2, 4)
        self.batch(self.a, self.para, "NEAR", 20, 3)
        self.batch(self.b, self.para, "OTHER", 200, 99)
        al = self.c.get(f"/api/alerts?branch_id={self.a}").get_json()
        self.assertEqual([x["batch_no"] for x in al["expired"]], ["EXP"])
        self.assertEqual([x["batch_no"] for x in al["near_expiry"]], ["NEAR"])
        low = {x["product_id"]: x for x in al["low_stock"]}
        self.assertEqual(low[self.para]["qty_valid"], 3)                 # expired stock not counted
        self.assertEqual(low[self.para]["available_elsewhere"][0]["qty"], 99)
        self.post("/api/settings", {})  # wrong method guard
        self.c.put("/api/settings", json={"near_expiry_days": 10})
        al = self.c.get(f"/api/alerts?branch_id={self.a}").get_json()
        self.assertEqual(al["near_expiry"], [])

    def test_open_po_suppresses_reorder_suggestion(self):
        self.post("/api/purchase-orders", {"branch_id": self.a, "supplier_id": self.sup,
                                           "items": [{"product_id": self.para, "qty": 100}]})
        ids = [x["product_id"] for x in self.c.get(f"/api/reorder-suggestions?branch_id={self.a}").get_json()]
        self.assertNotIn(self.para, ids)
        self.assertIn(self.abx, ids)

    def test_writeoff_and_adjust(self):
        b = self.batch(self.a, self.alp, "C1", -10, 7)
        self.assertEqual(self.post(f"/api/batches/{b}/adjust", {"delta": -9, "reason": "x"}).status_code, 409)
        self.assertEqual(self.post(f"/api/batches/{b}/adjust", {"delta": -2, "reason": "breakage"}).status_code, 200)
        r = self.post(f"/api/batches/{b}/writeoff", {"reason": "Expired"})
        self.assertEqual(r.get_json()["written_off"], 5)
        self.assertEqual(self.qty(b), 0)
        types = [x["entry_type"] for x in self.c.get(f"/api/controlled-register?branch_id={self.a}").get_json()]
        self.assertEqual(types, ["DESTROY", "ADJUST"])
        self.assertEqual(self.post(f"/api/batches/{b}/writeoff", {"reason": "again"}).status_code, 409)

    def test_validation_errors_are_clean_400s(self):
        self.assertEqual(self.post("/api/sales", {"branch_id": self.a, "items": []}).status_code, 400)
        self.assertEqual(self.post("/api/sales", {"branch_id": self.a, "items": [{"product_id": self.para, "qty": 0}]}).status_code, 400)
        self.assertEqual(self.post("/api/products", {"sku": "X", "name": "Y", "schedule": "Z"}).status_code, 400)
        self.assertEqual(self.post("/api/products", {"sku": "PARA", "name": "dup"}).status_code, 409)
        self.assertEqual(self.c.post("/api/sales", data="nope", content_type="application/json").status_code, 400)

    def test_reports_run(self):
        self.batch(self.a, self.para, "P1", 100, 20)
        self.post("/api/sales", {"branch_id": self.a, "items": [{"product_id": self.para, "qty": 2}]})
        s = self.c.get(f"/api/reports/sales-summary?branch_id={self.a}").get_json()
        self.assertEqual(s["days"][0]["invoices"], 1)
        v = self.c.get("/api/reports/valuation").get_json()
        self.assertEqual(v[0]["units"], 18)
        self.assertEqual(self.c.get(f"/api/reports/movements?branch_id={self.a}").status_code, 200)


if __name__ == "__main__":
    unittest.main()
