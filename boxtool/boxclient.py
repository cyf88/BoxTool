"""盒子 HTTP 接口客户端。

协议要点（实测）：
- 登录：POST /api/login，body {"user","password"}，password 为明文 MD5（32 位小写）
- 鉴权：登录返回的 session 放入请求头 ``Auth``，X-Timestamp/X-Nonce/X-Signature 不校验
- 响应：Transfer-Encoding: chunked，业务结果在 ``result`` 字段，0 表示成功
"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import time

_BARE_KEY = re.compile(r'([{,])\s*([A-Za-z_][A-Za-z0-9_]*)\s*:')
_BARE_VALUE = re.compile(r':\s*([^",{}\[\]]*?)\s*([,}\]])')
_NUMBER = re.compile(r'-?\d+(?:\.\d+)?$')


def _quote_value(m: re.Match) -> str:
    value = m.group(1).strip()
    tail = m.group(2)
    if value == "":
        return ':""' + tail
    if _NUMBER.fullmatch(value) and len(value) <= 12:
        return f":{value}{tail}"
    if value in ("true", "false", "null"):
        return f":{value}{tail}"
    return f':"{value}"{tail}'


def parse_relaxed(text: str):
    """盒子的 /api/devlist 返回未加引号的键/空值/字符串值，这里做一次修复后再解析。"""
    try:
        return json.loads(text)
    except ValueError:
        pass
    fixed = _BARE_KEY.sub(r'\1"\2":', text)
    fixed = _BARE_VALUE.sub(_quote_value, fixed)
    return json.loads(fixed)


def _normalize_devlist(cfg) -> None:
    """统一设备列表字段类型：编号类保持字符串，序号类保持整数。"""
    if not isinstance(cfg, dict):
        return
    for dev in cfg.get("devinfo") or []:
        for key in ("gbcode", "name", "devName", "ip", "username", "password"):
            if key in dev and dev[key] is not None:
                dev[key] = str(dev[key])
        for chn in dev.get("chns") or []:
            for key in ("gbcode", "name"):
                if key in chn and chn[key] is not None:
                    chn[key] = str(chn[key])
            if "camtype" in chn and chn["camtype"] is not None:
                chn["camtype"] = str(chn["camtype"])


class BoxError(Exception):
    """盒子接口调用失败。"""


# 实测映射（抓包对比 A/B/C 三次保存得到）
SEC_LEVELS = {
    "A": {"sec_level": 0},
    "B": {"sec_level": 1, "signtype": 1},
    "C": {"sec_level": 2, "enctype": 1, "signtype": 1},
}


class BoxClient:
    def __init__(self, host: str, port: int = 8000, user: str = "Admin",
                 password: str = "", timeout: float = 10.0):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.timeout = timeout
        self.session: str | None = None
        self._conn: http.client.HTTPConnection | None = None

    # ---------- 底层 ----------

    @staticmethod
    def md5_hex(text: str) -> str:
        return hashlib.md5(text.encode("utf-8")).hexdigest()

    def _password_hash(self) -> str:
        # 允许直接传入已计算好的 MD5
        return self.password if len(self.password) == 32 else self.md5_hex(self.password)

    def _connect(self) -> None:
        self._conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        self._conn.connect()

    def close(self) -> None:
        if self._conn:
            try:
                self._conn.close()
            finally:
                self._conn = None

    def _raw_request(self, method: str, path: str, body: bytes | None,
                     headers: dict[str, str]) -> tuple[int, bytes]:
        if self._conn is None:
            self._connect()
        hdrs = {"Host": f"{self.host}:{self.port}",
                "Content-Type": "application/json;charset=UTF-8",
                "Connection": "Keep-Alive"}
        hdrs.update(headers)
        self._conn.request(method, path, body=body, headers=hdrs)
        resp = self._conn.getresponse()
        return resp.status, resp.read()

    def _login_once(self) -> None:
        payload = json.dumps({"user": self.user, "password": self._password_hash()}).encode()
        status, data = self._raw_request("POST", "/api/login", payload, {})
        try:
            obj = json.loads(data.decode("utf-8"))
        except ValueError as exc:
            raise BoxError(f"登录响应不是 JSON: {data[:200]!r}") from exc
        if obj.get("result") != 0:
            raise BoxError(f"登录失败 result={obj.get('result')} {obj}")
        self.session = obj.get("session")

    def login(self) -> dict:
        self.close()
        self._connect()
        self._login_once()
        payload = {"user": self.user, "password": self._password_hash()}
        return {"result": 0, "session": self.session, "user": payload["user"]}

    def request(self, method: str, path: str, body=None, retry: bool = True):
        """发送请求并返回解析后的 JSON（或原始 bytes）。失败会自动重连重试一次。"""
        if self.session is None:
            self.login()
        payload = None
        if body is not None:
            payload = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode()
        try:
            status, data = self._raw_request(method, path, payload, {"Auth": self.session or ""})
        except (OSError, http.client.HTTPException) as exc:
            if not retry:
                raise BoxError(f"请求 {path} 失败: {exc}") from exc
            self.login()
            return self.request(method, path, body, retry=False)

        if status != 200:
            raise BoxError(f"{method} {path} HTTP {status}: {data[:200]!r}")
        text = data.decode("utf-8", "replace")
        try:
            return parse_relaxed(text)
        except ValueError:
            return data

    # ---------- 业务接口 ----------

    def product_info(self):
        return self.request("GET", "/api/productinfo")

    def get_netinfo(self):
        return self.request("GET", "/api/netinfo")

    def set_netinfo(self, nets):
        return self.request("POST", "/api/netinfo", nets)

    def get_platinfo(self):
        """上级平台（35114）配置，返回列表。"""
        return self.request("GET", "/api/platinfo")

    def set_platinfo(self, plats):
        return self.request("POST", "/api/platinfo", plats)

    def get_gb28181proxy(self):
        return self.request("GET", "/api/gb28181proxy/setting")

    def set_gb28181proxy(self, cfg):
        return self.request("POST", "/api/gb28181proxy/setting", cfg)

    def get_devlist(self):
        return self.request("GET", "/api/devlist")

    def set_devlist(self, cfg):
        return self.request("POST", "/api/devlist", cfg)

    def get_svacconfig(self):
        return self.request("GET", "/api/svacconfig")

    def set_svacconfig(self, cfg):
        return self.request("POST", "/api/svacconfig", cfg)

    def get_transcode(self):
        """SVAC 转码/加密开关：SVACON/OBJAI2SVAC/SEI2SVAC/Max。"""
        return self.request("GET", "/api/transcode/setting")

    def set_transcode(self, cfg):
        return self.request("POST", "/api/transcode/setting", cfg)

    def set_cascadeinfo(self, cfg):
        """共享国标编码：{"chns":[{"gb28181":"","gb35114":"","gbindex":0}]}"""
        return self.request("POST", "/api/cascadeinfo", cfg)

    def set_channel_transcode(self, cfg):
        """通道转码参数（分辨率/码率/帧间隔/安全等级），对应客户端“保存”。"""
        return self.request("POST", "/api/playtrancode", cfg)

    def get_channel_transcode(self, gbindex: int = 0):
        return self.request("POST", "/api/gettrancodeparam", {"gbindex": gbindex})

    def get_time(self):
        return self.request("GET", "/api/system/time")

    def set_time(self, cfg):
        return self.request("POST", "/api/system/time", cfg)

    def discover_cameras(self):
        """国标代理搜索结果：按代理类型分组的设备与通道。"""
        return self.request("GET", "/api/devsearchGB")

    def dev_status(self):
        return self.request("GET", "/api/devstatus")

    def reboot(self):
        return self.request("POST", "/api/reboot", b"")

    def restart_service(self):
        return self.request("POST", "/api/restart", b"")

    def keepalive(self):
        return self.request("POST", "/api/keepalive", b"")

    # ---------- 组合操作 ----------

    def snapshot(self) -> dict:
        """读取一份完整配置快照。"""
        snap = {}
        for key, getter in (
            ("platinfo", self.get_platinfo),
            ("gb28181proxy", self.get_gb28181proxy),
            ("devlist", self.get_devlist),
            ("transcode", self.get_transcode),
            ("svacconfig", self.get_svacconfig),
            ("netinfo", self.get_netinfo),
            ("system_time", self.get_time),
            ("productinfo", self.product_info),
        ):
            try:
                snap[key] = getter()
            except BoxError as exc:
                snap[key] = {"error": str(exc)}
            time.sleep(0.05)
        _normalize_devlist(snap.get("devlist"))

        # 通道转码参数（通道离线时接口返回 404，忽略即可）
        channels = []
        devlist = snap.get("devlist")
        if isinstance(devlist, dict):
            for dev in devlist.get("devinfo") or []:
                for chn in dev.get("chns") or []:
                    gbindex = chn.get("gbindex", 0)
                    try:
                        params = self.get_channel_transcode(gbindex)
                    except BoxError:
                        params = None
                    if isinstance(params, dict) and params.get("result") is None:
                        channels.append({
                            "sessionID": "", "devid": dev.get("id", 0),
                            "chnid": chn.get("id", 0), "playtype": 0,
                            "begtime": "", "endtime": "", "nettype": 0,
                            "recvip": "", "recvport": 0,
                            "width": params.get("width", 0),
                            "height": params.get("height", 0),
                            "bitrate": params.get("bitrate", 0),
                            "intraperiod": params.get("intraperiod", 0),
                            "gbindex": gbindex,
                            "sec_level": params.get("sec_level", 0),
                        })
        if channels:
            snap["channels"] = channels
        return snap
