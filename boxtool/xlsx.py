"""解析设备通道 xlsx 模板。

表头（实测）：设备国标ID、设备名称、设备接入协议、设备IP地址、设备端口、设备安全等级、
安全能力等级、摄像机通道国标ID、摄像机通道名称、行政区划ID、通道接入协议、通道IP地址、
通道端口、通道安全等级、设备证书国标ID、通道经度、通道纬度、摄像机类型、安全等级能力、资源共享
"""

from __future__ import annotations

import io

COLUMN_ALIASES = {
    "device_gbcode": ("设备国标ID", "设备国标id", "设备编号"),
    "device_name": ("设备名称",),
    "device_protocol": ("设备接入协议",),
    "box_ip": ("设备IP地址", "设备IP", "盒子IP"),
    "box_ip_eth0": ("设备IP地址eth0", "设备IPeth0"),
    "eth1_gateway": ("设备eth1网关", "eth1网关"),
    "device_port": ("设备端口",),
    "device_sec_level": ("设备安全等级",),
    "chn_gbcode": ("摄像机通道国标ID", "通道国标ID"),
    "chn_name": ("摄像机通道名称", "通道名称"),
    "admin_code": ("行政区划ID",),
    "chn_protocol": ("通道接入协议",),
    "chn_ip": ("通道IP地址", "通道IP"),
    "chn_port": ("通道端口",),
    "chn_sec_level": ("通道安全等级",),
    "cert_gbcode": ("设备证书国标ID",),
    "longitude": ("通道经度",),
    "latitude": ("通道纬度",),
    "camtype": ("摄像机类型",),
    "resource": ("资源共享",),
}


def _norm(value) -> str:
    if value is None:
        return ""
    return str(value).strip()


def parse_xlsx(data: bytes) -> dict:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    ws = wb.worksheets[0]
    rows = ws.iter_rows(values_only=True)
    try:
        header = next(rows)
    except StopIteration:
        raise ValueError("表格为空")

    index = {}
    for key, aliases in COLUMN_ALIASES.items():
        for i, title in enumerate(header):
            if _norm(title) in aliases:
                index[key] = i
                break

    missing = [k for k in ("device_gbcode", "box_ip", "chn_gbcode") if k not in index]
    if missing:
        raise ValueError(f"表格缺少必要列：{missing}（请使用设备通道模板）")

    groups: dict[str, dict] = {}
    warnings = []
    for line_no, row in enumerate(rows, start=2):
        def cell(key):
            i = index.get(key)
            return _norm(row[i]) if i is not None and i < len(row) else ""

        box_ip = cell("box_ip")
        chn_gbcode = cell("chn_gbcode")
        if not box_ip:
            warnings.append(f"第 {line_no} 行缺少设备IP，已跳过")
            continue

        group = groups.setdefault(box_ip, {
            "ip": box_ip,
            "ip_eth0": cell("box_ip_eth0"),
            "eth1_gateway": cell("eth1_gateway") if "eth1_gateway" in index else None,
            "name": cell("device_name") or box_ip,
            "device_gbcode": cell("device_gbcode"),
            "device_port": cell("device_port") or "5060",
            "device_sec_level": cell("device_sec_level"),
            "cert_gbcode": cell("cert_gbcode"),
            "channels": [],
        })
        # 通道国标ID为空的行仍保留盒子信息，仅不生成通道
        if not chn_gbcode:
            continue
        group["channels"].append({
            "gbcode": chn_gbcode,
            "name": cell("chn_name") or chn_gbcode,
            "ip": cell("chn_ip"),
            "port": cell("chn_port") or "5060",
            "sec_level": cell("chn_sec_level") or cell("device_sec_level") or "C",
            "longitude": cell("longitude"),
            "latitude": cell("latitude"),
            "camtype": cell("camtype"),
            "resource": cell("resource"),
            "admin_code": cell("admin_code"),
        })

    no_chn = sum(1 for g in groups.values() if not g["channels"])
    if no_chn:
        warnings.append(f"{no_chn} 台盒子没有通道国标ID，已按无通道导入")
    return {"groups": list(groups.values()), "warnings": warnings}


def read_status(path) -> dict:
    """从表格读取已写入的配置状态：{ip: {configured, time, product_id}}。"""
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.worksheets[0]
    rows = ws.iter_rows(values_only=True)
    try:
        header = [_norm(x) for x in next(rows)]
    except StopIteration:
        wb.close()
        return {}
    idx = {h: i for i, h in enumerate(header)}
    ip_i = None
    for alias in COLUMN_ALIASES["box_ip"]:
        if alias in idx:
            ip_i = idx[alias]
            break
    if ip_i is None:
        wb.close()
        return {}

    def cell(row, name):
        i = idx.get(name)
        return _norm(row[i]) if i is not None and i < len(row) else ""

    result: dict[str, dict] = {}
    for row in rows:
        ip = _norm(row[ip_i]) if ip_i < len(row) else ""
        if not ip:
            continue
        configured = cell(row, "配置状态") == "已配置"
        time_text = cell(row, "配置时间")
        sn = cell(row, "设备序列号")
        prev = result.get(ip)
        if configured or not prev or prev.get("configured") is False:
            result[ip] = {
                "configured": bool(configured or (prev or {}).get("configured")),
                "time": time_text or (prev or {}).get("time", ""),
                "product_id": sn or (prev or {}).get("product_id", ""),
            }
    wb.close()
    return result


def update_status(path, status_by_ip: dict) -> None:
    """把每台盒子的配置状态写回表格（新增/更新 配置状态、配置时间、设备序列号 三列）。"""
    import openpyxl

    wb = openpyxl.load_workbook(path)
    ws = wb.worksheets[0]
    headers = {}
    for idx, cell in enumerate(ws[1], start=1):
        headers[_norm(cell.value)] = idx

    ip_col = None
    for alias in COLUMN_ALIASES["box_ip"]:
        if alias in headers:
            ip_col = headers[alias]
            break
    if ip_col is None:
        return

    def ensure(title: str) -> int:
        if title in headers:
            return headers[title]
        col = ws.max_column + 1
        ws.cell(row=1, column=col, value=title)
        headers[title] = col
        return col

    c_status = ensure("配置状态")
    c_time = ensure("配置时间")
    c_sn = ensure("设备序列号")

    for row in range(2, ws.max_row + 1):
        ip = _norm(ws.cell(row=row, column=ip_col).value)
        st = status_by_ip.get(ip) or {}
        ws.cell(row=row, column=c_status, value="已配置" if st.get("configured") else "未配置")
        ws.cell(row=row, column=c_time, value=st.get("time") or "")
        ws.cell(row=row, column=c_sn, value=st.get("product_id") or "")
    wb.save(path)
