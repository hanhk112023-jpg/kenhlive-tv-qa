#!/usr/bin/env python3
"""Lay danh sach node proxy VN tu subscription YunaGRP (hoac URL ghi de)
va build config sing-box cho CI: mixed inbound 127.0.0.1:7891 + route final = nhom
urltest tu chon node VN con song.

Doc URL tu bien moi truong YUNA_SUB_URL (hoac tham so thu 2). Neu thieu URL,
khong tai duoc file, hoac khong co node proxy VN nao -> exit nonzero
(workflow FAIL ON AO, tuyet doi khong chay khong proxy).

Ho tro them che do NODE DON LE: neu co bien moi truong YUNA_NODE_JSON (chuoi
JSON cua mot node, hoac duong dan file JSON) thi dung node do va bo qua
subscription — dung khi subscription hong. Node phai co flag VN.

Dung: python3 harness/gh_vn_to_singbox.py /tmp/singbox_ci.json [URL_GHI_DE] [NODE_JSON]
Chi dung thu vien chuan.
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request

UA = {"User-Agent": "sing-box/1.14.4"}
PROXY_TYPES = {"vmess", "vless", "trojan", "shadowsocks", "hysteria", "hysteria2", "tuic", "socks", "http"}


def ensure_singbox_flag(url):
    url = (url or "").strip()
    if not url:
        return ""
    parts = urllib.parse.urlsplit(url)
    q = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    if not any(k.lower() == "flag" for k, _ in q):
        q.append(("flag", "singbox"))
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(q), parts.fragment))


def fetch(url, tries=4, timeout=40):
    last = None
    for i in range(1, tries + 1):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
            if len(data) < 100:
                raise ValueError(f"file qua nho: {len(data)} byte")
            return data
        except Exception as e:  # noqa: BLE001 - retry moi loi tam thoi
            last = e
            print(f"fetch attempt {i}/{tries} failed: {e}", file=sys.stderr)
            if i < tries:
                time.sleep(15)
    raise SystemExit(f"Khong tai duoc subscription proxy VN: {last}")


def is_vn_node(outbound):
    if not isinstance(outbound, dict):
        return False
    if outbound.get("type") not in PROXY_TYPES:
        return False
    tag = str(outbound.get("tag") or "")
    upper = tag.upper()
    return ("🇻🇳" in tag) or ("VIETNAM" in upper) or ("VIET NAM" in upper) or ("HANOI" in upper) or ("HCM" in upper)


def build(raw):
    try:
        cfg = json.loads(raw)
    except Exception as e:
        raise SystemExit(f"Subscription proxy VN khong phai JSON sing-box hop le: {e}")
    outbounds = cfg.get("outbounds") or []
    vn_nodes = [o for o in outbounds if is_vn_node(o)]
    if not vn_nodes:
        raise SystemExit("Subscription khong co node proxy Viet Nam nao")
    vn_tags = [o["tag"] for o in vn_nodes if o.get("tag")]
    if not vn_tags:
        raise SystemExit("Cac node proxy Viet Nam khong co tag hop le")
    tag = "auto-vn"
    group = {
        "type": "urltest",
        "tag": tag,
        "outbounds": vn_tags,
        "url": "https://www.gstatic.com/generate_204",
        "interval": "30s",
        "tolerance": 100,
    }
    new_cfg = {
        "log": {"level": "info", "timestamp": True},
        "inbounds": [
            {"type": "mixed", "tag": "mixed-in",
             "listen": "127.0.0.1", "listen_port": 7891},
        ],
        "outbounds": vn_nodes + [group, {"type": "direct", "tag": "direct"}],
        "route": {"final": tag},
    }
    return new_cfg, tag, vn_nodes


def node_to_outbound(node):
    """Chuyen mot node JSON (dang export cua app proxy) thanh outbound sing-box.

    Luu y ve mapping (da kiem chung thuc te tren node YunaGRP):
    - VMess user id nam o truong "password"; truong "uuid" la id phien, KHONG
      dung duoc lam user id (thu bang uuid -> server reset ket noi).
    - Node phuc vu WS thuong tren cong 443 (khong TLS) du export khong co
      truong "tls"; bat TLS len -> connection reset. Chi bat TLS khi node ghi
      ro tls=true / obfs="wss".
    """
    if not isinstance(node, dict):
        raise SystemExit("YUNA_NODE_JSON khong phai JSON object")
    kind = str(node.get("type") or "").lower()
    if kind not in PROXY_TYPES:
        raise SystemExit(f"Node don le co type khong ho tro: {node.get('type')!r}")
    tag = str(node.get("title") or "vn-node")
    server = node.get("host") or node.get("ip") or node.get("server")
    if not server:
        raise SystemExit("Node don le thieu host")
    try:
        port = int(node.get("port") or 443)
    except (TypeError, ValueError):
        raise SystemExit(f"Node don le co port khong hop le: {node.get('port')!r}")

    ob = {"type": kind, "tag": tag, "server": server, "server_port": port}
    if kind in ("vmess", "vless"):
        uid = node.get("password") or node.get("uuid")
        if not uid:
            raise SystemExit("Node don le thieu user id (password/uuid)")
        ob["uuid"] = uid
        if kind == "vmess":
            try:
                ob["alter_id"] = int(node.get("alterId") or 0)
            except (TypeError, ValueError):
                ob["alter_id"] = 0
            ob["security"] = node.get("method") or "auto"
    elif kind == "trojan":
        ob["password"] = node.get("password") or ""
    elif kind == "shadowsocks":
        ob["password"] = node.get("password") or ""
        ob["method"] = node.get("method") or "aes-256-gcm"

    host_header = node.get("obfsParam") or node.get("peer") or ""
    obfs = str(node.get("obfs") or "").lower()
    if obfs in ("websocket", "ws", "wss"):
        tr = {"type": "ws", "path": node.get("path") or "/"}
        if host_header:
            tr["headers"] = {"Host": host_header}
        ob["transport"] = tr
    elif obfs == "grpc":
        ob["transport"] = {"type": "grpc", "service_name": (node.get("path") or "").lstrip("/")}

    tls_on = bool(node.get("tls")) or obfs == "wss"
    if tls_on:
        ob["tls"] = {"enabled": True}
        if host_header:
            ob["tls"]["server_name"] = host_header
    return ob


def build_from_node(raw):
    try:
        node = json.loads(raw)
    except Exception as e:
        raise SystemExit(f"YUNA_NODE_JSON khong phai JSON hop le: {e}")
    flag = str(node.get("flag") or "").upper()
    title = str(node.get("title") or "")
    if flag != "VN" and "🇻🇳" not in title:
        raise SystemExit("Node don le khong phai node Viet Nam (flag != VN) — DUNG, khong chay khong proxy VN")
    ob = node_to_outbound(node)
    cfg = {
        "log": {"level": "info", "timestamp": True},
        "inbounds": [
            {"type": "mixed", "tag": "mixed-in",
             "listen": "127.0.0.1", "listen_port": 7891},
        ],
        "outbounds": [ob, {"type": "direct", "tag": "direct"}],
        "route": {"final": ob["tag"]},
    }
    return cfg, ob["tag"], [ob]


def main():
    out_path = sys.argv[1] if len(sys.argv) > 1 else "/tmp/singbox_ci.json"
    raw_node = sys.argv[3] if len(sys.argv) > 3 else os.environ.get("YUNA_NODE_JSON", "")
    if raw_node.strip():
        raw_node = raw_node.strip()
        if not raw_node.startswith("{"):
            try:
                with open(raw_node) as f:
                    raw_node = f.read()
            except OSError as e:
                raise SystemExit(f"Khong doc duoc file node JSON: {e}")
        cfg, tag, nodes = build_from_node(raw_node)
        with open(out_path, "w") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        print(f"YUNA-VN node don le OK: tag={tag}, "
              f"server={(nodes[0].get('server'), nodes[0].get('server_port'))} -> {out_path}")
        return

    raw_url = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("YUNA_SUB_URL", "")
    url = ensure_singbox_flag(raw_url)
    if not url:
        raise SystemExit("Thieu YUNA_SUB_URL (secret subscription YunaGRP) va YUNA_NODE_JSON")
    cfg, tag, nodes = build(fetch(url))
    with open(out_path, "w") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    servers = sorted({(o.get("type"), o.get("server"), o.get("server_port")) for o in nodes})
    print(f"YUNA-VN proxy OK: {len(nodes)} node VN, urltest={tag}, "
          f"servers={servers} -> {out_path}")


if __name__ == "__main__":
    main()
