"""Offline regression tests for hosted checkout and commercial exports."""
import io
import tempfile
import unittest
from unittest.mock import Mock, patch
from pathlib import Path
import server as app

np = app.nowpay


class Checkout(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.h = Mock(wfile=io.BytesIO())
        self.user = {"id": 12}
        self.body = {}
        self.products = {}
        for key in ("sleep_week", "sleep_month", "sleep_year", "sleep_lifetime",
                    "pro_once", "pro_pack10", "pro_month", "pro_year"):
            quantity = key in ("pro_once", "pro_pack10")
            pid = "pack" if quantity else ("buy" if key == "sleep_lifetime" else key.split("_")[0])
            self.products[key] = dict(out_product_id=pid, sku_id=key,
                                      billing_mode="QUANTITY" if quantity else "ONE_TIME")
        self.balance = 0
        self.plan = None
        self.paid = False
        self.addCleanup(patch.stopall)
        patch.multiple(np, ENABLED=True, ORDERS_FILE=str(Path(tmp.name)/"orders.json"),
                       products_config=lambda: self.products, callback_url=lambda: "",
                       _call=self.gateway, quota_verify=self.consume).start()
        patch.multiple(app, current_user=lambda h: self.user, read_body=lambda h: self.body,
                       map_client_tracks=lambda items: [1], render=lambda *a: ([], 1),
                       _free_quota_keys=lambda *a: ([], {})).start()
        patch.multiple(app.auth_db, list_entitlements=lambda uid: {},
                       peek_free_quota=lambda *a: {"left": 0},
                       consume_entitlement=lambda *a: False).start()
        patch.object(app.executor, "write_wav", lambda buf,*a: buf.write(b"RIFF")).start()

    def gateway(self, method, biz):
        if method == np.M_PURCHASE:
            return dict(code="10000", purchase_url="https://example.invalid")
        if method == np.M_PURCHASE_QUERY:
            return dict(code="10000", purchase_status="SUCCESS" if self.paid else "WAIT_PAY")
        if method == np.M_CONSULT:
            return dict(code="10000", decision="ALLOW" if self.plan == biz["out_product_id"] else "DENY")
        if method == np.M_QUOTA_QUERY:
            return dict(code="10000", remaining=self.balance)
        self.fail(method)

    def consume(self, buyer, key, amount, *args, **kwargs):
        self.assertEqual((buyer, amount), ("12", 1))
        self.assertGreater(self.balance, 0)
        self.balance -= 1
        return dict(code="10000")

    def get(self, path):
        self.h.path = path
        app.Handler._handle_get(self.h, path.split("?")[0])
        return self.h.send_json.call_args.args

    def test_checkout(self):
        for key, info in self.products.items():
            with self.subTest(key=key):
                self.body = {"product_id": key}
                self.paid = False
                app.Handler._handle_post(self.h, "/api/pay/create")
                url = "/api/nowpay/order?order=" + self.h.send_json.call_args.args[0]["order_id"]
                self.user["id"] = 13
                self.assertEqual(self.get(url)[1], 404)
                self.user["id"] = 12
                self.plan = info["out_product_id"]
                self.balance = {"pro_once": 1, "pro_pack10": 10}.get(key, 0)
                self.assertFalse(self.get(url)[0]["paid"])  # existing rights before renewal
                self.paid = True
                result = self.get(url)[0]
                self.assertTrue(result["paid"] and result["active"])
                self.assertEqual(result["product"], key)
                ent = self.get("/api/entitlement")[0]
                self.assertEqual(ent["quota"]["catalog_lifetime"], key == "sleep_lifetime")
                self.assertEqual(ent["quota"]["unlimited"], not self.balance)
                self.assertEqual(ent["entitlements"].get("commercial_quota", {}).get("quota", 0), self.balance)
                self.assertEqual("commercial" in ent["entitlements"], self.plan == "pro")

    def test_export(self):
        for seconds in (60, 180, 300, 900, 1800):
            with self.subTest(seconds=seconds):
                self.body = dict(items=[{}], seconds=seconds)
                self.balance = 1
                with patch.object(app, "render", side_effect=ValueError):
                    with self.assertRaises(ValueError):
                        app.Handler._handle_post(self.h, "/api/export_commercial")
                self.assertEqual(self.balance, 1)
                app.Handler._handle_post(self.h, "/api/export_commercial")
                self.h.send_response.assert_called_with(200)
                self.assertEqual(self.balance, 0)
                app.Handler._handle_post(self.h, "/api/export_commercial")
                self.assertEqual(self.h.send_json.call_args.args[1], 402)

    def test_export_invalid_duration_no_deduct(self):
        for bad in (30, 0, 1801, "bad", True):
            with self.subTest(bad=bad):
                self.body = dict(items=[{}], seconds=bad)
                self.balance = 2
                app.Handler._handle_post(self.h, "/api/export_commercial")
                self.assertEqual(self.h.send_json.call_args.args[1], 400)
                self.assertEqual(self.balance, 2)

    def test_seamless_base_and_streaming_wav_extension(self):
        import os
        import struct
        import wave

        for mins in range(1, 31):
            target = mins * 60
            base = app._pick_seamless_base_seconds(target)
            self.assertGreater(base, 0)
            self.assertLessEqual(base, 300)
            self.assertEqual(target % base, 0, f"target={target} not divisible by base={base}")

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        wav_path = os.path.join(tmp.name, "base_2s.wav")
        sr = 8000
        channels = 2
        frames_2s = sr * 2
        with wave.open(wav_path, "wb") as wf:
            wf.setnchannels(channels)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            pcm = b"".join(
                struct.pack("<hh", i % 1000, -(i % 1000)) for i in range(frames_2s)
            )
            wf.writeframes(pcm)

        sent = {}
        buf = io.BytesIO()
        handler = Mock(wfile=buf)
        handler.send_header.side_effect = lambda k, v: sent.__setitem__(k, v)
        app._stream_temp_wav_and_delete(handler, wav_path, "ext.wav", "YX-TEST", target_seconds=10)
        handler.send_response.assert_called_with(200)
        self.assertFalse(os.path.exists(wav_path))
        payload = buf.getvalue()
        self.assertEqual(len(payload), int(sent["Content-Length"]))
        with wave.open(io.BytesIO(payload), "rb") as wf:
            self.assertEqual(wf.getnchannels(), 2)
            self.assertEqual(wf.getsampwidth(), 2)
            self.assertEqual(wf.getframerate(), sr)
            self.assertEqual(wf.getnframes(), sr * 10)

    def test_qr_html_fallback(self):
        import base64
        class _FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, n=-1): return b"<html>blocked by hotlink</html>"

        def _fake_purchase(method, biz):
            if method == np.M_PURCHASE:
                return dict(
                    code="10000",
                    purchase_url="alipays://platformapi/startapp?appId=2021000",
                    purchase_qr_code="https://mobilecodec.alipay.com/show.htm?code=abc",
                )
            return self.gateway(method, biz)

        self.body = {"product_id": "sleep_month"}
        with patch.object(np, "_call", _fake_purchase), \
             patch.object(app.urllib.request, "urlopen", return_value=_FakeResp()):
            app.Handler._handle_post(self.h, "/api/pay/create")
        res = self.h.send_json.call_args.args[0]
        self.assertTrue(res.get("ok"))
        qr = res.get("qr_code", "")
        if qr.startswith("data:image/"):
            b64 = qr.split(",", 1)[1]
            raw = base64.b64decode(b64)
            self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n") or raw.startswith(b"\xff\xd8"))
            self.assertNotIn(b"<html", raw)
        else:
            self.assertEqual(qr, "https://mobilecodec.alipay.com/show.htm?code=abc")

    def test_emoji_username_validation_and_auth(self):
        auth_db = app.auth_db
        valid_names = ["夜息🌙", "🌙✨", "sleep_🎧", "❤️✨", "👨‍👩‍👧hi", "👍🏻ok"]
        invalid_names = ["🌙", "\u200d\ufe0f", "a b", "a/b", "bad<tag>", "🌙" * 33]
        for name in valid_names:
            with self.subTest(valid=name):
                self.assertTrue(auth_db.valid_username(name))
        for name in invalid_names:
            with self.subTest(invalid=name):
                self.assertFalse(auth_db.valid_username(name))

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        orig_dir, orig_path, orig_rounds = auth_db.DATA_DIR, auth_db.DB_PATH, auth_db.PBKDF2_ROUNDS
        try:
            auth_db.DATA_DIR = tmp.name
            auth_db.DB_PATH = str(Path(tmp.name) / "users.db")
            auth_db.PBKDF2_ROUNDS = 1000
            auth_db.init_db()
            for name in ("夜息🌙", "👨‍👩‍👧hi"):
                ok, msg = auth_db.register(name, "Password123!")
                self.assertTrue(ok, (name, msg))
                user, lmsg = auth_db.login(name, "Password123!")
                self.assertIsNotNone(user, (name, lmsg))
                self.assertEqual(user["username"], name)
            ok_bad, _ = auth_db.register("🌙", "Password123!")
            self.assertFalse(ok_bad)
        finally:
            auth_db.DATA_DIR, auth_db.DB_PATH, auth_db.PBKDF2_ROUNDS = orig_dir, orig_path, orig_rounds
