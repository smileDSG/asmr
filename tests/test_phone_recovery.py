"""End-to-end tests for phone identity binding, recovery-code claim, password reset, and admin bind."""

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.join(BASE, "backend")
sys.path.insert(0, BASE)
sys.path.insert(0, BACKEND_DIR)


def _find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http(url, method="GET", body=None, headers=None):
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            return err.code, json.loads(raw)
        except Exception:
            return err.code, {"_raw": raw}


def run_suite():
    tmpdir = tempfile.mkdtemp(prefix="yexi_phone_rec_test_")
    db_path = os.path.join(tmpdir, "users.db")
    port = _find_free_port()
    base = f"http://127.0.0.1:{port}"
    admin_tok = "test-admin-secret-123"

    launcher = os.path.join(tmpdir, "run_test_server.py")
    with open(launcher, "w", encoding="utf-8") as f:
        f.write(
            f"""
import os, sys, runpy
sys.path.insert(0, {repr(BASE)})
sys.path.insert(0, {repr(BACKEND_DIR)})
import auth_db, rate_limit
auth_db.DATA_DIR = {repr(tmpdir)}
auth_db.DB_PATH = {repr(db_path)}
auth_db.init_db()
rate_limit.RULES["auth"] = (60, 200)
os.environ["PORT"] = {repr(str(port))}
os.environ["YEXI_PAY_MODE"] = "mock"
os.environ["YEXI_NOWPAY"] = "0"
os.environ["YEXI_ADMIN_TOKEN"] = {repr(admin_tok)}
runpy.run_path(os.path.join({repr(BASE)}, "server.py"), run_name="__main__")
"""
        )

    log_path = os.path.join(tmpdir, "server.log")
    log_file = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [sys.executable, launcher],
        cwd=BASE,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        ready = False
        for _ in range(80):
            if proc.poll() is not None:
                log_file.flush()
                with open(log_path, "r", encoding="utf-8", errors="replace") as lf:
                    out = lf.read()
                raise AssertionError(f"test server died ({proc.returncode}):\n{out}")
            try:
                c, h = _http(base + "/api/health")
                if c == 200 and h.get("ok"):
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.2)
        if not ready:
            raise AssertionError("test server did not become ready")

        # 1. Register with valid phone -> no recovery code generated at signup; hashed phone stored, masked in /api/me
        phone1 = "13812345678"
        c, reg1 = _http(
            base + "/api/register",
            method="POST",
            body={"username": "alice", "password": "Password123!", "phone": phone1},
        )
        assert c == 200 and reg1.get("ok") and reg1.get("recovery_code") == "", (c, reg1)

        conn = sqlite3.connect(db_path)
        row = conn.execute(
            "SELECT id, phone_hash, phone_masked FROM users WHERE username=?",
            ("alice",),
        ).fetchone()
        conn.close()
        assert row and row[1].startswith("pbkdf2_sha256$"), row
        assert phone1 not in row[1] and phone1 not in row[2], row
        assert row[2] == "138****5678", row
        alice_id = row[0]

        c, log1 = _http(
            base + "/api/login",
            method="POST",
            body={"username": "alice", "password": "Password123!"},
        )
        assert c == 200 and log1.get("ok") and log1.get("token"), (c, log1)
        alice_hdr = {"Authorization": "Bearer " + log1["token"]}

        c, me1 = _http(base + "/api/me", headers=alice_hdr)
        assert c == 200 and me1["security"]["has_phone"] is True, me1
        assert me1["security"]["has_recovery"] is False, me1
        assert me1["security"]["phone_masked"] == "138****5678", me1

        c, prof1 = _http(base + "/api/profile", headers=alice_hdr)
        assert c == 200 and prof1["security"]["phone_masked"] == "138****5678", prof1

        c, hub1 = _http(base + "/api/me/hub", headers=alice_hdr)
        assert c == 200 and hub1["security"]["phone_masked"] == "138****5678", hub1

        # 2. Register with invalid phone -> 400
        c, bad_reg = _http(
            base + "/api/register",
            method="POST",
            body={"username": "badphone", "password": "Password123!", "phone": "12345"},
        )
        assert c == 400 and not bad_reg.get("ok"), (c, bad_reg)

        # 3. Register without phone (legacy compatibility) -> 200, has_phone == False
        c, leg_reg = _http(
            base + "/api/register",
            method="POST",
            body={"username": "legacy_u", "password": "Password123!"},
        )
        assert c == 200 and leg_reg.get("ok"), (c, leg_reg)
        c, leg_log = _http(
            base + "/api/login",
            method="POST",
            body={"username": "legacy_u", "password": "Password123!"},
        )
        assert c == 200 and leg_log.get("ok"), (c, leg_log)
        leg_hdr = {"Authorization": "Bearer " + leg_log["token"]}
        c, leg_me = _http(base + "/api/me", headers=leg_hdr)
        assert c == 200 and leg_me["security"]["has_phone"] is False, leg_me
        assert leg_me["security"]["phone_masked"] == "", leg_me

        # 4. Claim recovery code on-demand -> old code invalidated, single-use reset clears recovery_hash
        c, claim1 = _http(
            base + "/api/recovery_code/claim",
            method="POST",
            body={"username": "alice", "phone": phone1},
        )
        assert c == 200 and claim1.get("ok") and claim1.get("recovery_code"), (c, claim1)
        code1 = claim1["recovery_code"]

        c, me_has_rec = _http(base + "/api/me", headers=alice_hdr)
        assert c == 200 and me_has_rec["security"]["has_recovery"] is True, me_has_rec

        c, claim2 = _http(
            base + "/api/recovery_code/claim",
            method="POST",
            body={"username": "alice", "phone": phone1},
        )
        assert c == 200 and claim2.get("ok") and claim2.get("recovery_code"), (c, claim2)
        code2 = claim2["recovery_code"]
        assert code2 != code1, (code2, code1)

        c, fail_rst = _http(
            base + "/api/reset_password",
            method="POST",
            body={"username": "alice", "recovery_code": code1, "new_password": "NewPassword456!"},
        )
        assert c == 400 and not fail_rst.get("ok"), (c, fail_rst)

        c, ok_rst = _http(
            base + "/api/reset_password",
            method="POST",
            body={"username": "alice", "recovery_code": code2, "new_password": "NewPassword456!"},
        )
        assert c == 200 and ok_rst.get("ok") and ok_rst.get("recovery_code") == "", (c, ok_rst)

        c, reuse_rst = _http(
            base + "/api/reset_password",
            method="POST",
            body={"username": "alice", "recovery_code": code2, "new_password": "AnotherPassword7!"},
        )
        assert c == 400 and not reuse_rst.get("ok"), (c, reuse_rst)

        c, new_log = _http(
            base + "/api/login",
            method="POST",
            body={"username": "alice", "password": "NewPassword456!"},
        )
        assert c == 200 and new_log.get("ok"), (c, new_log)

        c, me_after = _http(base + "/api/me", headers={"Authorization": "Bearer " + new_log["token"]})
        assert c == 200 and me_after["security"]["has_recovery"] is False, me_after

        # 5. Wrong phone & unbound user -> uniform error + 5-failure lockout
        for i in range(5):
            c, wr = _http(
                base + "/api/recovery_code/claim",
                method="POST",
                body={"username": "legacy_u", "phone": "13900001111"},
            )
            assert c == 400 and wr.get("message") == "用户名或手机号不对", (i, c, wr)
        c, locked = _http(
            base + "/api/recovery_code/claim",
            method="POST",
            body={"username": "legacy_u", "phone": "13900001111"},
        )
        assert c == 400 and "尝试次数太多" in locked.get("message", ""), (c, locked)

        # Wrong phone for existing bound user returns identical generic message
        c, wr_alice = _http(
            base + "/api/recovery_code/claim",
            method="POST",
            body={"username": "alice", "phone": "13900002222"},
        )
        assert c == 400 and wr_alice.get("message") == "用户名或手机号不对", (c, wr_alice)

        # 6. /api/phone/bind: unbound binds without password; changing requires current password
        c, no_auth = _http(
            base + "/api/phone/bind",
            method="POST",
            body={"phone": "13711112222"},
        )
        assert c == 401, (c, no_auth)

        c, b1 = _http(
            base + "/api/phone/bind",
            method="POST",
            body={"phone": "13711112222"},
            headers=leg_hdr,
        )
        assert c == 200 and b1.get("ok") and b1.get("phone_masked") == "137****2222", (c, b1)

        c, b_nopwd = _http(
            base + "/api/phone/bind",
            method="POST",
            body={"phone": "13633334444"},
            headers=leg_hdr,
        )
        assert c == 400 and not b_nopwd.get("ok"), (c, b_nopwd)

        c, b_badpwd = _http(
            base + "/api/phone/bind",
            method="POST",
            body={"phone": "13633334444", "password": "WrongPassword!"},
            headers=leg_hdr,
        )
        assert c == 400 and not b_badpwd.get("ok"), (c, b_badpwd)

        c, b_ok = _http(
            base + "/api/phone/bind",
            method="POST",
            body={"phone": "13633334444", "password": "Password123!"},
            headers=leg_hdr,
        )
        assert c == 200 and b_ok.get("ok") and b_ok.get("phone_masked") == "136****4444", (c, b_ok)

        # Clear lock via admin bind? Wait: test step 7 directly on a locked unbound account "sjl"
        # First verify old phone fails / new phone works after clearing legacy_u lock via admin_bind_phone or fresh user
        c, sjl_reg = _http(
            base + "/api/register",
            method="POST",
            body={"username": "sjl", "password": "OldPassword1!"},
        )
        assert c == 200 and sjl_reg.get("ok"), (c, sjl_reg)
        # Lock sjl with 5 failed attempts
        for _ in range(5):
            _http(
                base + "/api/recovery_code/claim",
                method="POST",
                body={"username": "sjl", "phone": "13500000000"},
            )
        c, sjl_locked = _http(
            base + "/api/recovery_code/claim",
            method="POST",
            body={"username": "sjl", "phone": "13500000000"},
        )
        assert c == 400 and "尝试次数太多" in sjl_locked.get("message", ""), (c, sjl_locked)

        # 7. /api/admin/bind_phone: requires X-Admin-Token, clears lock, allows claim + reset
        c, adm_unauth = _http(
            base + "/api/admin/bind_phone",
            method="POST",
            body={"username": "sjl", "phone": "13599998888"},
        )
        assert c == 401, (c, adm_unauth)

        c, adm_ok = _http(
            base + "/api/admin/bind_phone",
            method="POST",
            body={"username": "sjl", "phone": "13599998888"},
            headers={"X-Admin-Token": admin_tok},
        )
        assert c == 200 and adm_ok.get("ok") and adm_ok.get("phone_masked") == "135****8888", (c, adm_ok)

        c, sjl_claim = _http(
            base + "/api/recovery_code/claim",
            method="POST",
            body={"username": "sjl", "phone": "13599998888"},
        )
        assert c == 200 and sjl_claim.get("ok") and sjl_claim.get("recovery_code"), (c, sjl_claim)

        c, sjl_rst = _http(
            base + "/api/reset_password",
            method="POST",
            body={
                "username": "sjl",
                "recovery_code": sjl_claim["recovery_code"],
                "new_password": "SjlNewPassword9!",
            },
        )
        assert c == 200 and sjl_rst.get("ok"), (c, sjl_rst)

        c, sjl_login = _http(
            base + "/api/login",
            method="POST",
            body={"username": "sjl", "password": "SjlNewPassword9!"},
        )
        assert c == 200 and sjl_login.get("ok"), (c, sjl_login)

        # Verify changing phone on legacy_u invalidated old phone
        # Clear legacy_u lock using admin_bind_phone with same new phone? Better: verify with alice rebind
        c, alice_rebind = _http(
            base + "/api/phone/bind",
            method="POST",
            body={"phone": "13633334444", "password": "NewPassword456!"},
            headers={"Authorization": "Bearer " + new_log["token"]},
        )
        assert c == 200 and alice_rebind.get("ok"), (c, alice_rebind)
        c, old_phone_claim = _http(
            base + "/api/recovery_code/claim",
            method="POST",
            body={"username": "alice", "phone": phone1},
        )
        assert c == 400 and not old_phone_claim.get("ok"), (c, old_phone_claim)
        c, new_phone_claim = _http(
            base + "/api/recovery_code/claim",
            method="POST",
            body={"username": "alice", "phone": "13633334444"},
        )
        assert c == 200 and new_phone_claim.get("ok"), (c, new_phone_claim)

        # 8. Public privacy check: get_profiles_map and get_profile expose zero phone fields
        import auth_db

        orig_dir, orig_path = auth_db.DATA_DIR, auth_db.DB_PATH
        try:
            auth_db.DATA_DIR = tmpdir
            auth_db.DB_PATH = db_path
            pmap = auth_db.get_profiles_map([alice_id])
            prof_pub = pmap.get(alice_id) or {}
            prof_single = auth_db.get_profile(alice_id) or {}
            for d in (prof_pub, prof_single):
                for forbidden in ("phone", "phone_hash", "phone_masked"):
                    assert forbidden not in d, f"{forbidden} leaked in profile: {d}"
        finally:
            auth_db.DATA_DIR, auth_db.DB_PATH = orig_dir, orig_path

        print("PASS: test_phone_recovery.py (all 8 checks passed)")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
        log_file.close()
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    run_suite()
