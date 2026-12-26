"""盒子批量管理工具命令行入口。

常用：
  python boxtool.py probe    --ip 172.17.42.141
  python boxtool.py snapshot --ip 172.17.42.141 --out config/template.json
  python boxtool.py apply    --boxes config/boxes.csv --template config/template.json
  python boxtool.py cameras  --ip 172.17.42.141
  python boxtool.py add-camera --ip 172.17.42.141 --dev-gbcode 34020000001310000001 \
      --cam-gbcode 34020000001320000001 --cam-ip 172.17.42.62 --cam-name "Camera 01"
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from boxtool.boxclient import BoxClient, BoxError, SEC_LEVELS
from boxtool.batch import run_batch, load_template


def _client(args) -> BoxClient:
    password = args.password or os.environ.get("BOX_PASSWORD", "")
    if not password:
        raise SystemExit("请用 --password 或环境变量 BOX_PASSWORD 提供盒子密码")
    return BoxClient(args.ip, args.port, args.user, password, timeout=args.timeout)


def _print(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def cmd_probe(args):
    client = _client(args)
    client.login()
    _print(client.snapshot())
    client.close()


def cmd_snapshot(args):
    client = _client(args)
    client.login()
    snap = client.snapshot()
    client.close()
    snap.pop("productinfo", None)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"配置已导出到 {out}（可直接作为 apply 的模板）")


def cmd_apply(args):
    only = tuple(s.strip() for s in args.only.split(",") if s.strip()) if args.only else ()
    run_batch(args.boxes, args.template, only=only, restart=args.restart,
              workers=args.workers, timeout=args.timeout, outdir=args.outdir)


def cmd_cameras(args):
    client = _client(args)
    client.login()
    _print(client.discover_cameras())
    client.close()


def cmd_add_camera(args):
    client = _client(args)
    client.login()
    current = client.get_devlist() or {}
    devs = current.get("devinfo") or []

    dev = next((d for d in devs if str(d.get("gbcode")) == args.dev_gbcode), None)
    if dev is None:
        dev = {
            "id": len(devs) + 1,
            "ip": args.cam_ip or "",
            "device_sn": "",
            "devType": 1,
            "username": "",
            "password": "",
            "devName": args.dev_gbcode,
            "villageName": "",
            "villageCode": "",
            "funType": -1,
            "enableVideo": 1,
            "enablePic": 0,
            "orgName": "根区域",
            "orgCode": "1000",
            "gbcode": args.dev_gbcode,
            "proxytype": args.proxytype,
            "port": args.cam_port,
            "chns": [],
        }
        devs.append(dev)
    if args.cam_ip:
        dev["ip"] = args.cam_ip
    dev.setdefault("port", args.cam_port)

    chns = dev.setdefault("chns", [])
    chn = next((c for c in chns if str(c.get("gbcode")) == args.cam_gbcode), None)
    if chn is None:
        chn = {"id": 0, "gbindex": len(chns), "status": 1, "gbcode": args.cam_gbcode}
        chns.append(chn)
    chn.setdefault("Off", 1)
    chn["name"] = args.cam_name or chn.get("name") or args.cam_gbcode
    if args.gb35114code:
        chn["gb35114code"] = args.gb35114code
    chn.setdefault("gb35114code", "")
    chn.setdefault("gb28181code", "")

    payload = {"devinfo": devs, "platinfo": current.get("platinfo") or
               {"id": "", "ip": "", "username": "", "password": "", "port": 0}}
    print("设备列表写入:", client.set_devlist(payload))

    # 共享国标编码
    cascade = {"chns": [{
        "gb28181": chn.get("gb28181code", ""),
        "gb35114": chn.get("gb35114code", ""),
        "gbindex": chn.get("gbindex", 0),
    }]}
    print("共享国标编码写入:", client.set_cascadeinfo(cascade))

    # 通道转码参数：分辨率/码率/帧间隔/安全等级（A/B/C 与 enctype/signtype 的对应关系已实测）
    trancode = {
        "sessionID": "", "devid": dev.get("id", 0), "chnid": chn.get("id", 0),
        "playtype": 0, "begtime": "", "endtime": "", "nettype": 0,
        "recvip": "", "recvport": 0,
        "width": args.width, "height": args.height, "bitrate": args.bitrate,
        "intraperiod": args.intraperiod, "gbindex": chn.get("gbindex", 0),
    }
    level = str(args.sec_level).upper()
    if level in SEC_LEVELS:
        trancode.update(SEC_LEVELS[level])
    else:
        trancode["sec_level"] = int(level)
    if args.enctype is not None:
        trancode["enctype"] = args.enctype
    if args.signtype is not None:
        trancode["signtype"] = args.signtype
    print("转码参数写入:", client.set_channel_transcode(trancode))
    try:
        print("转码参数回读:", client.get_channel_transcode(chn.get("gbindex", 0)))
    except BoxError as exc:
        print("转码参数回读失败（通道未在线时会返回 404）:", exc)
    _print(client.get_devlist())
    client.close()


def cmd_reboot(args):
    client = _client(args)
    client.login()
    print("reboot:", client.reboot() if args.full else client.restart_service())
    client.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="盒子（GB28181/35114/SVAC）批量配置工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add_conn(p):
        p.add_argument("--ip", required=True, help="盒子 IP")
        p.add_argument("--port", type=int, default=8000)
        p.add_argument("--user", default="Admin")
        p.add_argument("--password", default="", help="明文密码，或用环境变量 BOX_PASSWORD")
        p.add_argument("--timeout", type=float, default=10.0)

    p = sub.add_parser("probe", help="读取一台盒子的全部配置并打印")
    add_conn(p)
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("snapshot", help="导出配置为模板文件")
    add_conn(p)
    p.add_argument("--out", default="config/template.json")
    p.set_defaults(func=cmd_snapshot)

    p = sub.add_parser("apply", help="按模板批量下发配置")
    p.add_argument("--boxes", default="config/boxes.csv", help="设备清单 CSV")
    p.add_argument("--template", default="config/template.json", help="配置模板 JSON")
    p.add_argument("--only", default="", help="仅下发指定段，逗号分隔：platinfo,gb28181proxy,devlist,transcode,svacconfig,system_time,netinfo")
    p.add_argument("--restart", action="store_true", help="下发完成后重启盒子")
    p.add_argument("--workers", type=int, default=4, help="并发数")
    p.add_argument("--timeout", type=float, default=10.0)
    p.add_argument("--outdir", default="output")
    p.set_defaults(func=cmd_apply)

    p = sub.add_parser("cameras", help="发现国标相机")
    add_conn(p)
    p.set_defaults(func=cmd_cameras)

    p = sub.add_parser("add-camera", help="向盒子设备列表添加相机通道并下发通道参数")
    add_conn(p)
    p.add_argument("--dev-gbcode", required=True, help="相机设备国标编号")
    p.add_argument("--cam-gbcode", required=True, help="相机通道国标编号")
    p.add_argument("--cam-ip", default="", help="相机 IP")
    p.add_argument("--cam-port", type=int, default=5060)
    p.add_argument("--cam-name", default="")
    p.add_argument("--gb35114code", default="", help="35114 共享国标编码")
    p.add_argument("--width", type=int, default=1280)
    p.add_argument("--height", type=int, default=720)
    p.add_argument("--bitrate", type=int, default=256)
    p.add_argument("--intraperiod", type=int, default=0, help="帧间隔")
    p.add_argument("--sec-level", default="C", help="安全等级 A/B/C（实测 A=0, B=1+signtype, C=2+enctype+signtype）")
    p.add_argument("--enctype", type=int, default=None, help="加密方式（一般由安全等级自动推导）")
    p.add_argument("--signtype", type=int, default=None, help="签名方式（一般由安全等级自动推导）")
    p.add_argument("--proxytype", type=int, default=4)
    p.set_defaults(func=cmd_add_camera)

    p = sub.add_parser("reboot", help="重启盒子（--full 为整机重启）")
    add_conn(p)
    p.add_argument("--full", action="store_true")
    p.set_defaults(func=cmd_reboot)

    args = parser.parse_args(argv)
    try:
        args.func(args)
    except BoxError as exc:
        raise SystemExit(f"接口调用失败: {exc}")


if __name__ == "__main__":
    main()
