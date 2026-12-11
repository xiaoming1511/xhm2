#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Nacos 巡检：实例/配置一致性核查与结果输出。"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from common.utils import (
    ConfigParseError,
    atomic_write_lines,
    detect_active_env_suffixes,
    format_timestamp,
    get_raw_inventory,
    run_command,
    safe_main,
    safe_print,
)


# HTTP 后端：优先 httpx（连接池复用，避免每次请求 fork 一个 curl 进程），
# httpx 缺失或请求异常（如 https 证书不被 certifi 信任）时自动回退 curl。
# 两者都保持「密码走请求体、token 走 Authorization 头」的安全契约（评审 M4）。
def _load_httpx() -> Any:
    """加载可选依赖 httpx；未安装时返回 None（调用方回退 curl）。"""
    try:
        import httpx
    except ImportError:  # pragma: no cover - httpx 为可选依赖
        return None
    return httpx


_httpx: Any = _load_httpx()

_HTTP_TIMEOUT = 30.0
_http_client: Any = None


def _get_http_client() -> Any:
    """惰性创建并复用 httpx.Client（跨线程共享，连接池自动复用连接）。"""
    global _http_client
    if _http_client is None:
        _http_client = _httpx.Client(timeout=_HTTP_TIMEOUT, follow_redirects=True)
    return _http_client


def close_http_client() -> None:
    """关闭并释放共享 httpx.Client（进程退出或测试清理时调用）。"""
    global _http_client
    if _http_client is not None:
        try:
            _http_client.close()
        finally:
            _http_client = None


def _split_http_code(out: str) -> tuple[bool, str]:
    """拆分 curl ``-w`` 追加的 HTTP 状态码，非 2xx 判失败（OCR 批次八）。

    ``curl -s`` 对 401/403/500 仍以 0 退出——鉴权失败/网关错误的响应体
    会被当成正常数据继续解析。
    """
    body, _sep, code = out.rstrip("\n").rpartition("\n")
    code = code.strip()
    if code.isdigit():
        return code.startswith("2"), body
    return True, out


def _curl_post_form(url: str, data: dict[str, Any], timeout: int = 30) -> tuple[bool, str]:
    """curl 回退：POST 表单。

    评审 M3：
    - 值用 ``urlencode`` 预编码后写入 0600 临时文件，再用 ``-d @file``，
      既避免口令出现在 argv（ps 可见），也修复了原来手工拼
      ``k=v&k=v`` 不编码导致口令含 ``&``/``=``/``%`` 时登录必然失败的问题；
    - 临时文件权限显式收紧到 0600，用完即删。
    """
    import tempfile
    from urllib.parse import urlencode

    body = urlencode(data)
    # delete=False：with 结束即关闭，但文件要留给 curl -d @file 读取。
    # 清理必须包住「创建 + 写入」全过程：原先 try/finally 从 with 之后才开始，
    # 一旦 chmod 抛非 OSError 或 write 失败（磁盘满/编码错误），文件就会带着
    # 明文口令残留在 /tmp。
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", delete=False, encoding="utf-8", suffix=".form"
        ) as tmp:
            tmp_name = tmp.name
            with contextlib.suppress(OSError):
                os.chmod(tmp.name, 0o600)
            tmp.write(body)
        cmd = [
            "curl",
            "-s",
            "--max-time",
            str(timeout),
            "-X",
            "POST",
            "-w",
            "\n%{http_code}",
            "-H",
            "Content-Type: application/x-www-form-urlencoded",
            "-d",
            "@{}".format(tmp_name),
            url,
        ]
        ok, out, _err = run_command(cmd, timeout=timeout)
        return _split_http_code(out) if ok else (False, out)
    finally:
        if tmp_name:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)


def _curl_get_json(url: str, token: str, timeout: int = 30) -> tuple[bool, str]:
    """curl 回退：GET，token 经 Authorization 头（不入 URL）。"""
    ok, out, _err = run_command(
        [
            "curl",
            "-s",
            "--max-time",
            str(timeout),
            "-w",
            "\n%{http_code}",
            "-H",
            "Authorization: Bearer {}".format(token),
            url,
        ],
        timeout=timeout,
    )
    return _split_http_code(out) if ok else (False, out)


def _http_post_form(url: str, data: dict[str, Any], timeout: int = 30) -> tuple[bool, str]:
    """POST 表单：httpx 优先，异常或无 httpx 时回退 curl。"""
    if _httpx is not None:
        try:
            resp = _get_http_client().post(url, data=data, timeout=timeout)
            return resp.status_code < 400, resp.text
        # httpx 异常一律回退 curl（可选依赖/证书/网络问题都可能抛不同异常）。
        except (_httpx.HTTPError, _httpx.InvalidURL) as exc:
            safe_print("[!] httpx 登录请求失败，回退 curl: {}".format(exc))
    return _curl_post_form(url, data, timeout)


def _http_get_json(url: str, token: str, timeout: int = 30) -> tuple[bool, str]:
    """GET（带 Authorization 头）：httpx 优先，异常或无 httpx 时回退 curl。"""
    if _httpx is not None:
        try:
            resp = _get_http_client().get(
                url, headers={"Authorization": "Bearer {}".format(token)}, timeout=timeout
            )
            return resp.status_code < 400, resp.text
        # httpx 异常一律回退 curl（可选依赖/证书/网络问题都可能抛不同异常）。
        except (_httpx.HTTPError, _httpx.InvalidURL) as exc:
            safe_print("[!] httpx 查询请求失败，回退 curl: {}".format(exc))
    return _curl_get_json(url, token, timeout)


# --- 配置常量 ---
# 评审 P2-11：端口/命名空间/账号配置化（framework.yaml check_nacos 节，环境变量可覆盖）
# 评审 L-4：不再在 import 时取值，改为每次调用读取，支持运行期注入/热更新。
def _nacos_pass() -> str | None:
    """Nacos 口令（每次实时读环境变量，避免 import 后修改 env 失效）。"""
    return os.environ.get("NACOS_PASS")


def _nacos_user() -> str:
    """Nacos 账号：环境变量优先，其次 framework.yaml check_nacos.user（评审 P2-11）。"""
    from modules.monitor.check_nacos.config import USER

    return os.getenv("NACOS_USER") or str(USER)


def _nacos_namespace() -> str:
    """Nacos 命名空间：环境变量优先，其次 framework.yaml check_nacos.namespace。"""
    from modules.monitor.check_nacos.config import NAMESPACE

    return os.getenv("NACOS_NAMESPACE") or str(NAMESPACE)


# 新增/确认：Nacos 中使用的分组名（framework.yaml 的 check_nacos.nacos_group）
LOG_DIR = os.path.dirname(os.path.abspath(__file__))


def _get_nacos_group() -> str:
    """惰性读取 Nacos 分组名（兼容脚本模式，评审 P2-14）。"""
    from modules.monitor.check_nacos.config import NACOS_GROUP

    return str(NACOS_GROUP)


def _nacos_scheme() -> str:
    """返回 Nacos 访问协议（framework.yaml check_nacos.scheme，默认 http）。

    评审 M4：生产建议配置 https；凭据与 token 不再走明文 URL。

    Returns:
        "http" 或 "https"
    """
    from modules.monitor.check_nacos.config import SCHEME

    return str(SCHEME or "http")


def _nacos_port() -> int:
    """返回 Nacos 端口（framework.yaml check_nacos.port，默认 8848）。"""
    try:
        from modules.monitor.check_nacos.config import PORT

        return int(PORT or 8848)
    except (TypeError, ValueError):
        return 8848


def get_expected_map_for_env(label: str) -> dict[str, list[str]]:
    """
    根据环境标签（a/b/c）从 Ansible 清单中获取预期的应用部署映射关系。
    """
    raw_inv = get_raw_inventory()
    gv_jar = raw_inv.get("group_vars", {}).get("jar", {})
    apps_base = gv_jar.get("apps_base", [])
    host_vars = raw_inv.get("host_vars", {})

    expected_map: dict[str, list[str]] = {}
    target_group = "jar_{}".format(label)

    for group_name, hosts in raw_inv.get("hosts_by_group", {}).items():
        if group_name != target_group:
            continue
        for host in hosts:
            inv_name = host.get("name")
            ip = host.get("ansible_host")
            current_host_apps = [a.get("name") for a in apps_base if a.get("name")]
            extra = host_vars.get(inv_name, {}).get("apps_extra", [])
            current_host_apps.extend([a.get("name") for a in extra if a.get("name")])

            for app in current_host_apps:
                expected_map.setdefault(app, [])
                if ip not in expected_map[app]:
                    expected_map[app].append(ip)
    return expected_map


def detect_env() -> str | None:
    """
    环境自动检测逻辑
    """
    active = detect_active_env_suffixes(labels=["a", "b", "c"], check_ports=False)
    return active[0] if active else None


def write_results(results: list[tuple[str, str, str, int]]) -> bool:
    """
    仅输出最新的实时结果文件，并采用 JSON 格式以解决字段偏移问题。

    写入方式与 process_monitor / file_check_monitor 对齐：先写同目录临时文件
    再 os.replace。原实现用 write_text（先截断再写），下游若在本进程写入途中
    读取，会拿到半截 JSON —— 行被截断后解析失败，该条巡检结果静默丢失。

    说明：仓库内没有读取方（告警的 nacos_server_fail 读的是
    process_monitor/output/nacos/...），此处保留文件名与路径不变，仅为兼容
    仓库外的消费方（FTP 抓取 / 人工查看）。

    Returns:
        True 表示已落盘；False 表示写入失败（调用方需把失败带进退出码）。
    """
    temp_file = os.path.join(LOG_DIR, "check_nacos_server_temp.txt")

    json_lines: list[str] = []
    for row in results:
        data_entry = {
            "event_time": row[0],
            "app_name": row[1],
            "ip": row[2],
            "status": str(row[3]),
            "module": "nacos_inspection",
        }
        json_lines.append(json.dumps(data_entry, ensure_ascii=False) + "\n")

    try:
        atomic_write_lines(temp_file, json_lines)
        safe_print(f"[+] 巡检结果已更新: {temp_file}")
    except (OSError, ValueError) as e:
        safe_print(f"[-] 写入结果失败: {e}")
        return False
    return True


def _login_nacos(nacos_ips: list[str]) -> tuple[str | None, str | None]:
    """登录 Nacos 获取 token（密码走请求体，不落命令行；httpx 优先，curl 回退）。

    访问协议取 framework.yaml check_nacos.scheme（默认 http，可配 https）。
    """
    scheme = _nacos_scheme()
    # 评审 M3：http 下账号/口令/accessToken 明文过网，至少显式告警一次
    if scheme == "http":
        safe_print("[!] Nacos 使用 http 明文传输账号口令与 token，建议在 framework.yaml 改为 https")
    url_tpl = "{0}://{1}/nacos/v1/auth/users/login"
    for ip in nacos_ips:
        addr = "{}:{}".format(ip, _nacos_port())
        ok, out = _http_post_form(
            url_tpl.format(scheme, addr),
            {"username": _nacos_user(), "password": _nacos_pass()},
        )
        if ok and out:
            try:
                token = json.loads(out).get("accessToken")
                if token:
                    return token, addr
            except (ValueError, AttributeError) as e:
                safe_print("[-] Nacos 登录响应解析失败 ({}): {}".format(addr, e))
                continue
    return None, None


def _query_one_app(active_nacos: str, token: str, app_name: str) -> tuple[str, list[str], bool]:
    """查询单个应用在 Nacos 中的实例 IP 列表。

    评审 P1-13：查询失败（网络抖动/超时/响应异常）返回 failed=True，
    与「实例确实缺失」区分，避免全量误报缩容。

    Args:
        active_nacos: 活动 Nacos 节点地址
        token: 访问 token
        app_name: 应用名

    Returns:
        (app_name, 实例IP列表, 是否查询失败)
    """
    scheme = _nacos_scheme()
    full_service_name = "{}@@{}".format(_get_nacos_group(), app_name)
    # 评审 M4：accessToken 不再拼入 URL 查询串，改经 Authorization header 传递，
    # 避免 token 落入 URL/访问日志
    # OCR 批次二十七：serviceName（形如 GROUP@@app）与 namespaceId 直接拼 URL
    # 未做 URL 编码，含空格/#/&/% 等保留字符时会把请求 URL 拆坏（如 # 后内容
    # 被当作 fragment 丢弃），导致查询失败被误判为环境异常。统一 urlencode。
    from urllib.parse import urlencode

    det_url = "{0}://{1}/nacos/v1/ns/instance/list?{2}".format(
        scheme,
        active_nacos,
        urlencode({"serviceName": full_service_name, "namespaceId": _nacos_namespace()}),
    )

    ok, d_out = _http_get_json(det_url, token)

    if not ok or not d_out:
        safe_print("[-] Nacos 实例查询失败（非业务异常）: {}".format(app_name))
        return app_name, [], True

    try:
        actual_ips = [h.get("ip") for h in json.loads(d_out).get("hosts", [])]
    except (ValueError, AttributeError):
        safe_print("[-] Nacos 实例响应解析失败（非业务异常）: {}".format(app_name))
        return app_name, [], True
    return app_name, actual_ips, False


def _query_app_instances(
    active_nacos: str, token: str, expected_map: dict[str, list[str]]
) -> dict[str, tuple[list[str], bool]]:
    """并行查询所有应用的 Nacos 实例。

    评审 P1-13：查询失败（网络抖动/超时）必须与「实例确实缺失」区分。
    返回 {app: (实例IP列表, 查询是否失败)}。

    Returns:
        app -> (实际实例列表, 本次查询是否失败)
    """
    app_results: dict[str, tuple[list[str], bool]] = {}
    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = {
            executor.submit(_query_one_app, active_nacos, token, app): app for app in expected_map
        }
        for future in as_completed(futures):
            try:
                app_name, actual_ips, failed = future.result()
                app_results[app_name] = (actual_ips, failed)
            # 单应用查询异常不能中断其余应用，标记为查询失败。
            except Exception as e:
                app_name = futures[future]
                app_results[app_name] = ([], True)
                safe_print("[-] Nacos 查询异常 ({}): {}".format(app_name, e))

    return app_results


def _compare_results(
    expected_map: dict[str, list[str]],
    app_results: dict[str, tuple[list[str], bool]],
    current_time: str,
) -> list[tuple[str, str, str, int]]:
    """比较预期和实际结果。

    状态码语义：0=实例缺失（业务异常-缩容）、1=正常、2=查询失败（环境异常，
    不得误报为缩容）。查询失败的应用整体标记 2。

    Args:
        expected_map: 预期应用->主机IP 映射
        app_results: 查询结果 {app: (实例IP列表, 是否查询失败)}
        current_time: 巡检时间

    Returns:
        结果行列表 (时间, 应用, IP, 状态码)
    """
    all_results: list[tuple[str, str, str, int]] = []
    for app_name, target_ips in expected_map.items():
        actual_ips, failed = app_results.get(app_name, ([], True))
        for target_ip in target_ips:
            if failed:
                status_code = 2
            elif target_ip in actual_ips:
                status_code = 1
            else:
                status_code = 0
            all_results.append((current_time, app_name, target_ip, status_code))
    return all_results


@safe_main
def main() -> None:
    """main"""
    from common.output import create_formatter

    if not _nacos_pass():
        raise ConfigParseError("环境变量 NACOS_PASS 未设置，请先配置后再运行。")

    parser = argparse.ArgumentParser(description="Nacos 实例状态巡检工具")
    parser.add_argument("-p", action="store_true", help="是否在屏幕打印输出详细结果")
    parser.add_argument(
        "--json", action="store_true", dest="json_mode", help="以 JSON 格式输出结果"
    )
    args = parser.parse_args()
    fmt = create_formatter(json_mode=args.json_mode, command="nacos")

    label = detect_env()
    if not label:
        fmt.error("未发现运行中的 Nginx 环境。")
        # OCR 批次八：早退必须交出退出码——原先 return 跳过了结尾的
        # output_result()，cron 看到的永远是 0。
        sys.exit(fmt.output_result())

    expected_map = get_expected_map_for_env(label)
    nacos_group_inv = "nacos_{}".format(label)
    nacos_ips = [
        h.get("ansible_host")
        for h in get_raw_inventory().get("hosts_by_group", {}).get(nacos_group_inv, [])
    ]

    token, active_nacos = _login_nacos(nacos_ips)
    if not token or not active_nacos:
        fmt.error("无法连接到 Nacos 或登录失败。")
        sys.exit(fmt.output_result())

    current_time = format_timestamp("%Y-%m-%d %H:%M:%S")

    fmt.info("活动环境: {} | Nacos 节点: {}".format(label.upper(), active_nacos))

    app_results = _query_app_instances(active_nacos, token, expected_map)
    all_results = _compare_results(expected_map, app_results, current_time)
    query_failed_apps = [app for app, (_, failed) in app_results.items() if failed]
    if query_failed_apps:
        safe_print(
            "[!] 存在查询失败（环境异常，未计入缩容判定）: {}".format(", ".join(query_failed_apps))
        )

    if not write_results(all_results):
        # OCR：写入失败原先只打一行就继续，退出码仍为 0——巡检结果没落盘
        # 与「一切正常」在 cron 侧无法区分。记入 formatter 让退出码非零。
        fmt.error("巡检结果写入失败")

    result_data = {
        "environment": label,
        "nacos_node": active_nacos,
        "query_failed_apps": query_failed_apps,
        "results": [{"app": r[1], "ip": r[2], "status": r[3]} for r in all_results],
    }
    fmt.success("Nacos 巡检完成", data=result_data)
    # 登录失败 / 无活跃环境时 fmt.error 已置 code=1，这里必须把它交出去：
    # 原实现丢弃返回值，cron 看到的永远是 0，巡检失败也不会重试或告警。
    sys.exit(fmt.output_result())


if __name__ == "__main__":
    main()


# ============================================================
# cli.py 唯一路由自注册（评审 #2）：import 时注册；
# 脚本模式（python3 xxx.py）运行时由 __main__ guard 跳过
# ============================================================
if __name__ != "__main__":
    from common.entrypoint import register_module_entry

    register_module_entry("check-nacos")
