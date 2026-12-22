#!/usr/bin/env python3
"""Live E2E UI & Remote Control test against real Android TV / Phone emulator."""
import argparse
import http.cookiejar
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

PKG = "com.kenhlive.tv"
MAIN_ACT = f"{PKG}/.MainActivity"
REMOTE_PORT = 8899
BASE = f"http://127.0.0.1:{REMOTE_PORT}"


def adb(*args, check=False, timeout=30):
    cmd = ["adb", *args]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and res.returncode != 0:
        raise RuntimeError(f"adb {' '.join(args)} failed ({res.returncode}): {res.stderr.strip()}")
    return res


def wait_boot():
    adb("wait-for-device", timeout=120)
    for _ in range(90):
        out = adb("shell", "getprop", "sys.boot_completed").stdout.strip()
        if out == "1":
            break
        time.sleep(2)
    adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
    adb("shell", "wm", "dismiss-keyguard")
    time.sleep(2)


def screencap(out_dir: Path, name: str):
    path = out_dir / f"{name}.png"
    res = subprocess.run(["adb", "exec-out", "screencap", "-p"], capture_output=True, timeout=30)
    if res.returncode == 0 and res.stdout.startswith(b"\x89PNG"):
        path.write_bytes(res.stdout)
        return str(path)
    return None


def dump_ui(out_dir: Path, name: str) -> str:
    adb("shell", "uiautomator", "dump", "/sdcard/kl_ui.xml", timeout=25)
    xml = adb("shell", "cat", "/sdcard/kl_ui.xml", timeout=20).stdout
    (out_dir / f"{name}.xml").write_text(xml, encoding="utf-8", errors="replace")
    return xml


def parse_bounds(bounds_str: str):
    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds_str or "")
    if not m:
        return None
    x1, y1, x2, y2 = map(int, m.groups())
    return (x1 + x2) // 2, (y1 + y2) // 2


def find_node(xml_text: str, *, text_contains: str = "", res_id_suffix: str = ""):
    if not xml_text.strip().startswith("<?xml") and "<hierarchy" not in xml_text:
        return None
    try:
        root = ET.fromstring(xml_text[xml_text.index("<"):])
    except Exception:
        return None
    needle = text_contains.lower()
    for node in root.iter("node"):
        txt = (node.attrib.get("text") or "").lower()
        cd = (node.attrib.get("content-desc") or "").lower()
        rid = node.attrib.get("resource-id") or ""
        if res_id_suffix and rid.endswith(res_id_suffix):
            return node.attrib
        if needle and (needle in txt or needle in cd):
            return node.attrib
    return None


def tap_node(attrib, wait_s=1.5):
    pt = parse_bounds(attrib.get("bounds", ""))
    if not pt:
        return False
    adb("shell", "input", "tap", str(pt[0]), str(pt[1]))
    time.sleep(wait_s)
    return True


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_req(path, method="GET", data=None, cookie_jar=None, follow_redirect=True):
    handlers = []
    if cookie_jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cookie_jar))
    if not follow_redirect:
        handlers.append(NoRedirect())
    opener = urllib.request.build_opener(*handlers)
    body_bytes = None
    headers = {}
    if data is not None:
        body_bytes = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=body_bytes, headers=headers, method=method)
    try:
        with opener.open(req, timeout=10) as resp:
            return resp.status, dict(resp.headers.items()), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers.items()), e.read().decode("utf-8", errors="replace")


def check(report, name: str, cond: bool, detail=""):
    report["checks"].append({"name": name, "ok": bool(cond), "detail": str(detail)})
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {name}: {detail}", flush=True)


def run_browser_remote_captures(out_dir: Path, pin: str, report: dict):
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        print(f"[SKIP] Playwright unavailable: {e}", flush=True)
        return
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            ctx = browser.new_context(viewport={"width": 390, "height": 844})
            page = ctx.new_page()
            # 1) Unauth PIN login screen served by LIVE Android app
            page.goto(BASE + "/", wait_until="networkidle", timeout=15000)
            page.wait_for_timeout(800)
            page.screenshot(path=str(out_dir / "web_remote_01_pin.png"), full_page=True)
            # 2) QR redirect login with REAL PIN served by LIVE Android app
            page.goto(f"{BASE}/?t={pin}", wait_until="networkidle", timeout=15000)
            page.wait_for_timeout(1200)
            page.screenshot(path=str(out_dir / "web_remote_02_dpad.png"), full_page=True)
            # 3) Tab Đang phát
            page.get_by_role("button", name="Đang phát").click()
            page.wait_for_timeout(600)
            page.screenshot(path=str(out_dir / "web_remote_03_media.png"), full_page=True)
            # 4) Tab Gõ / Số
            page.get_by_role("button", name="Gõ / Số").click()
            page.wait_for_timeout(600)
            page.screenshot(path=str(out_dir / "web_remote_04_text.png"), full_page=True)
            browser.close()
        check(report, "browser_live_remote_screenshots", True, "captured 4 live mobile web remote views")
    except Exception as e:
        check(report, "browser_live_remote_screenshots", False, str(e))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["tv", "phone"], required=True)
    parser.add_argument("--apk", required=True)
    parser.add_argument("--out", default="e2e_out")
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    report = {"mode": args.mode, "checks": [], "crashes": []}

    wait_boot()
    # Lock portrait on phone, landscape on TV
    if args.mode == "phone":
        adb("shell", "settings", "put", "system", "accelerometer_rotation", "0")
        adb("shell", "settings", "put", "system", "user_rotation", "0")
    else:
        # tv_1080p Android TV emulator is natively landscape at user_rotation 0
        adb("shell", "settings", "put", "system", "accelerometer_rotation", "0")
        adb("shell", "settings", "put", "system", "user_rotation", "0")

    res = adb("install", "-r", "-g", args.apk, timeout=90)
    check(report, "apk_install", res.returncode == 0, res.stdout.strip() or res.stderr.strip())
    if res.returncode != 0:
        (out_dir / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))
        sys.exit(1)

    adb("logcat", "-c")
    adb("shell", "am", "start", "-W", "-n", MAIN_ACT)
    time.sleep(6)
    screencap(out_dir, f"{args.mode}_01_hub")
    xml_hub = dump_ui(out_dir, f"{args.mode}_01_hub")
    check(report, "hub_launched", "kenhlive" in xml_hub.lower() or "thể thao" in xml_hub.lower(), "MainActivity hub rendered")

    # Open Settings directly via --ei tab 4
    adb("shell", "am", "start", "-W", "-n", MAIN_ACT, "--ei", "tab", "4")
    time.sleep(3)
    screencap(out_dir, f"{args.mode}_02_settings")
    xml_set = dump_ui(out_dir, f"{args.mode}_02_settings")
    check(report, "settings_remote_section_visible", "kết nối từ xa" in xml_set.lower(), "section label check")
    row = find_node(xml_set, text_contains="điều khiển bằng điện thoại")
    check(report, "settings_remote_row_visible", row is not None, str(row))

    if row is not None:
        tap_node(row, wait_s=2.0)
    screencap(out_dir, f"{args.mode}_03_remote_dialog_off")
    xml_dlg_off = dump_ui(out_dir, f"{args.mode}_03_remote_dialog_off")
    btn_toggle = find_node(xml_dlg_off, res_id_suffix=":id/btnRemoteToggle") or find_node(xml_dlg_off, text_contains="bật kết nối")
    check(report, "remote_dialog_opened", btn_toggle is not None, str(btn_toggle))

    if btn_toggle is not None:
        tap_node(btn_toggle, wait_s=2.5)
    screencap(out_dir, f"{args.mode}_04_remote_dialog_on")
    xml_dlg_on = dump_ui(out_dir, f"{args.mode}_04_remote_dialog_on")
    pin_node = find_node(xml_dlg_on, res_id_suffix=":id/remotePinText")
    url_node = find_node(xml_dlg_on, res_id_suffix=":id/remoteUrlText")
    raw_pin = (pin_node or {}).get("text", "")
    pin = re.sub(r"\D+", "", raw_pin)
    url_text = (url_node or {}).get("text", "")
    check(report, "remote_enabled_pin_and_url", len(pin) == 6 and url_text.startswith("http://"), f"pin_len={len(pin)} url={url_text}")

    # Live HTTP tests through adb forward -> real Kotlin RemoteControlServer
    if len(pin) == 6:
        adb("forward", f"tcp:{REMOTE_PORT}", f"tcp:{REMOTE_PORT}", check=True)
        time.sleep(0.5)
        st, _, body = http_req("/api/ping")
        check(report, "api_ping", st == 200 and '"ok":true' in body, f"{st} {body[:120]}")

        st, _, body = http_req("/api/state")
        check(report, "api_state_unauth_401", st == 401, f"{st} {body[:120]}")

        bad_pin = "000000" if pin != "000000" else "999999"
        st, _, body = http_req("/api/auth", method="POST", data={"pin": bad_pin})
        check(report, "api_auth_bad_pin_401", st == 401, f"{st} {body[:120]}")

        # QR pairing redirect flow
        jar = http.cookiejar.CookieJar()
        st, hdrs, _ = http_req(f"/?t={pin}", cookie_jar=jar, follow_redirect=False)
        set_cookie = ""
        for k, v in hdrs.items():
            if k.lower() == "set-cookie":
                set_cookie = v
        check(
            report,
            "qr_redirect_sets_secure_cookie",
            st == 302 and "kl_session=" in set_cookie and "HttpOnly" in set_cookie and "SameSite=Strict" in set_cookie,
            f"status={st} cookie_flags={'HttpOnly' in set_cookie}/{'SameSite=Strict' in set_cookie}",
        )

        # Serve real index.html check
        st, _, html = http_req("/", cookie_jar=jar)
        check(
            report,
            "live_index_html_updated",
            st == 200
            and "Kết nối từ xa → Điều khiển bằng điện thoại" in html
            and "const isLive = m.mode === 'live';" in html,
            f"status={st} len={len(html)}",
        )

        # Auth state
        st, _, body = http_req("/api/state", cookie_jar=jar)
        check(report, "api_state_auth_200", st == 200 and '"ok":true' in body, f"{st} {body[:200]}")

        # Allowlist rejection
        st, _, body = http_req("/api/command", method="POST", data={"cmd": "exec_shell"}, cookie_jar=jar)
        check(report, "api_command_allowlist_blocks_bad", st == 400 and "unknown_command" in body, f"{st} {body[:120]}")

        # Invalid IPTV URL rejection
        st, _, body = http_req("/api/iptv/add", method="POST", data={"url": "ftp://bad.local/x.m3u", "name": "test"}, cookie_jar=jar)
        check(report, "api_iptv_rejects_invalid_scheme", st == 400, f"{st} {body[:160]}")

        # Live browser capture of web remote (only on TV job to save time)
        if args.mode == "tv":
            run_browser_remote_captures(out_dir, pin, report)

        # Drive TV/Phone screens directly via LIVE HTTP RemoteControlServer commands
        nav_steps = [
            ("tab_hub", f"{args.mode}_05_remote_hub", 2.5),
            ("tab_sports", f"{args.mode}_06_remote_sports", 4.0),
            ("tab_phim", f"{args.mode}_07_remote_phim", 4.0),
            ("tab_iptv", f"{args.mode}_08_remote_iptv", 3.0),
            ("search", f"{args.mode}_09_remote_search", 3.0),
            ("tab_settings", f"{args.mode}_10_remote_settings_on", 2.5),
        ]
        for cmd_name, shot_name, wait_s in nav_steps:
            payload = {"cmd": cmd_name, "value": "VTV"} if cmd_name == "search" else {"cmd": cmd_name}
            st, _, body = http_req("/api/command", method="POST", data=payload, cookie_jar=jar)
            time.sleep(wait_s)
            screencap(out_dir, shot_name)
            xml_step = dump_ui(out_dir, shot_name)
            if cmd_name == "tab_settings":
                ok_step = st == 200 and ("bật" in xml_step.lower())
            elif cmd_name == "tab_hub":
                ok_step = st == 200 and ("btnRemoteToggle" not in xml_step)
            else:
                ok_step = st == 200
            check(report, f"remote_cmd_{cmd_name}", ok_step, f"http={st}")

        # Test D-pad back while dialog reopened? Quick test: open hub -> verify badge
        http_req("/api/command", method="POST", data={"cmd": "tab_hub"}, cookie_jar=jar)
        time.sleep(1.5)
        xml_hub_on = dump_ui(out_dir, f"{args.mode}_11_hub_remote_on")
        screencap(out_dir, f"{args.mode}_11_hub_remote_on")
        badge = find_node(xml_hub_on, res_id_suffix=":id/hubRemoteBadge")
        check(report, "hub_remote_badge_visible_when_on", badge is not None, str(badge))

        # Logout revokes session
        st, _, _ = http_req("/api/logout", method="POST", cookie_jar=jar)
        st_after, _, _ = http_req("/api/state", cookie_jar=jar)
        check(report, "api_logout_revokes_session", st == 200 and st_after == 401, f"logout={st} after={st_after}")

        # Rate limiter locks after repeated wrong PINs
        codes = []
        for _ in range(6):
            c, _, _ = http_req("/api/auth", method="POST", data={"pin": bad_pin})
            codes.append(c)
        check(report, "api_pin_rate_limit_429", 429 in codes, f"codes={codes}")

    # Logcat crash inspection
    log_out = adb("logcat", "-d", "-v", "time").stdout
    (out_dir / "logcat.txt").write_text(log_out, encoding="utf-8", errors="replace")
    crash_lines = [
        ln for ln in log_out.splitlines()
        if any(k in ln for k in ("FATAL EXCEPTION", "AndroidRuntime: E", "VerifyError", "Resources$NotFoundException"))
        and ("kenhlive" in ln.lower() or "FATAL EXCEPTION" in ln or "AndroidRuntime" in ln)
    ]
    report["crashes"] = crash_lines[:40]
    check(report, "logcat_no_crashes", len(crash_lines) == 0, f"crash_lines={len(crash_lines)}")

    (out_dir / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    passed = sum(1 for c in report["checks"] if c["ok"])
    total = len(report["checks"])
    print(f"SUMMARY {args.mode}: {passed}/{total} passed", flush=True)
    if passed < total:
        sys.exit(1)


if __name__ == "__main__":
    main()
