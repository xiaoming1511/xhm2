#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文件同步分发：多主机并行 rsync 同步。"""

import glob
import sys

from common.audit import log_audit
from common.exit_codes import EXIT_CONFIG, EXIT_RUNTIME
from common.utils import dispatch_files, parallel_sync, parse_ips, safe_main


def _audit_sync(src_host: str, src_path: str, target_input: str,
                dest_path: str, data: dict) -> None:
    """写入审计日志（成败均写，失败口径由调用方处理并输出）。

    Args:
        src_host: 源主机（local 为本地）
        src_path: 源路径
        target_input: 目标主机标识
        dest_path: 目标路径
        data: 结果数据字典（含 success/fail/统计）
    """
    log_audit(
        "deploy.sync", target_input,
        "{} {} -> {}".format(src_host, src_path, dest_path),
        bool(data.get("success", False)) and not data.get("fail", 0),
        detail=str(data)[:200],
    )


@safe_main
def main() -> None:
    """main"""
    from common.output import create_formatter

    json_mode = "--json" in sys.argv
    args = [a for a in sys.argv[1:] if a != "--json"]
    fmt = create_formatter(json_mode=json_mode, command="sync")

    if len(args) != 4:
        fmt.info("用法说明:")
        fmt.info("1. 远程中转: python3 deploy_sync.py <源主机> <源路径> <目标组> <目标路径> [--json]")
        fmt.info("2. 本地分发: python3 deploy_sync.py local <本地路径> <目标组> <目标路径> [--json]")
        return

    src_host = args[0]
    src_path = args[1]
    target_input = args[2]
    dest_path = args[3]

    if src_host.lower() == "local":
        fmt.info("模式：本地分发 | 源路径: {}".format(src_path))
        ips = parse_ips(target_input)
        local_files = glob.glob(src_path)
        # 评审：本地模式 glob 空匹配时 dispatch_files 短路返回「全成功」，
        # 写错的源路径被报成全部同步成功；远程分支空匹配是显式失败，两模式
        # 口径不一致。先校验，空匹配按配置错误退出。
        if not local_files:
            fmt.error("源路径 [{}] 下未匹配到任何文件".format(src_path),
                      code=EXIT_CONFIG)
            sys.exit(fmt.output_result())
        success_count, failed = dispatch_files(local_files, ips, dest_path)
        data = {
            "source": src_path,
            "target": target_input,
            # OCR 批次二十八：统一两种模式的 --json schema——success 固定为
            # 布尔值（远程分支即如此），成功主机数放独立键 success_hosts，
            # 消费方不再需要猜测 success 是计数还是标志位。
            "success": not failed,
            "success_hosts": success_count,
            "fail": len(failed),
            "failed_hosts": [ip for ip, _ in failed],
        }
    else:
        fmt.info("模式：远程中转 | 源主机: {}".format(src_host))
        rc = parallel_sync(src_host, src_path, target_input, dest_path)
        if rc != 0:
            fmt.error("远程中转同步失败（rc={}）".format(rc), code=EXIT_RUNTIME)
            sys.exit(fmt.output_result())
        data = {
            "source": src_host,
            "target": target_input,
            "success": rc == 0,
            "fail": rc != 0,
        }

    # 审计无论成败都写（原 _report_sync 的前半段）
    _audit_sync(src_host, src_path, target_input, dest_path, data)

    # 评审：失败必须先于成功摘要输出。原实现先 fmt.success + output_result
    # （--json 下打出 success:true, code:0），随后 _report_sync 才抛
    # XhmError——JSON 声称成功、退出码却是 2，自相矛盾。
    if (not data.get("success", True)) or data.get("fail", 0):
        fmt.error("同步存在失败主机，请检查上述日志")
        sys.exit(fmt.output_result())

    fmt.success("同步完成", data=data)
    fmt.output_result()


if __name__ == "__main__":
    main()


# ============================================================
# cli.py 唯一路由自注册（评审 #2）：import 时注册；
# 脚本模式（python3 xxx.py）运行时由 __main__ guard 跳过
# ============================================================
if __name__ != "__main__":
    from common.entrypoint import register_module_entry
    register_module_entry(
        command="deploy-sync",
        module_import="modules.deploy.deploy_sync.deploy_sync",
        aliases=["sync"],  # OCR 批次二十八：对齐同级关键字参数缩进
        help_text="文件同步分发",
    )
