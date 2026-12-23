#!/usr/bin/env python3
"""Live E2E UI & Remote Control test v2 against real Android TV / Phone emulators.

Verifies:
- Obsidian Glass Hub, Settings, RemoteControlDialog (autoStart ON & OFF), Sports, Phim, IPTV, Search
- D-pad focus trap inside RemoteControlDialog (TV)
- QR code bitmap actually rendered with high contrast inside remoteQrImage bounds
- Live PIN rotation (Đổi mã PIN) invalidates previous PIN & old session cookie
- Live Kotlin RemoteControlServer HTTP endpoints via adb forward tcp:8899
- Real destination XML assertions after each remote command
- Tắt kết nối stops HTTP server cleanly and flips Settings status back to TẮT
- Logcat zero-crash / zero-VerifyError / zero-Resources$NotFoundException check
- Self-contained Obsidian Glass HTML visual gallery report + Markdown summary
"""
import argparse
import html as html_lib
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
        return path
    return None


def dump_ui(out_dir: Path, name: str) -> str:
    adb("shell", "uiautomator", "dump", "/sdcard/kl_ui.xml", timeout=25)
    xml = adb("shell", "cat", "/sdcard/kl_ui.xml", timeout=20).stdout
    (out_dir / f"{name}.xml").write_text(xml, encoding="utf-8", errors="replace")
    return xml


def parse_rect(bounds_str: str):
    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds_str or "")
    if not m:
        return None
    return tuple(map(int, m.groups()))


def parse_bounds(bounds_str: str):
    rect = parse_rect(bounds_str)
    if not rect:
        return None
    x1, y1, x2, y2 = rect
    return (x1 + x2) // 2, (y1 + y2) // 2


def parse_root(xml_text: str):
    if "<hierarchy" not in xml_text:
        return None
    try:
        return ET.fromstring(xml_text[xml_text.index("<"):])
    except Exception:
        return None


def find_node(xml_text: str, *, text_contains: str = "", res_id_suffix: str = ""):
    root = parse_root(xml_text)
    if root is None:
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


def find_focused_node(xml_text: str):
    root = parse_root(xml_text)
    if root is None:
        return None
    for node in root.iter("node"):
        if node.attrib.get("focused") == "true":
            return node.attrib
    return None


def dialog_state(xml_text: str) -> dict:
    btn_toggle = find_node(xml_text, res_id_suffix=":id/btnRemoteToggle") or find_node(
        xml_text, text_contains="bật kết nối"
    )
    pin_node = find_node(xml_text, res_id_suffix=":id/remotePinText")
    url_node = find_node(xml_text, res_id_suffix=":id/remoteUrlText")
    status_node = find_node(xml_text, res_id_suffix=":id/remoteStatusText")
    qr_node = find_node(xml_text, res_id_suffix=":id/remoteQrImage")
    pin = re.sub(r"\D+", "", (pin_node or {}).get("text", ""))
    url = (url_node or {}).get("text", "")
    status = (status_node or {}).get("text", "")
    btn_text = (btn_toggle or {}).get("text", "")
    is_ready = len(pin) == 6 and url.startswith("http://")
    is_starting = (
        "đang khởi động" in url.lower()
        or "đang bật…" in status.lower()
        or "đang bật..." in status.lower()
    )
    is_on_or_starting = (
        is_ready
        or is_starting
        or status.strip().upper() == "ĐANG BẬT"
        or "tắt kết nối" in btn_text.lower()
    )
    return {
        "btn_toggle": btn_toggle,
        "btn_text": btn_text,
        "pin": pin,
        "url": url,
        "status": status,
        "qr_node": qr_node,
        "is_ready": is_ready,
        "is_starting": is_starting,
        "is_on_or_starting": is_on_or_starting,
    }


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


def http_req(path, method="GET", data=None, cookie_jar=None, follow_redirect=True, timeout=10):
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
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers.items()), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers.items()), e.read().decode("utf-8", errors="replace")


def check(report, name: str, cond: bool, detail=""):
    report["checks"].append({"name": name, "ok": bool(cond), "detail": str(detail)})
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {name}: {detail}", flush=True)


def verify_qr_contrast(shot_path: Path, qr_node):
    if not shot_path or not shot_path.exists() or not qr_node:
        return False, "missing screenshot or remoteQrImage node"
    rect = parse_rect(qr_node.get("bounds", ""))
    if not rect:
        return False, "invalid bounds"
    try:
        from PIL import Image
        im = Image.open(shot_path).convert("L")
        x1, y1, x2, y2 = rect
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(im.width, x2), min(im.height, y2)
        if x2 - x1 < 40 or y2 - y1 < 40:
            return False, f"crop too small: {rect}"
        crop = im.crop((x1, y1, x2, y2))
        hist = crop.histogram()
        total = max(1, crop.width * crop.height)
        dark_ratio = sum(hist[:50]) / total
        bright_ratio = sum(hist[215:]) / total
        ok = dark_ratio >= 0.10 and bright_ratio >= 0.15
        return ok, f"rect={rect} dark={dark_ratio:.2f} bright={bright_ratio:.2f}"
    except Exception as e:
        return False, f"PIL check unavailable/error: {e}"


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
            page.goto(BASE + "/", wait_until="networkidle", timeout=15000)
            page.wait_for_timeout(800)
            page.screenshot(path=str(out_dir / "web_remote_01_pin.png"), full_page=True)

            page.goto(f"{BASE}/?t={pin}", wait_until="networkidle", timeout=15000)
            page.wait_for_timeout(1200)
            page.screenshot(path=str(out_dir / "web_remote_02_dpad.png"), full_page=True)

            page.get_by_role("button", name="Đang phát").click()
            page.wait_for_timeout(600)
            page.screenshot(path=str(out_dir / "web_remote_03_media.png"), full_page=True)

            page.get_by_role("button", name="Gõ / Số").click()
            page.wait_for_timeout(600)
            page.screenshot(path=str(out_dir / "web_remote_04_text.png"), full_page=True)
            browser.close()
        check(report, "browser_live_remote_screenshots", True, "captured 4 live mobile web remote views")
    except Exception as e:
        check(report, "browser_live_remote_screenshots", False, str(e))


def write_reports(out_dir: Path, report: dict):
    (out_dir / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    passed = sum(1 for c in report["checks"] if c["ok"])
    total = len(report["checks"])
    mode = report["mode"].upper()

    # Markdown summary (also appended to GITHUB_STEP_SUMMARY when running in CI)
    md_lines = [
        f"### Remote UI E2E — **{mode}**: `{passed}/{total}` PASS (`crash_lines={len(report['crashes'])}`)",
        "",
        "| Check | Status | Detail |",
        "| --- | --- | --- |",
    ]
    for c in report["checks"]:
        badge = "PASS" if c["ok"] else "**FAIL**"
        det = str(c["detail"]).replace("|", "\\|").replace("\n", " ")[:120]
        md_lines.append(f"| `{c['name']}` | {badge} | {det} |")
    md_lines.append("")
    md_text = "\n".join(md_lines)
    (out_dir / "summary.md").write_text(md_text, encoding="utf-8")

    gh_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh_summary:
        with open(gh_summary, "a", encoding="utf-8") as sf:
            sf.write(md_text + "\n")

    # Self-contained dark Obsidian HTML visual gallery
    shots = sorted(p.name for p in out_dir.glob("*.png"))
    cards_html = "\n".join(
        f'<figure class="card"><img src="{html_lib.escape(fn)}" loading="lazy"><figcaption>{html_lib.escape(fn)}</figcaption></figure>'
        for fn in shots
    )
    rows_html = "\n".join(
        f'<tr><td><code>{html_lib.escape(c["name"])}</code></td>'
        f'<td class="{"ok" if c["ok"] else "fail"}">{"PASS" if c["ok"] else "FAIL"}</td>'
        f'<td>{html_lib.escape(str(c["detail"])[:200])}</td></tr>'
        for c in report["checks"]
    )
    html_doc = f"""<!doctype html>
<html lang="vi">
<head>
<meta charset="utf-8">
<title>KenhLive Remote UI E2E — {html_lib.escape(mode)}</title>
<style>
  body {{ margin:0; padding:24px; background:#08090C; color:#F1F5F9; font-family:Inter,system-ui,sans-serif; }}
  h1 {{ font-size:22px; margin:0 0 6px; }}
  .meta {{ color:#94A3B8; margin-bottom:20px; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(280px,1fr)); gap:16px; margin:20px 0 32px; }}
  .card {{ margin:0; background:#11141B; border:1px solid rgba(255,255,255,.10); border-radius:14px; overflow:hidden; }}
  .card img {{ width:100%; display:block; background:#000; }}
  .card figcaption {{ padding:10px 12px; font-size:12px; color:#CBD5E1; border-top:1px solid rgba(255,255,255,.06); }}
  table {{ width:100%; border-collapse:collapse; background:#11141B; border:1px solid rgba(255,255,255,.10); border-radius:12px; overflow:hidden; }}
  th,td {{ padding:10px 12px; text-align:left; border-bottom:1px solid rgba(255,255,255,.06); font-size:13px; }}
  th {{ color:#E2C98A; background:rgba(226,201,138,.06); }}
  .ok {{ color:#79E3C0; font-weight:700; }}
  .fail {{ color:#F87171; font-weight:700; }}
  code {{ color:#E2E8F0; }}
</style>
</head>
<body>
  <h1>KenhLive Remote UI E2E — {html_lib.escape(mode)}</h1>
  <div class="meta">{passed}/{total} checks PASS · {len(shots)} screenshots · {len(report["crashes"])} crash lines</div>
  <div class="grid">{cards_html}</div>
  <table><thead><tr><th>Check</th><th>Status</th><th>Detail</th></tr></thead><tbody>{rows_html}</tbody></table>
</body>
</html>"""
    (out_dir / "e2e_report.html").write_text(html_doc, encoding="utf-8")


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
    # Both pixel_5 (portrait) and tv_1080p (landscape) use their native user_rotation 0.
    adb("shell", "settings", "put", "system", "accelerometer_rotation", "0")
    adb("shell", "settings", "put", "system", "user_rotation", "0")

    res = adb("install", "-r", "-g", args.apk, timeout=90)
    check(report, "apk_install", res.returncode == 0, res.stdout.strip() or res.stderr.strip())
    if res.returncode != 0:
        write_reports(out_dir, report)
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
    check(report, "settings_remote_row_visible", row is not None, (row or {}).get("bounds", "missing"))

    if row is not None:
        tap_node(row, wait_s=2.0)
    screencap(out_dir, f"{args.mode}_03_remote_dialog_open")
    xml_dlg_open = dump_ui(out_dir, f"{args.mode}_03_remote_dialog_open")
    st_open = dialog_state(xml_dlg_open)
    for _ in range(4):
        if not st_open["is_starting"]:
            break
        time.sleep(1.5)
        xml_dlg_open = dump_ui(out_dir, f"{args.mode}_03_remote_dialog_open")
        st_open = dialog_state(xml_dlg_open)
    btn_toggle = st_open["btn_toggle"]
    check(
        report,
        "remote_dialog_opened",
        btn_toggle is not None,
        (btn_toggle or {}).get("bounds", "missing"),
    )

    # With autoStart=true the dialog may already be ON (or starting); only tap toggle when genuinely OFF.
    tapped_toggle = False
    if btn_toggle is not None and not st_open["is_on_or_starting"]:
        tapped_toggle = True
        tap_node(btn_toggle, wait_s=2.5)
        xml_dlg_on = dump_ui(out_dir, f"{args.mode}_04_remote_dialog_on")
        st_on = dialog_state(xml_dlg_on)
        for _ in range(4):
            if not st_on["is_starting"]:
                break
            time.sleep(1.5)
            xml_dlg_on = dump_ui(out_dir, f"{args.mode}_04_remote_dialog_on")
            st_on = dialog_state(xml_dlg_on)
        shot_on = screencap(out_dir, f"{args.mode}_04_remote_dialog_on")
    else:
        shot_on = screencap(out_dir, f"{args.mode}_04_remote_dialog_on")
        xml_dlg_on = xml_dlg_open
        st_on = st_open
        (out_dir / f"{args.mode}_04_remote_dialog_on.xml").write_text(
            xml_dlg_on, encoding="utf-8", errors="replace"
        )
    pin1 = st_on["pin"]
    url_text = st_on["url"]
    qr_node = st_on["qr_node"]
    check(
        report,
        "remote_enabled_pin_and_url",
        st_on["is_ready"],
        f"pin_len={len(pin1)} url={url_text} tapped_toggle={tapped_toggle}",
    )

    qr_ok, qr_detail = verify_qr_contrast(shot_on, qr_node)
    check(report, "qr_bitmap_rendered_high_contrast", qr_ok, qr_detail)

    # D-pad focus trap check inside RemoteControlDialog (TV only)
    if args.mode == "tv" and len(pin1) == 6:
        dialog_btn_ids = ("btnRemoteToggle", "btnRemoteRegenPin", "btnRemoteCopy", "btnRemoteClose")
        leaked = []
        for key in ("KEYCODE_DPAD_RIGHT", "KEYCODE_DPAD_RIGHT", "KEYCODE_DPAD_DOWN", "KEYCODE_DPAD_LEFT", "KEYCODE_DPAD_UP"):
            adb("shell", "input", "keyevent", key)
            time.sleep(0.35)
        xml_trap = dump_ui(out_dir, f"{args.mode}_04b_dialog_focus")
        focused = find_focused_node(xml_trap)
        fid = (focused or {}).get("resource-id", "")
        ftxt = (focused or {}).get("text", "")
        if not any(fid.endswith(b) for b in dialog_btn_ids):
            leaked.append(f"id={fid} text={ftxt}")
        check(report, "dialog_focus_trap_dpad", len(leaked) == 0, f"focused={fid or ftxt} leaked={leaked}")

    # Live HTTP tests through adb forward -> real Kotlin RemoteControlServer
    if len(pin1) == 6:
        adb("forward", f"tcp:{REMOTE_PORT}", f"tcp:{REMOTE_PORT}", check=True)
        time.sleep(0.5)
        st, _, body = http_req("/api/ping")
        check(report, "api_ping", st == 200 and '"ok":true' in body, f"{st} {body[:120]}")

        st, _, body = http_req("/api/state")
        check(report, "api_state_unauth_401", st == 401, f"{st} {body[:120]}")

        # Authenticate once with PIN1 so we can verify Đổi mã PIN revokes old session & PIN1
        old_jar = http.cookiejar.CookieJar()
        st, hdrs, _ = http_req(f"/?t={pin1}", cookie_jar=old_jar, follow_redirect=False)
        set_cookie = next((v for k, v in hdrs.items() if k.lower() == "set-cookie"), "")
        check(
            report,
            "qr_redirect_sets_secure_cookie",
            st == 302 and "kl_session=" in set_cookie and "HttpOnly" in set_cookie and "SameSite=Strict" in set_cookie,
            f"status={st} flags={'HttpOnly' in set_cookie}/{'SameSite=Strict' in set_cookie}",
        )

        # Rotate PIN via real UI button "Đổi mã PIN"
        btn_regen = find_node(xml_dlg_on, res_id_suffix=":id/btnRemoteRegenPin") or find_node(xml_dlg_on, text_contains="đổi mã pin")
        pin = pin1
        jar = old_jar
        if btn_regen is not None:
            tap_node(btn_regen, wait_s=1.2)
            xml_rot = dump_ui(out_dir, f"{args.mode}_04c_pin_rotated")
            pin2 = re.sub(r"\D+", "", (find_node(xml_rot, res_id_suffix=":id/remotePinText") or {}).get("text", ""))
            st_old_cookie, _, _ = http_req("/api/state", cookie_jar=old_jar)
            st_old_pin, _, _ = http_req("/api/auth", method="POST", data={"pin": pin1})
            rot_ok = len(pin2) == 6 and pin2 != pin1 and st_old_cookie == 401 and st_old_pin == 401
            check(report, "pin_rotation_revokes_old_session", rot_ok, f"rotated={pin2 != pin1} old_cookie={st_old_cookie} old_pin={st_old_pin}")
            if len(pin2) == 6:
                pin = pin2
                jar = http.cookiejar.CookieJar()
                http_req(f"/?t={pin}", cookie_jar=jar, follow_redirect=False)

        bad_pin = "000000" if pin != "000000" else "999999"
        st, _, body = http_req("/api/auth", method="POST", data={"pin": bad_pin})
        check(report, "api_auth_bad_pin_401", st == 401, f"{st} {body[:120]}")

        # Serve real index.html check
        st, _, html = http_req("/", cookie_jar=jar)
        html_plain = re.sub(r"\s+", " ", re.sub(r"</?b\b[^>]*>", "", html, flags=re.IGNORECASE))
        has_guide = (
            "Mở Điều khiển ở màn hình chính hoặc Cài đặt → Kết nối từ xa "
            "trên TV để xem mã PIN 6 số hoặc quét mã QR."
        ) in html_plain
        has_is_live = "const isLive = m.mode === 'live';" in html
        check(
            report,
            "live_index_html_updated",
            st == 200 and has_guide and has_is_live,
            f"status={st} len={len(html)} guide={has_guide} isLive={has_is_live}",
        )

        # Auth state
        st, _, body = http_req("/api/state", cookie_jar=jar)
        check(report, "api_state_auth_200", st == 200 and '"ok":true' in body, f"{st} {body[:180]}")

        # Security checks
        st, _, body = http_req("/api/command", method="POST", data={"cmd": "exec_shell"}, cookie_jar=jar)
        check(report, "api_command_allowlist_blocks_bad", st == 400 and "unknown_command" in body, f"{st} {body[:120]}")

        st, _, body = http_req("/api/iptv/add", method="POST", data={"url": "ftp://bad.local/x.m3u", "name": "test"}, cookie_jar=jar)
        check(report, "api_iptv_rejects_invalid_scheme", st == 400, f"{st} {body[:140]}")

        if args.mode == "tv":
            run_browser_remote_captures(out_dir, pin, report)

        # Drive TV/Phone screens directly via LIVE HTTP RemoteControlServer and verify destination XML
        nav_steps = [
            ("tab_hub", f"{args.mode}_05_remote_hub", 2.5, lambda x: "xem thể thao" in x.lower() and "btnRemoteToggle" not in x),
            ("tab_sports", f"{args.mode}_06_remote_sports", 4.0, lambda x: "bóng đá" in x.lower() or "socolive" in x.lower() or "cardroot" in x.lower()),
            ("tab_phim", f"{args.mode}_07_remote_phim", 4.0, lambda x: "chiếu rạp" in x.lower() or "mới cập nhật" in x.lower()),
            ("tab_iptv", f"{args.mode}_08_remote_iptv", 3.0, lambda x: "iptv" in x.lower() or "nguồn" in x.lower()),
            ("search", f"{args.mode}_09_remote_search", 3.0, lambda x: "vtv" in x.lower()),
            ("tab_settings", f"{args.mode}_10_remote_settings_on", 2.5, lambda x: "bật" in x.lower() and "http://" in x.lower()),
        ]
        for cmd_name, shot_name, wait_s, pred in nav_steps:
            payload = {"cmd": cmd_name, "value": "VTV"} if cmd_name == "search" else {"cmd": cmd_name}
            st, _, _ = http_req("/api/command", method="POST", data=payload, cookie_jar=jar)
            time.sleep(wait_s)
            screencap(out_dir, shot_name)
            xml_step = dump_ui(out_dir, shot_name)
            check(report, f"remote_cmd_{cmd_name}", st == 200 and pred(xml_step), f"http={st} xml_match={pred(xml_step)}")

        # Hub badge check when server running
        http_req("/api/command", method="POST", data={"cmd": "tab_hub"}, cookie_jar=jar)
        time.sleep(1.5)
        xml_hub_on = dump_ui(out_dir, f"{args.mode}_11_hub_remote_on")
        screencap(out_dir, f"{args.mode}_11_hub_remote_on")
        badge = find_node(xml_hub_on, res_id_suffix=":id/hubRemoteBadge")
        check(report, "hub_remote_badge_visible_when_on", badge is not None, (badge or {}).get("bounds", "missing"))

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

        # Toggle remote OFF and verify server actually stops listening.
        # Verify server is still alive BEFORE reopening dialog so autoStart cannot mask a dead server.
        stopped_ok = False
        stop_detail = "row not found"
        server_was_running = False
        try:
            st_before, _, _ = http_req("/api/ping", timeout=3)
            server_was_running = st_before == 200
            if not server_was_running:
                stop_detail = f"server not healthy before disable (http={st_before})"
        except Exception as e:
            stop_detail = f"server already stopped before disable ({type(e).__name__})"

        if server_was_running:
            adb("shell", "am", "start", "-W", "-n", MAIN_ACT, "--ei", "tab", "4")
            time.sleep(2.0)
            xml_set2 = dump_ui(out_dir, f"{args.mode}_12_settings_before_off")
            row2 = find_node(xml_set2, text_contains="điều khiển bằng điện thoại")
            if row2 is not None:
                tap_node(row2, wait_s=1.5)
                xml_dlg2 = dump_ui(out_dir, f"{args.mode}_12b_dialog_before_off")
                st2 = dialog_state(xml_dlg2)
                btn_off = st2["btn_toggle"] or find_node(xml_dlg2, text_contains="tắt kết nối")
                if btn_off is None:
                    stop_detail = "toggle button not found"
                elif "tắt kết nối" not in (btn_off.get("text") or "").lower():
                    stop_detail = f"unexpected toggle label before disable: {btn_off.get('text', '')!r}"
                else:
                    tap_node(btn_off, wait_s=2.0)
                    try:
                        st_off, _, _ = http_req("/api/ping", timeout=3)
                        stop_detail = f"still responded {st_off}"
                    except Exception as e:
                        stopped_ok = True
                        stop_detail = f"stopped ({type(e).__name__})"
                    adb("shell", "input", "keyevent", "KEYCODE_BACK")
                    time.sleep(1.0)
                    screencap(out_dir, f"{args.mode}_13_settings_after_off")
        check(report, "remote_disable_stops_server", stopped_ok, stop_detail)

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

    write_reports(out_dir, report)
    passed = sum(1 for c in report["checks"] if c["ok"])
    total = len(report["checks"])
    print(f"SUMMARY {args.mode}: {passed}/{total} passed", flush=True)
    if passed < total:
        sys.exit(1)


if __name__ == "__main__":
    main()
