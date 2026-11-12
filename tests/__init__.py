# -*- coding: utf-8 -*-
"""xhm 安全边界回归测试。

覆盖历史上出过问题或改动过的判定点，目的是"锁住"行为：
    - SQL 白名单 / 危险模式（execute_sql）
    - DDL 与无 WHERE 判定（sql_dml）
    - 输出路径白名单（path_validator）
    - 参数与位置参数的注入防护（queryAndUpdate / mysql_client）
    - 远端清理的 log 路径拦截（ansible_ops）
    - 流式输出与导入、锁、时间窗口等基础设施

运行: python -m unittest discover -s tests -v
"""
