"""本地网页版盒子管理工具（仅用标准库）。

启动：python -m boxtool.web
浏览器打开 http://127.0.0.1:8765
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import threading
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .batch import apply_to_box, load_template, patch_network
from .boxclient import BoxClient, BoxError, DEFAULT_BOX_PASSWORD, SEC_LEVELS
from .ops import add_camera
from .xlsx import parse_xlsx, read_status, update_status

if getattr(sys, "frozen", False):
    # 打包成 exe 后：数据目录在 exe 同级，静态资源在解包目录
    ROOT = Path(sys.executable).resolve().parent
    _RES_DIR = Path(sys._MEIPASS)
else:
    ROOT = Path(__file__).resolve().parent.parent
    _RES_DIR = Path(__file__).resolve().parent

CONFIG_DIR = ROOT / "config"
BOXES_FILE = CONFIG_DIR / "boxes.json"
CSV_FILE = CONFIG_DIR / "boxes.csv"
TEMPLATE_FILE = CONFIG_DIR / "template.json"
INVENTORY_FILE = CONFIG_DIR / "inventory.json"
INVENTORY_XLSX = CONFIG_DIR / "inventory.xlsx"
XLSX_SRC_DIR = ROOT / "xlsx"
UI_FILE = _RES_DIR / "webui" / "index.html"
OUT_DIR = ROOT / "output"

SECTIONS = [
    {"key": "platinfo", "label": "上级平台(35114)"},
    {"key": "gb28181proxy", "label": "国标接入(28181)"},
    {"key": "devlist", "label": "相机/设备列表"},
    {"key": "cascadeinfo", "label": "共享国标编码"},
    {"key": "channels", "label": "通道参数(分辨率/等级)"},
    {"key": "transcode", "label": "转码加密开关"},
    {"key": "svacconfig", "label": "SVAC 配置"},
    {"key": "system_time", "label": "时间同步"},
    {"key": "netinfo", "label": "网络配置"},
]

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


# ---------- 数据读写 ----------

def load_boxes() -> list[dict]:
    if BOXES_FILE.exists():
        return json.loads(BOXES_FILE.read_text(encoding="utf-8"))
    boxes = []
    if CSV_FILE.exists():
        import csv
        with open(CSV_FILE, newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                if not (row.get("ip") or "").strip():
                    continue
                boxes.append({
                    "name": row.get("name") or row["ip"],
                    "ip": row["ip"].strip(),
                    "port": int(row.get("port") or 8000),
                    "user": row.get("user") or "Admin",
                    "password": row.get("password") or "",
                    "default_password": row.get("default_password") or "",
                })
        save_boxes(boxes)
    return boxes


def save_boxes(boxes: list[dict]) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    BOXES_FILE.write_text(json.dumps(boxes, ensure_ascii=False, indent=2), encoding="utf-8")


def find_box(boxes: list[dict], ip: str) -> dict:
    for box in boxes:
        if box["ip"] == ip:
            return box
    raise ValueError(f"未找到盒子 {ip}")


def _read_cache() -> dict:
    if INVENTORY_FILE.exists():
        return json.loads(INVENTORY_FILE.read_text(encoding="utf-8"))
    return {"groups": [], "updated": "", "file": ""}


def load_inventory() -> dict:
    """台账以表格文件为准：有原表时从表里解析行与状态，JSON 仅作缓存与待写队列。"""
    cache = _read_cache()
    name = cache.get("file") or ""
    src = (XLSX_SRC_DIR / name) if name else None
    if src and src.exists():
        try:
            parsed = parse_xlsx(src.read_bytes())
            status_x = read_status(src)
            status_j = {g["ip"]: g.get("status", {}) for g in cache.get("groups", [])}
            groups = parsed["groups"]
            for g in groups:
                sx = status_x.get(g["ip"]) or {}
                sj = status_j.get(g["ip"]) or {}
                if sx.get("configured"):
                    g["status"] = sx
                elif sj.get("configured"):
                    g["status"] = sj
                else:
                    g["status"] = {"configured": False, "time": "", "product_id": ""}
            return {"groups": groups, "updated": cache.get("updated", ""), "file": name}
        except Exception:  # noqa: BLE001
            pass
    return cache


def save_inventory(inv: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    INVENTORY_FILE.write_text(json.dumps(inv, ensure_ascii=False, indent=2), encoding="utf-8")


def sync_inventory_xlsx(inv: dict | None = None) -> dict:
    """把配置状态写回表格：工作副本 + 原表（xlsx/<文件名>，若存在）。"""
    inv = inv or _read_cache()
    status_by_ip = {g["ip"]: g.get("status", {}) for g in inv.get("groups", [])}
    targets = []
    if INVENTORY_XLSX.exists():
        targets.append(INVENTORY_XLSX)
    name = inv.get("file") or ""
    if name:
        src = XLSX_SRC_DIR / name
        if src.exists() and src not in targets:
            targets.append(src)
    result = {"written": [], "errors": []}
    for path in targets:
        try:
            update_status(path, status_by_ip)
            result["written"].append(str(path))
        except Exception as exc:  # noqa: BLE001 - 写表失败不影响主流程
            result["errors"].append({"path": str(path), "error": str(exc)})
    return result


def mark_inventory(ip: str, configured: bool, product: dict | None = None) -> dict:
    import time as _time
    inv = load_inventory()
    for group in inv.get("groups", []):
        if group.get("ip") == ip:
            group["status"] = {
                "configured": bool(configured),
                "time": _time.strftime("%Y-%m-%d %H:%M:%S") if configured else "",
                "product_id": (product or {}).get("ProductID", "") if configured else "",
                "product_name": (product or {}).get("ProductName", "") if configured else "",
            }
            break
    save_inventory(inv)
    return request_sync()


# ---------- 表格实时同步 ----------

_sync_evt = threading.Event()
_sync_lock = threading.Lock()
_sync_state: dict = {"dirty": False, "last": "", "written": [], "errors": [], "file": ""}


def request_sync() -> dict:
    """标记需要写表，并立即尝试一次；失败（原表被占用）时由后台线程持续重试。"""
    _sync_state["dirty"] = True
    with _sync_lock:
        result = sync_inventory_xlsx()
        import time as _time
        _sync_state.update({
            "written": result["written"],
            "errors": result["errors"],
            "last": _time.strftime("%Y-%m-%d %H:%M:%S"),
            "file": _read_cache().get("file") or "",
            "dirty": bool(result["errors"]),
        })
        _sync_evt.set()
        return result


def _sync_worker() -> None:
    while True:
        _sync_evt.wait(timeout=4)
        _sync_evt.clear()
        if _sync_state.get("dirty"):
            try:
                request_sync()
            except Exception:  # noqa: BLE001
                pass


def make_client(box: dict) -> BoxClient:
    password = box.get("password") or os.environ.get("BOX_PASSWORD", "")
    if not password:
        raise ValueError("请先在设备列表填写密码，或设置环境变量 BOX_PASSWORD")
    default_password = box.get("default_password") or DEFAULT_BOX_PASSWORD
    return BoxClient(box["ip"], int(box.get("port") or 8000),
                     box.get("user") or "Admin", password, timeout=10,
                     default_password=default_password)


# ---------- 任务 ----------

def _job_append(job_id: str, line: str) -> None:
    with _jobs_lock:
        job = _jobs[job_id]
        job["logs"].append(line)
        if len(job["logs"]) > 3000:
            del job["logs"][:1000]


def run_job(job_id: str, rows: list[dict], template: dict, only: tuple[str, ...],
            restart: bool, workers: int) -> None:
    stamp_dir = OUT_DIR / job_id
    stamp_dir.mkdir(parents=True, exist_ok=True)
    reports = []
    try:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = [pool.submit(apply_to_box, row, template, only, restart,
                                   stamp_dir, 10.0, lambda m: _job_append(job_id, m))
                       for row in rows]
            for fut in as_completed(futures):
                reports.append(fut.result())
    finally:
        with _jobs_lock:
            job = _jobs[job_id]
            job["reports"] = reports
            job["done"] = True
            job["ok"] = sum(1 for r in reports if r["ok"])
            job["failed"] = sum(1 for r in reports if not r["ok"])
        _job_append(job_id, f"=== 完成：成功 {sum(1 for r in reports if r['ok'])}，"
                            f"失败 {sum(1 for r in reports if not r['ok'])} ===")


def build_group_template(template: dict, group: dict, width: int, height: int,
                         bitrate: int, intraperiod: int) -> dict:
    """把一行表格数据转换成该盒子的下发模板。"""
    tpl = copy.deepcopy(template)

    plats = tpl.get("platinfo") or []
    if plats and group.get("device_gbcode"):
        plats[0]["SipLocalCodeID"] = group["device_gbcode"]
    # 本机 SIP IP 取台账设备 IP（即 eth1 地址），不再使用模板里的固定地址
    if plats and group.get("ip"):
        plats[0]["SipLocalIP"] = group["ip"]

    dev = {
        "id": 1,
        "ip": group["ip"],
        "device_sn": "",
        "devType": 1,
        "username": "",
        "password": "",
        "devName": group.get("name") or group["ip"],
        "villageName": "",
        "villageCode": "",
        "funType": -1,
        "enableVideo": 1,
        "enablePic": 0,
        "orgName": "根区域",
        "orgCode": "1000",
        "gbcode": group.get("device_gbcode") or group["ip"],
        "proxytype": 4,
        "port": int(group.get("device_port") or 5060),
        "chns": [],
    }
    cascade = {"chns": []}
    channels = []
    for i, chn in enumerate(group.get("channels") or []):
        dev["chns"].append({
            "id": i, "gbindex": i, "status": 1, "name": chn["name"],
            "gbcode": chn["gbcode"], "Off": 1,
            "gb35114code": chn["gbcode"], "gb28181code": "",
        })
        cascade["chns"].append({"gb28181": "", "gb35114": chn["gbcode"], "gbindex": i})
        channels.append({
            "sessionID": "", "devid": 1, "chnid": i, "playtype": 0,
            "begtime": "", "endtime": "", "nettype": 0, "recvip": "", "recvport": 0,
            "width": width, "height": height, "bitrate": bitrate,
            "intraperiod": intraperiod, "gbindex": i,
            "sec_level": chn.get("sec_level") or "C",
        })

    base = tpl.get("devlist") if isinstance(tpl.get("devlist"), dict) else {}
    tpl["devlist"] = {
        "devinfo": [dev],
        "platinfo": base.get("platinfo") or
        {"id": "", "ip": "", "username": "", "password": "", "port": 0},
    }
    tpl["cascadeinfo"] = cascade
    tpl["channels"] = channels

    # 网络段：eth0/eth1 IP 与 eth1 网关来自台账；eth0 不设网关（掩码/DNS 沿用模板）
    patch_network(tpl.get("netinfo"), group["ip"], group.get("ip_eth0") or "",
                  group.get("eth1_gateway"))
    return tpl


def run_import_job(job_id: str, groups: list[dict], template: dict, only: tuple[str, ...],
                   restart: bool, workers: int, defaults: dict) -> None:
    outdir = OUT_DIR / job_id
    outdir.mkdir(parents=True, exist_ok=True)
    reports = []
    try:
        def work(group):
            row = {
                "ip": group["ip"], "port": 8000,
                "user": group.get("user") or defaults.get("user") or "Admin",
                "password": group.get("password") or defaults.get("password") or "",
                "default_password": (group.get("default_password")
                                     or defaults.get("default_password")
                                     or DEFAULT_BOX_PASSWORD),
                "name": group.get("name") or group["ip"],
            }
            tpl = build_group_template(template, group,
                                       int(defaults.get("width") or 1280),
                                       int(defaults.get("height") or 720),
                                       int(defaults.get("bitrate") or 256),
                                       int(defaults.get("intraperiod") or 0))
            return apply_to_box(row, tpl, only, restart, outdir, 10.0,
                                lambda m: _job_append(job_id, m))

        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = [pool.submit(work, g) for g in groups]
            for fut in as_completed(futures):
                reports.append(fut.result())
    finally:
        ok = sum(1 for r in reports if r["ok"])
        failed = sum(1 for r in reports if not r["ok"])
        with _jobs_lock:
            job = _jobs[job_id]
            job["reports"] = reports
            job["done"] = True
            job["ok"] = ok
            job["failed"] = failed
        _job_append(job_id, f"=== 完成：成功 {ok}，失败 {failed} ===")


def run_provision_job(job_id: str, factory_ip: str, port: int, user: str, password: str,
                      default_password: str, group: dict, template: dict, only: tuple[str, ...],
                      defaults: dict, change_ip: bool, restart: bool) -> None:
    """单台出厂设备接入：先下发业务参数，最后按需改 IP。"""
    outdir = OUT_DIR / job_id
    outdir.mkdir(parents=True, exist_ok=True)
    name = group.get("name") or group["ip"]
    product: dict = {}
    ok = False
    client = BoxClient(factory_ip, port, user, password, timeout=10,
                       default_password=default_password or DEFAULT_BOX_PASSWORD)

    def log(msg: str) -> None:
        _job_append(job_id, f"[{name}] {msg}")

    try:
        client.login()
        log(f"已连接出厂设备 {factory_ip}:{port}")
        info = client.product_info()
        if isinstance(info, dict):
            product = info
            log(f"设备型号：{info.get('ProductName', '-')}，序列：{info.get('ProductID', '-')}")
        (outdir / "before.json").write_text(
            json.dumps(client.snapshot(), ensure_ascii=False, indent=2), encoding="utf-8")

        cfg = build_group_template(template, group,
                                   int(defaults.get("width") or 1280),
                                   int(defaults.get("height") or 720),
                                   int(defaults.get("bitrate") or 256),
                                   int(defaults.get("intraperiod") or 0))

        setters = {
            "platinfo": client.set_platinfo,
            "gb28181proxy": client.set_gb28181proxy,
            "devlist": client.set_devlist,
            "cascadeinfo": client.set_cascadeinfo,
            "transcode": client.set_transcode,
            "svacconfig": client.set_svacconfig,
            "system_time": client.set_time,
        }
        for section in SECTIONS:
            key, label = section["key"], section["label"]
            if key not in only or key == "netinfo":
                continue
            if key not in cfg:
                continue
            if key == "channels":
                for item in cfg["channels"]:
                    payload = dict(item)
                    level = str(payload.get("sec_level", "")).upper()
                    if level in SEC_LEVELS:
                        payload.update(SEC_LEVELS[level])
                    client.set_channel_transcode(payload)
                log(f"通道参数 {len(cfg['channels'])} 路下发完成")
                continue
            result = setters[key](cfg[key])
            if isinstance(result, dict) and result.get("result") not in (0, None):
                raise BoxError(f"{label} 下发失败：{result}")
            log(f"{label} 下发成功")

        if change_ip:
            result = client.set_netinfo(cfg.get("netinfo") or [])
            log(f"网络已改为 {group['ip']}（{result}），正在整机重启使其生效…")
            # 实测：网络配置保存后需整机重启才会切换到新 IP（/api/restart 不生效）
            try:
                client.reboot()
            except Exception as exc:  # noqa: BLE001 - 设备可能立刻断连
                log(f"重启命令已发出（连接断开属正常）：{exc}")
            log(f"请等待约 30~60 秒，设备将出现在新地址 {group['ip']}")
        if restart and not change_ip:
            client.restart_service()
            log("已下发重启命令")
        ok = True
    except Exception as exc:  # noqa: BLE001
        log(f"配置失败：{exc}")
    finally:
        client.close()
        wr = mark_inventory(group["ip"], ok, product) or {"written": [], "errors": []}
        if ok:
            if wr["written"]:
                log("配置状态已写回表格")
            if wr["errors"]:
                log("原表可能被 Excel 占用，状态已写入工作副本，可在页面点击“下载带状态表格”")
        if ok:
            boxes = load_boxes()
            by_ip = {b["ip"]: b for b in boxes}
            by_ip[group["ip"]] = {
                "name": name, "ip": group["ip"], "port": 8000,
                "user": user, "password": password or by_ip.get(group["ip"], {}).get("password", ""),
            }
            save_boxes(list(by_ip.values()))
        with _jobs_lock:
            job = _jobs[job_id]
            job["done"] = True
            job["ok"] = 1 if ok else 0
            job["failed"] = 0 if ok else 1
            job["reports"] = [{
                "name": name, "ip": group["ip"], "port": 8000, "ok": ok,
                "errors": [] if ok else ["见日志"],
            }]
        _job_append(job_id, "=== 完成，成功 ===" if ok else "=== 完成，失败 ===")


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    server_version = "BoxTool/1.0"

    def log_message(self, fmt, *args):  # 静默
        pass

    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, code: int = 200):
        self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8") or "{}")

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            return self._send(200, UI_FILE.read_bytes(), "text/html; charset=utf-8")
        if url.path == "/api/state":
            template = load_template(TEMPLATE_FILE) if TEMPLATE_FILE.exists() else {}
            return self._json({"boxes": load_boxes(), "sections": SECTIONS,
                               "template": template,
                               "inventory": load_inventory(),
                               "templateExists": TEMPLATE_FILE.exists()})
        if url.path == "/api/inventory/xlsx":
            if not INVENTORY_XLSX.exists():
                return self._json({"error": "还没有导入台账"}, 404)
            from urllib.parse import quote
            name = load_inventory().get("file") or "inventory.xlsx"
            body = INVENTORY_XLSX.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type",
                             "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(name)}")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if url.path == "/api/sync/status":
            with _sync_lock:
                return self._json(dict(_sync_state))
        if url.path == "/api/job":
            job_id = (parse_qs(url.query).get("id") or [""])[0]
            with _jobs_lock:
                job = _jobs.get(job_id)
                if not job:
                    return self._json({"error": "任务不存在"}, 404)
                return self._json({
                    "logs": job["logs"][-500:], "done": job["done"],
                    "ok": job.get("ok"), "failed": job.get("failed"),
                    "reports": job.get("reports", []),
                })
        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        url = urlparse(self.path)
        if url.path == "/api/import/xlsx":
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                return self._json({"ok": True, **parse_xlsx(raw)})
            except Exception as exc:  # noqa: BLE001 - 解析失败直接回显原因
                return self._json({"ok": False, "error": f"表格解析失败：{exc}"}, 400)
        if url.path == "/api/inventory/import":
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                parsed = parse_xlsx(raw)
            except Exception as exc:  # noqa: BLE001
                return self._json({"ok": False, "error": f"表格解析失败：{exc}"}, 400)
            filename = self.headers.get("X-Filename") or ""
            try:
                from urllib.parse import unquote
                filename = Path(unquote(filename)).name
            except Exception:  # noqa: BLE001
                filename = ""
            cache = _read_cache()
            old = {g["ip"]: g.get("status", {}) for g in cache.get("groups", [])}
            INVENTORY_XLSX.parent.mkdir(parents=True, exist_ok=True)
            INVENTORY_XLSX.write_bytes(raw)
            if filename:
                XLSX_SRC_DIR.mkdir(parents=True, exist_ok=True)
                src = XLSX_SRC_DIR / filename
                if not src.exists():
                    src.write_bytes(raw)
            status_x = read_status(INVENTORY_XLSX)
            groups = parsed["groups"]
            for g in groups:
                sx = status_x.get(g["ip"]) or {}
                if sx.get("configured"):
                    g["status"] = sx
                else:
                    g["status"] = old.get(g["ip"]) or {"configured": False, "time": ""}
            inv = {"groups": groups, "updated": "", "file": filename}
            save_inventory(inv)
            written = request_sync()
            return self._json({"ok": True, "inventory": inv,
                               "written": written["written"], "writeErrors": written["errors"],
                               "warnings": parsed["warnings"]})
        try:
            data = self._body()
            if url.path == "/api/boxes":
                boxes = data.get("boxes") or []
                save_boxes(boxes)
                return self._json({"ok": True})
            if url.path == "/api/probe":
                box = find_box(load_boxes(), data["ip"])
                client = make_client(box)
                client.login()
                snap = client.snapshot()
                updated = client.password_updated
                client.close()
                return self._json({"ok": True, "snapshot": snap,
                                   "passwordUpdated": updated})
            if url.path == "/api/template":
                template = data.get("template")
                if not isinstance(template, dict):
                    return self._json({"ok": False, "error": "模板格式不正确"}, 400)
                TEMPLATE_FILE.write_text(json.dumps(template, ensure_ascii=False, indent=2),
                                         encoding="utf-8")
                return self._json({"ok": True})
            if url.path == "/api/template/snapshot":
                box = find_box(load_boxes(), data["ip"])
                client = make_client(box)
                client.login()
                snap = client.snapshot()
                client.close()
                snap.pop("productinfo", None)
                TEMPLATE_FILE.write_text(json.dumps(snap, ensure_ascii=False, indent=2),
                                         encoding="utf-8")
                return self._json({"ok": True, "template": snap})
            if url.path == "/api/boxes/scan":
                boxes = load_boxes()

                def check(box):
                    try:
                        password = box.get("password") or os.environ.get("BOX_PASSWORD", "")
                        if not password:
                            return {"online": False, "error": "未配置密码"}
                        client = BoxClient(box["ip"], int(box.get("port") or 8000),
                                           box.get("user") or "Admin", password, timeout=3,
                                           default_password=box.get("default_password")
                                           or DEFAULT_BOX_PASSWORD)
                        client.login()
                        info = client.product_info()
                        client.close()
                        return {"online": True,
                                "product": info.get("ProductName", "") if isinstance(info, dict) else ""}
                    except Exception as exc:  # noqa: BLE001
                        return {"online": False, "error": str(exc)}

                with ThreadPoolExecutor(max_workers=8) as pool:
                    futures = {box["ip"]: pool.submit(check, box) for box in boxes}
                    status = {ip: fut.result() for ip, fut in futures.items()}
                return self._json({"ok": True, "status": status})
            if url.path == "/api/inventory/sync":
                r = request_sync()
                return self._json({"ok": True, **r})
            if url.path == "/api/inventory/status":
                mark_inventory(data["ip"], bool(data.get("configured")))
                return self._json({"ok": True, "inventory": load_inventory()})
            if url.path == "/api/device/update":
                box = find_box(load_boxes(), data["ip"])
                client = make_client(box)
                client.login()
                snap = data.get("snapshot") or {}
                results = []

                def apply(name, fn, arg):
                    try:
                        r = fn(arg)
                        ok = True
                        if isinstance(r, dict):
                            allowed = (0, None, 1) if name == "网络配置" else (0, None)
                            if r.get("result") not in allowed:
                                ok = False
                        results.append({"section": name, "ok": ok, "result": r})
                    except Exception as exc:  # noqa: BLE001
                        results.append({"section": name, "ok": False, "error": str(exc)})

                if "platinfo" in snap:
                    apply("上级平台(35114)", client.set_platinfo, snap["platinfo"])
                if "gb28181proxy" in snap:
                    apply("国标接入(28181)", client.set_gb28181proxy, snap["gb28181proxy"])
                if "devlist" in snap:
                    apply("相机列表", client.set_devlist, snap["devlist"])
                    chns = []
                    for dev in (snap["devlist"] or {}).get("devinfo") or []:
                        for chn in dev.get("chns") or []:
                            chns.append({
                                "gb28181": chn.get("gb28181code", ""),
                                "gb35114": chn.get("gb35114code", ""),
                                "gbindex": chn.get("gbindex", 0),
                            })
                    if chns:
                        apply("共享国标编码", client.set_cascadeinfo, {"chns": chns})
                if "channels" in snap:
                    for item in snap["channels"]:
                        payload = dict(item)
                        level = str(payload.get("sec_level", "")).upper()
                        if level in SEC_LEVELS:
                            payload.update(SEC_LEVELS[level])
                        apply(f"通道参数#{payload.get('gbindex', 0)}",
                              client.set_channel_transcode, payload)
                if "transcode" in snap:
                    apply("转码加密开关", client.set_transcode, snap["transcode"])
                if "system_time" in snap:
                    apply("时间同步", client.set_time, snap["system_time"])
                net_changed = "netinfo" in snap
                if net_changed:
                    apply("网络配置", client.set_netinfo, snap["netinfo"])
                if data.get("restart"):
                    try:
                        client.reboot()
                        results.append({"section": "重启", "ok": True, "result": "已下发"})
                    except Exception as exc:  # noqa: BLE001
                        results.append({"section": "重启", "ok": True,
                                        "result": f"已发出（连接断开属正常）：{exc}"})
                client.close()
                return self._json({"ok": all(r.get("ok") for r in results),
                                   "results": results, "netChanged": net_changed})
            if url.path == "/api/device/info":
                client = BoxClient(data["ip"], int(data.get("port") or 8000),
                                   data.get("user") or "Admin",
                                   data.get("password") or os.environ.get("BOX_PASSWORD", ""),
                                   timeout=8,
                                   default_password=data.get("default_password")
                                   or DEFAULT_BOX_PASSWORD)
                client.login()
                info = client.product_info()
                devs = client.get_devlist()
                updated = client.password_updated
                client.close()
                return self._json({"ok": True, "product": info, "devlist": devs,
                                   "passwordUpdated": updated})
            if url.path == "/api/provision":
                target_ip = data["target_ip"]
                inv = load_inventory()
                group = next((g for g in inv.get("groups", []) if g.get("ip") == target_ip), None)
                if not group:
                    return self._json({"ok": False, "error": f"台账中未找到 {target_ip}"}, 400)
                template = (data.get("template")
                            if isinstance(data.get("template"), dict)
                            else load_template(TEMPLATE_FILE))
                job_id = "dev_" + uuid.uuid4().hex[:8]
                with _jobs_lock:
                    _jobs[job_id] = {"logs": [], "done": False, "reports": []}
                threading.Thread(
                    target=run_provision_job,
                    args=(job_id, data["factory_ip"], int(data.get("port") or 8000),
                          data.get("user") or "Admin",
                          data.get("password") or os.environ.get("BOX_PASSWORD", ""),
                          data.get("default_password") or DEFAULT_BOX_PASSWORD,
                          group, template, tuple(data.get("sections") or ()),
                          data.get("defaults") or {}, bool(data.get("change_ip", True)),
                          bool(data.get("restart"))),
                    daemon=True).start()
                return self._json({"ok": True, "job": job_id})
            if url.path == "/api/import/apply":
                groups = data.get("groups") or []
                if not groups:
                    return self._json({"ok": False, "error": "没有可导入的数据"}, 400)
                defaults = data.get("defaults") or {}
                boxes = load_boxes()
                by_ip = {b["ip"]: b for b in boxes}
                for g in groups:
                    box = by_ip.get(g["ip"]) or {
                        "ip": g["ip"], "port": 8000,
                        "user": defaults.get("user") or "Admin", "password": "",
                    }
                    box["name"] = g.get("name") or box.get("name") or g["ip"]
                    if defaults.get("user"):
                        box["user"] = defaults["user"]
                    if defaults.get("password"):
                        box["password"] = defaults["password"]
                    by_ip[g["ip"]] = box
                boxes = list(by_ip.values())
                save_boxes(boxes)

                if not data.get("autoConfig"):
                    return self._json({"ok": True, "imported": len(groups), "job": None})

                template = (data.get("template")
                            if isinstance(data.get("template"), dict)
                            else load_template(TEMPLATE_FILE))
                only = tuple(data.get("sections") or [])
                job_id = "imp_" + uuid.uuid4().hex[:8]
                with _jobs_lock:
                    _jobs[job_id] = {"logs": [], "done": False, "reports": []}
                threading.Thread(target=run_import_job,
                                 args=(job_id, groups, template, only,
                                       bool(data.get("restart")), int(data.get("workers") or 4),
                                       defaults), daemon=True).start()
                return self._json({"ok": True, "imported": len(groups), "job": job_id})
            if url.path == "/api/time/sync":
                box = find_box(load_boxes(), data["ip"])
                tpl_time = (load_template(TEMPLATE_FILE).get("system_time") or {}) if TEMPLATE_FILE.exists() else {}
                import time as _time
                payload = {
                    "curtime": _time.strftime("%Y-%m-%d %H:%M:%S"),
                    "ntptype": 2,  # 新固件：2=自动 NTP 校时模式
                    "ntpaddr": data.get("ntpaddr") or tpl_time.get("ntpaddr") or "",
                    "period": int(data.get("period") or tpl_time.get("period") or 0),
                }
                client = make_client(box)
                client.login()
                resp = client.set_time(payload)
                after = client.get_time()
                client.close()
                ok = isinstance(resp, dict) and resp.get("result") in (0, None)
                return self._json({"ok": ok, "result": resp, "system_time": after,
                                   "request": payload})
            if url.path == "/api/apply":
                ips = data.get("ips") or []
                only = tuple(data.get("only") or [])
                boxes = load_boxes()
                rows = [find_box(boxes, ip) for ip in ips]
                template = (data.get("template")
                            if isinstance(data.get("template"), dict)
                            else load_template(TEMPLATE_FILE))
                job_id = "job_" + uuid.uuid4().hex[:8]
                with _jobs_lock:
                    _jobs[job_id] = {"logs": [], "done": False, "reports": []}
                threading.Thread(target=run_job,
                                 args=(job_id, rows, template, only,
                                       bool(data.get("restart")), int(data.get("workers") or 4)),
                                 daemon=True).start()
                return self._json({"ok": True, "job": job_id})
            if url.path == "/api/camera/add":
                box = find_box(load_boxes(), data["ip"])
                client = make_client(box)
                client.login()
                result = add_camera(
                    client,
                    dev_gbcode=data["dev_gbcode"], cam_gbcode=data["cam_gbcode"],
                    cam_ip=data.get("cam_ip", ""), cam_port=int(data.get("cam_port") or 5060),
                    cam_name=data.get("cam_name", ""),
                    gb35114code=data.get("gb35114code", ""),
                    gb28181code=data.get("gb28181code", ""),
                    width=int(data.get("width") or 1280),
                    height=int(data.get("height") or 720),
                    bitrate=int(data.get("bitrate") or 256),
                    intraperiod=int(data.get("intraperiod") or 0),
                    sec_level=data.get("sec_level") or "C",
                )
                client.close()
                return self._json({"ok": True, "result": result})
            if url.path == "/api/cameras":
                box = find_box(load_boxes(), data["ip"])
                client = make_client(box)
                client.login()
                found = client.discover_cameras()
                client.close()
                return self._json({"ok": True, "cameras": found})
            return self._json({"error": "not found"}, 404)
        except (BoxError, ValueError, KeyError, OSError) as exc:
            return self._json({"ok": False, "error": str(exc)}, 400)


def main():
    parser = argparse.ArgumentParser(description="盒子批量管理 - 本地网页版")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    threading.Thread(target=_sync_worker, daemon=True).start()
    if load_inventory().get("groups"):
        _sync_state["dirty"] = True
        _sync_evt.set()
    url = f"http://{args.host}:{args.port}"
    print(f"管理工具已启动：{url}  （Ctrl+C 退出）")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
