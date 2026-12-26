"""单台盒子的组合操作（CLI 与网页版共用）。"""

from __future__ import annotations

from .boxclient import BoxClient, SEC_LEVELS


def _build_trancode(dev, chn, width, height, bitrate, intraperiod,
                    sec_level, enctype=None, signtype=None) -> dict:
    payload = {
        "sessionID": "", "devid": dev.get("id", 0), "chnid": chn.get("id", 0),
        "playtype": 0, "begtime": "", "endtime": "", "nettype": 0,
        "recvip": "", "recvport": 0,
        "width": width, "height": height, "bitrate": bitrate,
        "intraperiod": intraperiod, "gbindex": chn.get("gbindex", 0),
    }
    level = str(sec_level).upper()
    if level in SEC_LEVELS:
        payload.update(SEC_LEVELS[level])
    else:
        payload["sec_level"] = int(level)
    if enctype is not None:
        payload["enctype"] = enctype
    if signtype is not None:
        payload["signtype"] = signtype
    return payload


def add_camera(client: BoxClient, dev_gbcode: str, cam_gbcode: str, cam_ip: str = "",
               cam_port: int = 5060, cam_name: str = "", gb35114code: str = "",
               gb28181code: str = "", width: int = 1280, height: int = 720,
               bitrate: int = 256, intraperiod: int = 0, sec_level: str = "C",
               enctype: int | None = None, signtype: int | None = None,
               proxytype: int = 4, keep_existing: bool = True) -> dict:
    """添加/更新相机通道，并下发共享国标编码与通道转码参数。"""
    steps = []
    current = client.get_devlist() or {}
    devs = current.get("devinfo") or []
    if not keep_existing:
        devs = []

    dev = next((d for d in devs if str(d.get("gbcode")) == dev_gbcode), None)
    if dev is None:
        dev = {
            "id": len(devs) + 1,
            "ip": cam_ip,
            "device_sn": "",
            "devType": 1,
            "username": "",
            "password": "",
            "devName": dev_gbcode,
            "villageName": "",
            "villageCode": "",
            "funType": -1,
            "enableVideo": 1,
            "enablePic": 0,
            "orgName": "根区域",
            "orgCode": "1000",
            "gbcode": dev_gbcode,
            "proxytype": proxytype,
            "port": cam_port,
            "chns": [],
        }
        devs.append(dev)
    if cam_ip:
        dev["ip"] = cam_ip
    dev.setdefault("port", cam_port)

    chns = dev.setdefault("chns", [])
    chn = next((c for c in chns if str(c.get("gbcode")) == cam_gbcode), None)
    if chn is None:
        chn = {"id": 0, "gbindex": len(chns), "status": 1, "gbcode": cam_gbcode}
        chns.append(chn)
    chn.setdefault("Off", 1)
    chn["name"] = cam_name or chn.get("name") or cam_gbcode
    chn["gb35114code"] = gb35114code or chn.get("gb35114code", "")
    chn["gb28181code"] = gb28181code or chn.get("gb28181code", "")

    payload = {"devinfo": devs, "platinfo": current.get("platinfo") or
               {"id": "", "ip": "", "username": "", "password": "", "port": 0}}
    steps.append({"step": "设备列表", "result": client.set_devlist(payload)})

    cascade = {"chns": [{
        "gb28181": chn.get("gb28181code", ""),
        "gb35114": chn.get("gb35114code", ""),
        "gbindex": chn.get("gbindex", 0),
    }]}
    steps.append({"step": "共享国标编码", "result": client.set_cascadeinfo(cascade)})

    trancode = _build_trancode(dev, chn, width, height, bitrate, intraperiod,
                               sec_level, enctype, signtype)
    steps.append({"step": "通道参数", "result": client.set_channel_transcode(trancode)})
    try:
        steps.append({"step": "参数回读",
                      "result": client.get_channel_transcode(chn.get("gbindex", 0))})
    except Exception as exc:  # noqa: BLE001 - 通道离线时读不到
        steps.append({"step": "参数回读", "error": str(exc)})

    return {
        "dev_gbcode": dev_gbcode,
        "cam_gbcode": cam_gbcode,
        "sec_level": str(sec_level).upper(),
        "trancode": trancode,
        "steps": steps,
        "devlist": client.get_devlist(),
    }
