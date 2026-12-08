# -*- coding: utf-8 -*-
"""集成 smoke 测试（MySQL / Redis / SSH / Ansible / Nacos 契约）。

Nacos 契约 smoke 在本进程内起假 Nacos HTTP 服务（127.0.0.1 随机端口），
用真实 socket 覆盖 httpx 与 curl 两条后端，不需要外部 Nacos 容器；其余
smoke 连接真实 MySQL / Redis / 本机 sshd。

默认不运行：所有用例都由 ``XHM_SMOKE=1`` 显式开启，否则在
``python -m unittest discover -s tests`` 中只显示 skipped，不连接任何外部服务。

CI 中由 ``.github/workflows/ci.yml`` 的 ``smoke`` job 启动一次性的
MySQL/Redis service 容器与本机 sshd，然后运行::

    python -m unittest discover -s tests/smoke -t . -v

连接参数全部来自 ``XHM_SMOKE_*`` 环境变量（见 :mod:`tests.smoke.smoke_helpers`），
只连本机/容器，不访问任何真实生产主机。
"""
