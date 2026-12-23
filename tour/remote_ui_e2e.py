#!/usr/bin/env python3
"""Live E2E UI & Remote Control test v3 against real Android TV / Phone emulators.

Verifies:
- Obsidian Glass Hub, Settings, RemoteControlDialog (autoStart ON & OFF), Sports, Phim, IPTV, Search
- Settings "Thiết bị điều khiển đã lưu" row opens saved devices dialog without starting server
- D-pad focus trap inside RemoteControlDialog (TV)
- QR code bitmap actually rendered with high contrast inside remoteQrImage bounds
- First pairing via QR/PIN issues HttpOnly SameSite=Strict kl_session + 90-day kl_device cookies
- Saved trusted device appears in dialog with User-Agent-derived name, Đang kết nối/Đã ngắt, IP
- Live PIN rotation (Đổi mã PIN) invalidates previous PIN, old session AND old trusted kl_device
- Server disable + am force-stop + cold launch (default OFF) + restart preserves trusted device (Đã ngắt)
- Reconnect using ONLY kl_device cookie (no PIN, no kl_session) enters directly and drives TV commands
- Revoking a trusted device from dialog immediately returns 401 on active session & kl_device
- Two-tap "Xóa tất cả" confirmation keeps device after 1st tap and revokes on 2nd tap
- Upgraded web remote UI (TV strip, -30/-10/+10/+30 + seekbar, reconnect banner, 2-tap logout)
- Live Kotlin RemoteControlServer HTTP endpoints via adb forward tcp:8899
- Real destination XML assertions after each remote command
- Tắt kết nối stops HTTP server cleanly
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
DEVICE_COOKIE_MAX_AGE = 90 * 24 * 60 * 60  # 7_776_000 seconds

# Distinct User-Agents matching TrustedDeviceLogic.parseDeviceName expectations
TEST_IPHONE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
)
TEST_ANDROID_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8 Pro) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.6312.40 Mobile Safari/537.36"
)
TEST_IPAD_UA = (
    "Mozilla/5.0 (iPad; CPU OS 17_2 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Mobile/15E148 Safari/604.1"
)
EXPECTED_ANDROID_NAME = "Pixel 8 Pro · Chrome"

IP_RE = re.compile(r"(?:\d{1,3}(?:\.\d{1,3}){3}|::1|0:0:0:0:0:0:0:1)")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
HEX32_RE = re.compile(r"^[0-9a-f]{32}$")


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


def find_node(xml_text: str, *, text_contains: str = "", res_id_suffix: str = "", cd_contains: str = ""):
    root = parse_root(xml_text)
    if root is None:
        return None
    needle = text_contains.lower()
    cd_needle = cd_contains.lower()
    for node in root.iter("node"):
        txt = (node.attrib.get("text") or "").lower()
        cd = (node.attrib.get("content-desc") or "").lower()
        rid = node.attrib.get("resource-id") or ""
        if res_id_suffix and rid.endswith(res_id_suffix):
            return node.attrib
        if cd_needle and cd_needle in cd:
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


def find_device_row(xml_text: str, device_name: str):
    """Locate the exact item_remote_device row whose remoteDeviceName equals device_name."""
    root = parse_root(xml_text)
    if root is None:
        return None
    parent_map = {child: parent for parent in root.iter() for child in parent}
    for node in root.iter("node"):
        rid = node.attrib.get("resource-id") or ""
        if not rid.endswith(":id/remoteDeviceName"):
            continue
        if (node.attrib.get("text") or "").strip() != device_name:
            continue
        # Walk up 2 levels: nameView -> textCol -> item_remote_device root
        col = parent_map.get(node)
        row = parent_map.get(col) if col is not None else None
        scope = row if row is not None else col
        meta_node = None
        remove_btn = None
        if scope is not None:
            for desc in scope.iter("node"):
                drid = desc.attrib.get("resource-id") or ""
                if drid.endswith(":id/remoteDeviceMeta"):
                    meta_node = desc.attrib
                elif drid.endswith(":id/btnRemoteDeviceRemove"):
                    remove_btn = desc.attrib
        return {
            "name_node": node.attrib,
            "name": (node.attrib.get("text") or "").strip(),
            "meta_node": meta_node,
            "meta": (meta_node or {}).get("text", ""),
            "remove_btn": remove_btn,
        }
    return None


def is_node_comfortably_visible(xml_text: str, attrib: dict, margin: int = 16) -> bool:
    if not attrib:
        return False
    rect = parse_rect(attrib.get("bounds", ""))
    if not rect:
        return False
    _, y1, _, y2 = rect
    if y2 <= y1:
        return False
    scroll_node = find_node(xml_text, res_id_suffix=":id/remoteDialogScroll")
    srect = parse_rect((scroll_node or {}).get("bounds", ""))
    if not srect:
        return True
    _, sy1, _, sy2 = srect
    cy = (y1 + y2) // 2
    return (sy1 + margin) <= cy <= (sy2 - margin)


def swipe_dialog(xml_text: str, direction: str = "down"):
    scroll_node = find_node(xml_text, res_id_suffix=":id/remoteDialogScroll")
    srect = parse_rect((scroll_node or {}).get("bounds", ""))
    if srect:
        x1, y1, x2, y2 = srect
        cx = (x1 + x2) // 2
        h = max(120, y2 - y1)
        y_hi = y1 + int(h * 0.78)
        y_lo = y1 + int(h * 0.22)
    else:
        cx, y_hi, y_lo = 540, 1400, 500
    if direction == "down":
        adb("shell", "input", "swipe", str(cx), str(y_hi), str(cx), str(y_lo), "350")
    else:
        adb("shell", "input", "swipe", str(cx), str(y_lo), str(cx), str(y_hi), "350")
    time.sleep(0.8)


def scroll_dialog_for(out_dir: Path, dump_name: str, finder, *, max_scrolls: int = 4, direction: str = "down"):
    """Dump UI and scroll remoteDialogScroll until finder(xml) returns a target with visible check node(s)."""
    xml = dump_ui(out_dir, dump_name)
    for attempt in range(max_scrolls + 1):
        target, check_attrib = finder(xml)
        if target is not None and check_attrib is not None:
            attribs = check_attrib if isinstance(check_attrib, (list, tuple)) else (check_attrib,)
            if attribs and all(a is not None and is_node_comfortably_visible(xml, a) for a in attribs):
                return xml, target
        if attempt < max_scrolls:
            swipe_dialog(xml, direction=direction)
            xml = dump_ui(out_dir, dump_name)
    return xml, finder(xml)[0]


def device_row_finder(device_name: str, *required_keys: str):
    """Build a finder for scroll_dialog_for requiring listed row child nodes to be present and visible."""
    def _find(xml_text: str):
        row = find_device_row(xml_text, device_name)
        if row is None:
            return None, None
        return row, tuple(row.get(k) for k in required_keys)
    return _find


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


def wait_dialog_settle(out_dir: Path, name: str, max_tries: int = 5):
    xml = dump_ui(out_dir, name)
    st = dialog_state(xml)
    for _ in range(max_tries):
        if not st["is_starting"]:
            break
        time.sleep(1.5)
        xml = dump_ui(out_dir, name)
        st = dialog_state(xml)
    return xml, st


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


def http_req(path, method="GET", data=None, cookie_jar=None, follow_redirect=True, timeout=10, extra_headers=None):
    handlers = []
    if cookie_jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cookie_jar))
    if not follow_redirect:
        handlers.append(NoRedirect())
    opener = urllib.request.build_opener(*handlers)
    body_bytes = None
    headers = dict(extra_headers or {})
    if data is not None:
        body_bytes = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=body_bytes, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.headers, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read().decode("utf-8", errors="replace")


def get_set_cookies(hdrs) -> list:
    if hdrs is None:
        return []
    if hasattr(hdrs, "get_all"):
        return list(hdrs.get_all("Set-Cookie") or [])
    return [v for k, v in hdrs.items() if k.lower() == "set-cookie"]


def parse_set_cookie_map(hdrs) -> dict:
    """Return {cookie_name: (value, raw_header_line)} preserving all duplicate Set-Cookie headers."""
    out = {}
    for line in get_set_cookies(hdrs):
        first = line.split(";", 1)[0]
        if "=" not in first:
            continue
        k, v = first.split("=", 1)
        out[k.strip()] = (v.strip(), line)
    return out


def cookie_has_flags(raw_line: str, *, expected_max_age=None) -> bool:
    if not raw_line:
        return False
    lower = raw_line.lower()
    if "httponly" not in lower or "samesite=strict" not in lower or "path=/" not in lower:
        return False
    if expected_max_age is not None:
        if f"max-age={expected_max_age}" not in lower:
            return False
    return True


def has_clear_cookie(hdrs, name: str) -> bool:
    cmap = parse_set_cookie_map(hdrs)
    if name not in cmap:
        return False
    val, raw = cmap[name]
    return val == "" and "max-age=0" in raw.lower()


def server_is_up(timeout: float = 2.0) -> bool:
    try:
        st, _, body = http_req("/api/ping", timeout=timeout)
        return st == 200 and '"ok":true' in body
    except Exception:
        return False


def parse_json(body: str) -> dict:
    try:
        obj = json.loads(body)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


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
            strip_vis = page.locator("#tvStripBtn").is_visible()
            trust_txt = page.locator("#trustFooter").inner_text() if page.locator("#trustFooter").is_visible() else ""
            page.screenshot(path=str(out_dir / "web_remote_02_dpad.png"), full_page=True)

            media_tab_btn = page.locator('button[data-tab="media"]')
            media_tab_btn.click()
            page.wait_for_timeout(600)
            media_tab = page.locator("#tab-media:not(.hidden)")
            media_tab_active = media_tab_btn.get_attribute("aria-selected") == "true"
            seek_cmds_ok = media_tab_active and media_tab.is_visible()
            seek_err = ""
            if not media_tab_active:
                seek_err = "media_tab:not_selected"
            elif seek_cmds_ok:
                for cmd in ("seek_back_30", "seek_back_10", "seek_fwd_10", "seek_fwd_30"):
                    btn = media_tab.locator(f'button[data-cmd="{cmd}"]')
                    if not (btn.is_visible() and btn.is_enabled()):
                        seek_cmds_ok = False
                        seek_err = f"{cmd}:hidden_or_disabled"
                        break
                    try:
                        btn.click(trial=True, timeout=3000)
                    except Exception as click_err:
                        seek_cmds_ok = False
                        seek_err = f"{cmd}:{type(click_err).__name__}"
                        break
            seekbar_exists = media_tab.locator("#seekBar").count() == 1
            page.screenshot(path=str(out_dir / "web_remote_03_media.png"), full_page=True)

            input_tab_btn = page.locator('button[data-tab="input"]')
            input_tab_btn.click()
            page.wait_for_timeout(600)
            input_tab = page.locator("#tab-input:not(.hidden)")
            input_tab_ok = False
            input_err = ""
            if input_tab_btn.get_attribute("aria-selected") != "true":
                input_err = "input_tab:not_selected"
            elif not input_tab.is_visible():
                input_err = "tab_input:hidden"
            else:
                missing_input_els = [
                    sel
                    for sel in ("#searchInput", "#btnSendSearch", "#btnSendText", "#btnClearText", "#iptvUrl", "#btnAddIptv")
                    if not input_tab.locator(sel).is_visible()
                ]
                numpad_count = input_tab.locator("#numpad button").count()
                if missing_input_els:
                    input_err = f"hidden={','.join(missing_input_els)}"
                elif numpad_count != 10:
                    input_err = f"numpad={numpad_count}"
                else:
                    input_tab_ok = True
            page.screenshot(path=str(out_dir / "web_remote_04_text.png"), full_page=True)
            check(
                report,
                "browser_live_remote_screenshots",
                strip_vis and seek_cmds_ok and seekbar_exists and input_tab_ok and "Đã lưu thiết bị" in trust_txt,
                f"captured 4 views strip={strip_vis} seekBtns={seek_cmds_ok} seekBar={seekbar_exists} inputTab={input_tab_ok} trust={bool(trust_txt)}"
                + (f" seekErr={seek_err}" if seek_err else "")
                + (f" inputErr={input_err}" if input_err else ""),
            )

            # Trusted device cookie-only auto-login + 2-tap logout revocation in real Chromium
            cookies = ctx.cookies()
            dev_cookie = next((c for c in cookies if c.get("name") == "kl_device"), None)
            pw_dev_tok = (dev_cookie or {}).get("value", "")
            dev_expires_ok = float(dev_cookie.get("expires", -1)) > time.time() + 80 * 86400 if dev_cookie else False
            dev_cookie_ok = (
                dev_cookie is not None
                and bool(HEX64_RE.match(pw_dev_tok))
                and bool(dev_cookie.get("httpOnly"))
                and str(dev_cookie.get("sameSite", "")).lower() == "strict"
                and dev_expires_ok
            )
            relogin_ok = False
            logout_2tap_ok = False
            server_401_ok = False
            relogin_detail = "missing kl_device cookie"
            if dev_cookie_ok:
                ctx.clear_cookies()
                ctx.add_cookies([dev_cookie])
                page.goto(BASE + "/", wait_until="networkidle", timeout=15000)
                page.wait_for_timeout(1200)
                remote_vis = page.locator("#remoteView").is_visible()
                auth_hidden = page.locator("#authView").is_hidden()
                trust_after = page.locator("#trustFooter").inner_text() if page.locator("#trustFooter").is_visible() else ""
                relogin_ok = remote_vis and auth_hidden and "Đã lưu thiết bị" in trust_after
                page.screenshot(path=str(out_dir / "web_remote_05_trusted_relogin.png"), full_page=True)

                # 2-tap logout: 1st tap arms confirming state without logging out
                logout_btn = page.locator("#btnLogout")
                logout_btn.click()
                page.wait_for_timeout(300)
                cls_after_1 = logout_btn.get_attribute("class") or ""
                still_in_remote = page.locator("#remoteView").is_visible()
                # 2nd tap revokes session + trusted device
                logout_btn.click()
                page.wait_for_timeout(800)
                auth_shown = page.locator("#authView").is_visible()
                remote_hidden = page.locator("#remoteView").is_hidden()
                page.screenshot(path=str(out_dir / "web_remote_06_after_logout.png"), full_page=True)
                # Reload confirms revoked device stays on PIN screen
                page.goto(BASE + "/", wait_until="networkidle", timeout=15000)
                page.wait_for_timeout(800)
                stayed_auth = page.locator("#authView").is_visible()
                logout_2tap_ok = (
                    "confirming" in cls_after_1
                    and still_in_remote
                    and auth_shown
                    and remote_hidden
                    and stayed_auth
                )
                st_srv, hdrs_srv, _ = http_req(
                    "/api/state",
                    extra_headers={"Cookie": f"kl_device={pw_dev_tok}"},
                )
                server_401_ok = st_srv == 401 and has_clear_cookie(hdrs_srv, "kl_device")
                relogin_detail = (
                    f"relogin={relogin_ok} logout2tap={logout_2tap_ok} "
                    f"confirm={('confirming' in cls_after_1)} stayedAuth={stayed_auth} srvAfter={st_srv}"
                )
            check(
                report,
                "browser_kl_device_auto_login_and_logout_2tap",
                dev_cookie_ok and relogin_ok and logout_2tap_ok and server_401_ok,
                relogin_detail,
            )
            browser.close()
    except Exception as e:
        check(report, "browser_live_remote_screenshots", False, str(e))
        check(report, "browser_kl_device_auto_login_and_logout_2tap", False, str(e))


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
    adb("forward", f"tcp:{REMOTE_PORT}", f"tcp:{REMOTE_PORT}", check=True)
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

    # Saved trusted devices row opens dialog WITHOUT starting the HTTP server (cold start default is OFF)
    dev_row = find_node(xml_set, text_contains="thiết bị điều khiển đã lưu")
    check(report, "settings_remote_devices_row_visible", dev_row is not None, (dev_row or {}).get("bounds", "missing"))
    cold_saved_ok = False
    cold_saved_detail = "row missing"
    if dev_row is not None:
        tap_node(dev_row, wait_s=1.8)
        screencap(out_dir, f"{args.mode}_02b_devices_dialog_cold_off")
        xml_dev_cold = dump_ui(out_dir, f"{args.mode}_02b_devices_dialog_cold_off")
        st_cold = dialog_state(xml_dev_cold)
        has_dev_section = (
            find_node(xml_dev_cold, res_id_suffix=":id/remoteDevicesTitle") is not None
            or "thiết bị đã lưu" in xml_dev_cold.lower()
        )
        has_empty_msg = "chưa có thiết bị nào" in xml_dev_cold.lower() or "0/12" in xml_dev_cold.lower()
        http_off = not server_is_up(timeout=2.0)
        cold_saved_ok = (
            has_dev_section
            and has_empty_msg
            and not st_cold["is_on_or_starting"]
            and http_off
        )
        cold_saved_detail = (
            f"section={has_dev_section} empty={has_empty_msg} "
            f"ui_on={st_cold['is_on_or_starting']} http_off={http_off}"
        )
        adb("shell", "input", "keyevent", "KEYCODE_BACK")
        time.sleep(1.0)
        xml_set = dump_ui(out_dir, f"{args.mode}_02c_settings_after_devices")
        row = find_node(xml_set, text_contains="điều khiển bằng điện thoại")
    check(report, "saved_devices_row_opens_without_starting_server", cold_saved_ok, cold_saved_detail)

    if row is not None:
        tap_node(row, wait_s=2.0)
    xml_dlg_open, st_open = wait_dialog_settle(out_dir, f"{args.mode}_03_remote_dialog_open", max_tries=4)
    screencap(out_dir, f"{args.mode}_03_remote_dialog_open")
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
        xml_dlg_on, st_on = wait_dialog_settle(out_dir, f"{args.mode}_04_remote_dialog_on", max_tries=4)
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

    # D-pad focus trap check inside RemoteControlDialog (TV only, no saved devices yet)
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

        # Authenticate once with PIN1 (iPhone UA) so we can verify both cookies & PIN rotation revokes device
        old_jar = http.cookiejar.CookieJar()
        st, hdrs, _ = http_req(
            f"/?t={pin1}",
            cookie_jar=old_jar,
            follow_redirect=False,
            extra_headers={"User-Agent": TEST_IPHONE_UA},
        )
        cmap1 = parse_set_cookie_map(hdrs)
        sess1_val, sess1_line = cmap1.get("kl_session", ("", ""))
        dev1_val, dev1_line = cmap1.get("kl_device", ("", ""))
        check(
            report,
            "qr_redirect_sets_secure_cookie",
            st == 302 and bool(HEX32_RE.match(sess1_val)) and cookie_has_flags(sess1_line),
            f"status={st} sess_len={len(sess1_val)} flags={cookie_has_flags(sess1_line)}",
        )
        dev1_max90d = f"max-age={DEVICE_COOKIE_MAX_AGE}" in dev1_line.lower()
        check(
            report,
            "qr_redirect_sets_device_cookie_90d",
            st == 302 and bool(HEX64_RE.match(dev1_val)) and cookie_has_flags(dev1_line, expected_max_age=DEVICE_COOKIE_MAX_AGE),
            f"status={st} dev_len={len(dev1_val)} max90d={dev1_max90d}",
        )

        # Rotate PIN via real UI button "Đổi mã PIN" -> revokes old session, old PIN AND old trusted device
        btn_regen = find_node(xml_dlg_on, res_id_suffix=":id/btnRemoteRegenPin") or find_node(xml_dlg_on, text_contains="đổi mã pin")
        pin = pin1
        if btn_regen is not None:
            tap_node(btn_regen, wait_s=1.2)
            xml_rot = dump_ui(out_dir, f"{args.mode}_04c_pin_rotated")
            pin2 = re.sub(r"\D+", "", (find_node(xml_rot, res_id_suffix=":id/remotePinText") or {}).get("text", ""))
            st_old_cookie, _, _ = http_req("/api/state", cookie_jar=old_jar)
            st_old_pin, _, _ = http_req("/api/auth", method="POST", data={"pin": pin1})
            rot_ok = len(pin2) == 6 and pin2 != pin1 and st_old_cookie == 401 and st_old_pin == 401
            check(report, "pin_rotation_revokes_old_session", rot_ok, f"rotated={pin2 != pin1} old_cookie={st_old_cookie} old_pin={st_old_pin}")

            # Verify raw old kl_device cookie (without kl_session) is ALSO blocked & cleared after PIN rotation
            st_old_dev, hdrs_old_dev, _ = http_req(
                "/api/state",
                extra_headers={"Cookie": f"kl_device={dev1_val}", "User-Agent": TEST_IPHONE_UA},
            )
            cleared_dev = has_clear_cookie(hdrs_old_dev, "kl_device")
            check(
                report,
                "pin_rotation_revokes_trusted_device",
                bool(dev1_val) and st_old_dev == 401 and cleared_dev,
                f"old_device_http={st_old_dev} cleared_cookie={cleared_dev}",
            )
            if len(pin2) == 6:
                pin = pin2
        else:
            check(report, "pin_rotation_revokes_old_session", False, "btnRemoteRegenPin missing")
            check(report, "pin_rotation_revokes_trusted_device", False, "btnRemoteRegenPin missing")

        bad_pin = "000000" if pin != "000000" else "999999"
        st, _, body = http_req("/api/auth", method="POST", data={"pin": bad_pin})
        check(report, "api_auth_bad_pin_401", st == 401, f"{st} {body[:120]}")

        # Serve real index.html checks (existing guide/isLive + new upgraded web remote elements)
        st, _, html = http_req("/")
        html_plain = re.sub(r"\s+", " ", re.sub(r"</?b\b[^>]*>", "", html, flags=re.IGNORECASE))
        has_guide = (
            "Mở Điều khiển trên màn hình chính TV để xem mã PIN 6 số hoặc quét mã QR."
        ) in html_plain
        has_is_live = "const isLive = m.mode === 'live';" in html
        check(
            report,
            "live_index_html_updated",
            st == 200 and has_guide and has_is_live,
            f"status={st} len={len(html)} guide={has_guide} isLive={has_is_live}",
        )

        upgraded_markers = {
            "tv_strip": 'id="tvStripBtn"' in html and 'id="stripTitle"' in html,
            "seek_btns": all(f'data-cmd="{c}"' in html for c in ("seek_back_30", "seek_back_10", "seek_fwd_10", "seek_fwd_30")),
            "seek_bar": 'id="seekBar"' in html and "'seek_to'" in html,
            "reconnect_banner": 'id="connBanner"' in html and 'id="btnRetryConn"' in html and "updateConnBanner" in html,
            "logout_2tap": 'id="btnLogout"' in html and "logoutConfirming" in html and "Chạm lần nữa để đăng xuất & quên thiết bị" in html,
            "trust_footer": 'id="trustFooter"' in html and "deviceTtlDays" in html,
        }
        missing_markers = [k for k, ok in upgraded_markers.items() if not ok]
        check(
            report,
            "web_remote_upgraded_ui_elements",
            st == 200 and not missing_markers,
            f"missing={missing_markers}" if missing_markers else "all 6 upgraded feature groups present",
        )

        # Pair primary client via POST /api/auth with Android Pixel 8 Pro Chrome UA
        st_auth, hdrs_auth, body_auth = http_req(
            "/api/auth",
            method="POST",
            data={"pin": pin},
            extra_headers={"User-Agent": TEST_ANDROID_UA},
        )
        auth_json = parse_json(body_auth)
        cmap_auth = parse_set_cookie_map(hdrs_auth)
        sess_token, sess_line = cmap_auth.get("kl_session", ("", ""))
        dev_token, dev_line = cmap_auth.get("kl_device", ("", ""))
        auth_trusted_ok = (
            st_auth == 200
            and auth_json.get("ok") is True
            and auth_json.get("trusted") is True
            and auth_json.get("deviceName") == EXPECTED_ANDROID_NAME
            and auth_json.get("deviceTtlDays") == 90
            and bool(auth_json.get("deviceId"))
            and bool(HEX32_RE.match(sess_token))
            and cookie_has_flags(sess_line)
            and bool(HEX64_RE.match(dev_token))
            and cookie_has_flags(dev_line, expected_max_age=DEVICE_COOKIE_MAX_AGE)
        )
        check(
            report,
            "api_auth_pin_issues_trusted_device",
            auth_trusted_ok,
            f"http={st_auth} trusted={auth_json.get('trusted')} name={auth_json.get('deviceName')!r} ttl={auth_json.get('deviceTtlDays')} dev_len={len(dev_token)}",
        )
        active_sess = sess_token
        active_cookie = f"kl_session={active_sess}; kl_device={dev_token}"

        # Auth state & security checks
        st, _, body = http_req("/api/state", extra_headers={"Cookie": active_cookie, "User-Agent": TEST_ANDROID_UA})
        check(report, "api_state_auth_200", st == 200 and '"ok":true' in body, f"{st} {body[:180]}")

        st, _, body = http_req(
            "/api/command",
            method="POST",
            data={"cmd": "exec_shell"},
            extra_headers={"Cookie": active_cookie, "User-Agent": TEST_ANDROID_UA},
        )
        check(report, "api_command_allowlist_blocks_bad", st == 400 and "unknown_command" in body, f"{st} {body[:120]}")

        st, _, body = http_req(
            "/api/iptv/add",
            method="POST",
            data={"url": "ftp://bad.local/x.m3u", "name": "test"},
            extra_headers={"Cookie": active_cookie, "User-Agent": TEST_ANDROID_UA},
        )
        check(report, "api_iptv_rejects_invalid_scheme", st == 400, f"{st} {body[:140]}")

        # Verify saved trusted device appears on dialog UI (name, Đang kết nối, IP, count 1/12, Xóa / Xóa tất cả)
        time.sleep(1.5)
        xml_dev_ui, dev_entry = scroll_dialog_for(
            out_dir,
            f"{args.mode}_04d_dialog_saved_device",
            device_row_finder(EXPECTED_ANDROID_NAME, "meta_node", "remove_btn"),
            max_scrolls=4,
            direction="down",
        )
        screencap(out_dir, f"{args.mode}_04d_dialog_saved_device")
        count_node = find_node(xml_dev_ui, res_id_suffix=":id/remoteDevicesCount")
        clear_btn_node = find_node(xml_dev_ui, res_id_suffix=":id/btnRemoteClearDevices")
        count_txt = (count_node or {}).get("text", "")
        meta_txt = (dev_entry or {}).get("meta", "")
        ui_dev_ok = (
            dev_entry is not None
            and "đang kết nối" in meta_txt.lower()
            and bool(IP_RE.search(meta_txt))
            and (dev_entry or {}).get("remove_btn") is not None
            and clear_btn_node is not None
            and "1/12" in count_txt
        )
        check(
            report,
            "dialog_shows_saved_trusted_device",
            ui_dev_ok,
            f"count={count_txt!r} found={dev_entry is not None} meta={meta_txt!r} clearBtn={clear_btn_node is not None}",
        )

        # Persist & full process restart test: disable server -> force-stop -> cold launch (stays OFF) -> reload saved device ("Đã ngắt")
        adb("shell", "input", "keyevent", "KEYCODE_BACK")
        time.sleep(0.8)
        adb("shell", "am", "start", "-W", "-n", MAIN_ACT, "--ei", "tab", "4")
        time.sleep(2.0)
        xml_set_r = dump_ui(out_dir, f"{args.mode}_04e_settings_pre_restart")
        row_r = find_node(xml_set_r, text_contains="điều khiển bằng điện thoại")
        disabled_before_kill = False
        if row_r is not None:
            tap_node(row_r, wait_s=1.5)
            xml_dlg_r, st_r = wait_dialog_settle(out_dir, f"{args.mode}_04e_dialog_pre_restart", max_tries=4)
            btn_off_r = st_r["btn_toggle"] or find_node(xml_dlg_r, text_contains="tắt kết nối")
            if btn_off_r is not None and "tắt kết nối" in (btn_off_r.get("text") or "").lower():
                tap_node(btn_off_r, wait_s=2.5)
                disabled_before_kill = not server_is_up(timeout=2.0)

        adb("shell", "am", "force-stop", PKG)
        time.sleep(1.5)
        adb("shell", "am", "start", "-W", "-n", MAIN_ACT)
        time.sleep(4.0)
        cold_off_after_kill = not server_is_up(timeout=2.0)

        adb("shell", "am", "start", "-W", "-n", MAIN_ACT, "--ei", "tab", "4")
        time.sleep(2.5)
        xml_set_after_kill = dump_ui(out_dir, f"{args.mode}_04f_settings_after_kill")
        dev_row_after = find_node(xml_set_after_kill, text_contains="thiết bị điều khiển đã lưu")
        disconn_ok = False
        disconn_detail = f"disabled_before_kill={disabled_before_kill} cold_off={cold_off_after_kill} row={dev_row_after is not None}"
        if dev_row_after is not None:
            tap_node(dev_row_after, wait_s=1.8)
            xml_disconn, disconn_entry = scroll_dialog_for(
                out_dir,
                f"{args.mode}_04f_saved_device_disconnected",
                device_row_finder(EXPECTED_ANDROID_NAME, "meta_node"),
                max_scrolls=4,
                direction="down",
            )
            screencap(out_dir, f"{args.mode}_04f_saved_device_disconnected")
            st_disconn = dialog_state(xml_disconn)
            still_off_in_dlg = not server_is_up(timeout=2.0) and not st_disconn["is_on_or_starting"]
            dmeta = (disconn_entry or {}).get("meta", "")
            disconn_ok = (
                disabled_before_kill
                and cold_off_after_kill
                and still_off_in_dlg
                and disconn_entry is not None
                and "đã ngắt" in dmeta.lower()
                and bool(IP_RE.search(dmeta))
            )
            disconn_detail = (
                f"disabled={disabled_before_kill} cold_off={cold_off_after_kill} "
                f"still_off={still_off_in_dlg} found={disconn_entry is not None} meta={dmeta!r}"
            )
            adb("shell", "input", "keyevent", "KEYCODE_BACK")
            time.sleep(0.8)
        check(report, "dialog_saved_device_disconnected_after_restart", disconn_ok, disconn_detail)

        # Restart server via 1-tap Settings row, then reconnect using ONLY kl_device cookie (no PIN, no kl_session)
        xml_set_up = dump_ui(out_dir, f"{args.mode}_04g_settings_restart")
        row_up = find_node(xml_set_up, text_contains="điều khiển bằng điện thoại")
        restarted_ok = False
        if row_up is not None:
            tap_node(row_up, wait_s=2.0)
            xml_up, st_up = wait_dialog_settle(out_dir, f"{args.mode}_04g_dialog_restarted", max_tries=5)
            if not st_up["is_on_or_starting"] and st_up["btn_toggle"] is not None:
                tap_node(st_up["btn_toggle"], wait_s=2.5)
                xml_up, st_up = wait_dialog_settle(out_dir, f"{args.mode}_04g_dialog_restarted", max_tries=5)
            if st_up["is_ready"]:
                pin = st_up["pin"]
                adb("forward", f"tcp:{REMOTE_PORT}", f"tcp:{REMOTE_PORT}", check=True)
                time.sleep(0.5)
                restarted_ok = server_is_up(timeout=2.5)
            screencap(out_dir, f"{args.mode}_04g_dialog_restarted")

        reconnect_ok = False
        reconnect_detail = f"restarted={restarted_ok}"
        if restarted_ok and dev_token:
            st_rc, hdrs_rc, body_rc = http_req(
                "/api/state",
                extra_headers={"Cookie": f"kl_device={dev_token}", "User-Agent": TEST_ANDROID_UA},
            )
            rc_json = parse_json(body_rc)
            cmap_rc = parse_set_cookie_map(hdrs_rc)
            new_sess, new_sess_line = cmap_rc.get("kl_session", ("", ""))
            renew_dev, renew_dev_line = cmap_rc.get("kl_device", ("", ""))

            # Also fire a real TV navigation command using ONLY kl_device (no kl_session cookie sent)
            st_rc_cmd, _, _ = http_req(
                "/api/command",
                method="POST",
                data={"cmd": "tab_sports"},
                extra_headers={"Cookie": f"kl_device={dev_token}", "User-Agent": TEST_ANDROID_UA},
            )
            time.sleep(3.0)
            screencap(out_dir, f"{args.mode}_04h_trusted_reconnect_sports")
            xml_rc_sports = dump_ui(out_dir, f"{args.mode}_04h_trusted_reconnect_sports")
            sports_match = any(k in xml_rc_sports.lower() for k in ("bóng đá", "socolive", "cardroot"))

            reconnect_ok = (
                st_rc == 200
                and rc_json.get("ok") is True
                and rc_json.get("trusted") is True
                and rc_json.get("deviceName") == EXPECTED_ANDROID_NAME
                and bool(HEX32_RE.match(new_sess))
                and new_sess != sess_token
                and cookie_has_flags(new_sess_line)
                and renew_dev == dev_token
                and cookie_has_flags(renew_dev_line, expected_max_age=DEVICE_COOKIE_MAX_AGE)
                and st_rc_cmd == 200
                and sports_match
            )
            if HEX32_RE.match(new_sess):
                active_sess = new_sess
                active_cookie = f"kl_session={active_sess}; kl_device={dev_token}"
            renewed90d = f"max-age={DEVICE_COOKIE_MAX_AGE}" in renew_dev_line.lower()
            reconnect_detail = (
                f"state={st_rc} trusted={rc_json.get('trusted')} new_sess={new_sess != sess_token} "
                f"renewed90d={renewed90d} "
                f"cmd={st_rc_cmd} sports={sports_match}"
            )
        check(report, "trusted_device_cookie_reconnect_after_restart", reconnect_ok, reconnect_detail)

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
            st, _, _ = http_req(
                "/api/command",
                method="POST",
                data=payload,
                extra_headers={"Cookie": active_cookie, "User-Agent": TEST_ANDROID_UA},
            )
            time.sleep(wait_s)
            screencap(out_dir, shot_name)
            xml_step = dump_ui(out_dir, shot_name)
            check(report, f"remote_cmd_{cmd_name}", st == 200 and pred(xml_step), f"http={st} xml_match={pred(xml_step)}")

        # Hub badge check when server running
        http_req(
            "/api/command",
            method="POST",
            data={"cmd": "tab_hub"},
            extra_headers={"Cookie": active_cookie, "User-Agent": TEST_ANDROID_UA},
        )
        time.sleep(1.5)
        xml_hub_on = dump_ui(out_dir, f"{args.mode}_11_hub_remote_on")
        screencap(out_dir, f"{args.mode}_11_hub_remote_on")
        badge = find_node(xml_hub_on, res_id_suffix=":id/hubRemoteBadge")
        check(report, "hub_remote_badge_visible_when_on", badge is not None, (badge or {}).get("bounds", "missing"))

        # Revoke saved trusted device from TV/Phone dialog UI -> active session & kl_device immediately return 401
        http_req("/api/state", extra_headers={"Cookie": active_cookie, "User-Agent": TEST_ANDROID_UA})
        adb("shell", "am", "start", "-W", "-n", MAIN_ACT, "--ei", "tab", "4")
        time.sleep(2.0)
        xml_set_rv = dump_ui(out_dir, f"{args.mode}_11b_settings_before_revoke")
        dev_row_rv = find_node(xml_set_rv, text_contains="thiết bị điều khiển đã lưu")
        revoke_ok = False
        revoke_detail = "settings row missing"
        if dev_row_rv is not None:
            tap_node(dev_row_rv, wait_s=1.8)
            xml_before_rv, rv_entry = scroll_dialog_for(
                out_dir,
                f"{args.mode}_11b_dialog_before_revoke",
                device_row_finder(EXPECTED_ANDROID_NAME, "meta_node", "remove_btn"),
                max_scrolls=4,
                direction="down",
            )
            screencap(out_dir, f"{args.mode}_11b_dialog_before_revoke")
            rm_btn = (rv_entry or {}).get("remove_btn")
            if rm_btn is None:
                revoke_detail = f"remove button missing for {EXPECTED_ANDROID_NAME}"
            else:
                was_connected = "đang kết nối" in (rv_entry or {}).get("meta", "").lower()
                tap_node(rm_btn, wait_s=1.2)
                xml_after_rv = dump_ui(out_dir, f"{args.mode}_11c_dialog_after_revoke")
                screencap(out_dir, f"{args.mode}_11c_dialog_after_revoke")
                st_after_both, _, _ = http_req(
                    "/api/state",
                    extra_headers={"Cookie": active_cookie, "User-Agent": TEST_ANDROID_UA},
                )
                st_after_dev, hdrs_after_dev, _ = http_req(
                    "/api/state",
                    extra_headers={"Cookie": f"kl_device={dev_token}", "User-Agent": TEST_ANDROID_UA},
                )
                st_after_cmd, _, _ = http_req(
                    "/api/command",
                    method="POST",
                    data={"cmd": "tab_hub"},
                    extra_headers={"Cookie": active_cookie, "User-Agent": TEST_ANDROID_UA},
                )
                gone_from_ui = find_device_row(xml_after_rv, EXPECTED_ANDROID_NAME) is None
                cleared_after_rv = has_clear_cookie(hdrs_after_dev, "kl_device")
                revoke_ok = (
                    was_connected
                    and st_after_both == 401
                    and st_after_dev == 401
                    and st_after_cmd == 401
                    and cleared_after_rv
                    and gone_from_ui
                )
                revoke_detail = (
                    f"was_conn={was_connected} sess={st_after_both} dev={st_after_dev} "
                    f"cmd={st_after_cmd} cleared={cleared_after_rv} gone_ui={gone_from_ui}"
                )
        check(report, "dialog_revoke_device_returns_401", revoke_ok, revoke_detail)

        # Two-tap "Xóa tất cả" confirmation check (using a fresh iPad client)
        st_tmp, hdrs_tmp, _ = http_req(
            "/api/auth",
            method="POST",
            data={"pin": pin},
            extra_headers={"User-Agent": TEST_IPAD_UA},
        )
        cmap_tmp = parse_set_cookie_map(hdrs_tmp)
        tmp_sess = cmap_tmp.get("kl_session", ("", ""))[0]
        tmp_dev = cmap_tmp.get("kl_device", ("", ""))[0]
        clear_all_ok = False
        clear_all_detail = f"tmp_auth={st_tmp}"
        if st_tmp == 200 and tmp_dev:
            time.sleep(1.6)
            xml_pre_clr, btn_clr = scroll_dialog_for(
                out_dir,
                f"{args.mode}_11d_before_clear_all",
                lambda x: (find_node(x, res_id_suffix=":id/btnRemoteClearDevices"), find_node(x, res_id_suffix=":id/btnRemoteClearDevices")),
                max_scrolls=4,
                direction="down",
            )
            screencap(out_dir, f"{args.mode}_11d_before_clear_all")
            if btn_clr is None:
                clear_all_detail = "btnRemoteClearDevices missing"
            else:
                t0 = time.monotonic()
                tap_node(btn_clr, wait_s=0.25)
                xml_confirm = dump_ui(out_dir, f"{args.mode}_11d_confirm_clear_all")
                btn_confirm = find_node(xml_confirm, res_id_suffix=":id/btnRemoteClearDevices")
                confirm_txt = (btn_confirm or {}).get("text", "")
                armed_ok = "xác nhận xóa" in confirm_txt.lower()
                st_mid, _, _ = http_req(
                    "/api/state",
                    extra_headers={"Cookie": f"kl_device={tmp_dev}", "User-Agent": TEST_IPAD_UA},
                )
                still_alive_after_1 = st_mid == 200
                elapsed = time.monotonic() - t0
                if elapsed < 3.4 and btn_confirm is not None:
                    tap_node(btn_confirm, wait_s=1.0)
                else:
                    # Wait for the 4s confirm timeout to reset cleanly, then execute 2 rapid taps
                    time.sleep(1.2)
                    tap_node(btn_clr, wait_s=0.35)
                    tap_node(btn_clr, wait_s=1.0)
                xml_post_clr = dump_ui(out_dir, f"{args.mode}_11e_after_clear_all")
                screencap(out_dir, f"{args.mode}_11e_after_clear_all")
                st_post_both, _, _ = http_req(
                    "/api/state",
                    extra_headers={"Cookie": f"kl_session={tmp_sess}; kl_device={tmp_dev}", "User-Agent": TEST_IPAD_UA},
                )
                st_post_dev, hdrs_post_dev, _ = http_req(
                    "/api/state",
                    extra_headers={"Cookie": f"kl_device={tmp_dev}", "User-Agent": TEST_IPAD_UA},
                )
                btn_gone = find_node(xml_post_clr, res_id_suffix=":id/btnRemoteClearDevices") is None
                empty_shown = "chưa có thiết bị nào" in xml_post_clr.lower() or "0/12" in xml_post_clr.lower()
                clear_all_ok = (
                    armed_ok
                    and still_alive_after_1
                    and st_post_both == 401
                    and st_post_dev == 401
                    and has_clear_cookie(hdrs_post_dev, "kl_device")
                    and btn_gone
                    and empty_shown
                )
                clear_all_detail = (
                    f"armed={armed_ok} mid={st_mid} post_both={st_post_both} "
                    f"post_dev={st_post_dev} btn_gone={btn_gone} empty={empty_shown} dt={elapsed:.2f}s"
                )
        check(report, "dialog_clear_all_devices_two_tap", clear_all_ok, clear_all_detail)

        # Close dialog if still open before logout/disable checks
        adb("shell", "input", "keyevent", "KEYCODE_BACK")
        time.sleep(0.8)

        # Logout revokes BOTH session AND trusted device server-side
        logout_jar = http.cookiejar.CookieJar()
        st_lo_auth, hdrs_lo_auth, _ = http_req(
            "/api/auth",
            method="POST",
            data={"pin": pin},
            cookie_jar=logout_jar,
            extra_headers={"User-Agent": TEST_IPAD_UA},
        )
        cmap_lo = parse_set_cookie_map(hdrs_lo_auth)
        lo_sess = cmap_lo.get("kl_session", ("", ""))[0]
        lo_dev = cmap_lo.get("kl_device", ("", ""))[0]
        st, _, _ = http_req("/api/logout", method="POST", cookie_jar=logout_jar)
        st_after_sess, _, _ = http_req("/api/state", extra_headers={"Cookie": f"kl_session={lo_sess}"})
        st_after_dev, _, _ = http_req("/api/state", extra_headers={"Cookie": f"kl_device={lo_dev}"})
        check(
            report,
            "api_logout_revokes_session",
            st_lo_auth == 200 and st == 200 and bool(lo_sess) and bool(lo_dev) and st_after_sess == 401 and st_after_dev == 401,
            f"logout={st} after_sess={st_after_sess} after_dev={st_after_dev}",
        )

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
