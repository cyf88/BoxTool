"""批量配置执行器：读取设备清单 CSV 与配置模板，逐台下发并汇总结果。"""

from __future__ import annotations

import copy
import csv
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from .boxclient import BoxClient, BoxError, SEC_LEVELS

# 需要下发/读取的配置段，顺序即下发顺序（网络放最后，避免改 IP 后失联）
SECTIONS = ("platinfo", "gb28181proxy", "devlist", "cascadeinfo", "channels",
            "transcode", "svacconfig", "system_time", "netinfo")

_PRINT_LOCK = threading.Lock()


def next_ip(ip: str) -> str:
    """同网段尾数 +1（eth1 的 IP 由 eth0 推导）。"""
    parts = str(ip).strip().split(".")
    if len(parts) != 4:
        return ip
    try:
        last = int(parts[3])
    except ValueError:
        return ip
    last = last - 1 if last >= 254 else last + 1
    return ".".join(parts[:3] + [str(last)])


def patch_network(netinfo: list, box_ip: str) -> None:
    """按盒子 IP 覆盖模板里的 eth0/eth1 地址（掩码/网关/DNS 保持模板值）。"""
    for net in netinfo or []:
        cid = str(net.get("classid", ""))
        if cid == "eth0" or (cid == "" and net.get("index") == 0):
            net["ip"] = box_ip
        elif cid == "eth1" or (cid == "" and net.get("index") == 1):
            net["ip"] = next_ip(box_ip)


def load_template(path: str | Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _set_by_path(obj, path: str, value):
    """支持 a.b[0].c 形式的路径写入。"""
    tokens: list[str | int] = []
    for part in path.replace("[", ".").replace("]", "").split("."):
        if not part:
            continue
        tokens.append(int(part) if part.isdigit() else part)
    cur = obj
    for i, token in enumerate(tokens[:-1]):
        nxt = tokens[i + 1]
        if isinstance(token, int):
            while len(cur) <= token:
                cur.append({} if not isinstance(nxt, int) else [])
            cur = cur[token]
        else:
            if token not in cur or cur[token] is None:
                cur[token] = {} if not isinstance(nxt, int) else []
            cur = cur[token]
    last = tokens[-1]
    if isinstance(last, int):
        while len(cur) <= last:
            cur.append(None)
        cur[last] = value
    else:
        cur[last] = value


def build_config(template: dict, overrides: dict[str, str]) -> dict:
    """模板 + 单台盒子的覆盖字段（键支持点号路径）。"""
    cfg = copy.deepcopy(template)
    for key, raw in overrides.items():
        if raw is None or raw == "":
            continue
        try:
            value = json.loads(raw)
        except ValueError:
            value = raw
        _set_by_path(cfg, key, value)
    return cfg


def read_boxes(path: str | Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return [row for row in csv.DictReader(fh) if (row.get("ip") or "").strip()]


def _identity(row: dict) -> tuple[str, int, str, str]:
    import os
    return (
        row["ip"].strip(),
        int(row.get("port") or 8000),
        (row.get("user") or "Admin").strip(),
        (row.get("password") or os.environ.get("BOX_PASSWORD") or "").strip(),
    )


def apply_to_box(row: dict, template: dict, only: tuple[str, ...], restart: bool,
                 outdir: Path, timeout: float, logger=None) -> dict:
    ip, port, user, password = _identity(row)
    name = (row.get("name") or ip).strip()
    overrides = {k: v for k, v in row.items() if k and "." in k}
    cfg = build_config(template, overrides)
    patch_network(cfg.get("netinfo"), ip)

    report = {"name": name, "ip": ip, "port": port, "ok": True, "steps": [], "errors": []}

    def log(msg: str):
        line = f"[{name}] {msg}"
        if logger:
            logger(line)
        else:
            with _PRINT_LOCK:
                print(line, flush=True)

    client = BoxClient(ip, port, user, password, timeout=timeout)
    try:
        client.login()
        log("登录成功")

        boxdir = outdir / ip.replace(":", "_")
        boxdir.mkdir(parents=True, exist_ok=True)
        before = client.snapshot()
        (boxdir / "before.json").write_text(json.dumps(before, ensure_ascii=False, indent=2),
                                            encoding="utf-8")

        setters = {
            "platinfo": client.set_platinfo,
            "gb28181proxy": client.set_gb28181proxy,
            "devlist": client.set_devlist,
            "cascadeinfo": client.set_cascadeinfo,
            "transcode": client.set_transcode,
            "svacconfig": client.set_svacconfig,
            "system_time": client.set_time,
            "netinfo": client.set_netinfo,
        }

        # 模板未显式给出共享编码时，自动从 devlist 通道生成 cascadeinfo
        if cfg.get("cascadeinfo") is None and isinstance(cfg.get("devlist"), dict):
            chns = []
            gbindex = 0
            for dev in cfg["devlist"].get("devinfo") or []:
                for chn in dev.get("chns") or []:
                    chns.append({
                        "gb28181": chn.get("gb28181code", ""),
                        "gb35114": chn.get("gb35114code", ""),
                        "gbindex": chn.get("gbindex", gbindex),
                    })
                    gbindex += 1
            if chns:
                cfg["cascadeinfo"] = {"chns": chns}

        for section in SECTIONS:
            if only and section not in only:
                continue
            if section not in cfg or cfg[section] is None:
                continue
            try:
                if section == "channels":
                    results = []
                    for item in cfg["channels"]:
                        payload = dict(item)
                        level = str(payload.get("sec_level", "")).upper()
                        if level in SEC_LEVELS:
                            payload.update(SEC_LEVELS[level])
                        results.append(client.set_channel_transcode(payload))
                    result = {"result": [r.get("result") if isinstance(r, dict) else r
                                         for r in results]}
                else:
                    result = setters[section](cfg[section])
                if isinstance(result, dict):
                    value = result.get("result")
                    ok = value in (0, None) if not isinstance(value, list) else all(
                        v in (0, None) for v in value)
                elif isinstance(result, (bytes, bytearray)):
                    ok = not result.strip()
                else:
                    ok = result in (None, "")
                report["steps"].append({
                    "section": section,
                    "result": result.decode("utf-8", "replace")
                    if isinstance(result, (bytes, bytearray)) else result,
                })
                if not ok:
                    report["ok"] = False
                    report["errors"].append(f"{section}: {result}")
                    log(f"{section} 下发失败: {result}")
                else:
                    log(f"{section} 下发成功")
            except BoxError as exc:
                report["ok"] = False
                report["errors"].append(f"{section}: {exc}")
                log(f"{section} 异常: {exc}")

        after = client.snapshot()
        (boxdir / "after.json").write_text(json.dumps(after, ensure_ascii=False, indent=2),
                                           encoding="utf-8")

        if restart:
            try:
                client.reboot()
                log("已发送重启命令")
            except BoxError as exc:
                report["errors"].append(f"reboot: {exc}")
                log(f"重启失败: {exc}")
    except Exception as exc:  # noqa: BLE001 - 单台失败不影响整批
        report["ok"] = False
        report["errors"].append(str(exc))
        log(f"失败: {exc}")
    finally:
        client.close()
    return report


def run_batch(boxes_file: str, template_file: str, only: tuple[str, ...] = (),
              restart: bool = False, workers: int = 4, timeout: float = 10.0,
              outdir: str = "output") -> dict:
    template = load_template(template_file)
    rows = read_boxes(boxes_file)
    if not rows:
        raise SystemExit("设备清单为空")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    outpath = Path(outdir) / stamp
    outpath.mkdir(parents=True, exist_ok=True)

    print(f"共 {len(rows)} 台盒子，并发 {workers}，输出目录 {outpath}")
    reports = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(apply_to_box, row, template, only, restart, outpath, timeout): row
                   for row in rows}
        for fut in as_completed(futures):
            reports.append(fut.result())

    reports.sort(key=lambda r: r["ip"])
    summary = {
        "time": stamp,
        "template": str(template_file),
        "boxes": len(reports),
        "ok": sum(1 for r in reports if r["ok"]),
        "failed": sum(1 for r in reports if not r["ok"]),
        "reports": reports,
    }
    (outpath / "report.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                         encoding="utf-8")
    with open(outpath / "report.csv", "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(["name", "ip", "port", "ok", "errors"])
        for r in reports:
            writer.writerow([r["name"], r["ip"], r["port"], r["ok"], " | ".join(r["errors"])])

    print(f"\n完成：成功 {summary['ok']} / 失败 {summary['failed']}")
    return summary
