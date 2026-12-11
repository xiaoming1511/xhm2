# -*- coding: utf-8 -*-
"""xhm 性能基准回归套件（独立于默认 unittest 套件）。

运行方式（仓库根目录）::

    python3 -m benchmarks.run

默认 `python3 -m unittest discover -s tests` 不会收集本目录，因此基准不会
拖慢默认测试套件；CI 由 ``.github/workflows/ci.yml`` 的 ``benchmark`` job
显式运行。
"""
