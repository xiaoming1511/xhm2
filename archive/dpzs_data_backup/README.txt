dpzs 报表模块历史版本归档（2026-11-10 整合）

dpzs_temp.py
    dpzs.py 改造前的旧版（448 行）。差异 44 行，含 capability_map 归一化
    与 8.8.8.8 探测的旧实现。仅作回溯参考，不再运行。

dpzs20261015.py
    dpzs.py + collect 采集子系统的合并体（940 行）。collect 部分已抽到
    ../dpzs_collect.py，v1/v2/v3 部分与 ../dpzs.py 一致。

整合后的结构：
    dpzs.py         入口 + v1/v2/v3 格式
    dpzs_collect.py collect 采集模式
    dpzs_common.py  两边共用的配置/主机信息/推送

本目录位于 archive/，已加入 common/code_quality.py 的 _EXCLUDED_DIRS，不参与 code_quality
检查（ruff 仍会检查，口径见下方冻结说明）。
（原路径 modules/report/dpzs_data/backup 依赖 "backup" 目录名命中排除规则，评审 P3-⑭ 归档）。

冻结说明
    本目录是 2026-11-10 整合时的历史快照，已冻结，不再修改：不参与构建、不被任何代码
    导入、不参与部署。它唯一的价值是「与当时的 master 保持一致」，因此这里的问题不做修复
    ——包括 dpzs20261015.py 中 _build_collect_rows（CC 19）与 process_data_by_collect
    （D 29）的复杂度，它们是有意保留的，不是待办；重构一份不运行的快照没有收益，反而会
    让这唯一的参照价值失效。

    各工具的实际口径（不要笼统理解成「不参与质量门禁」）：
        ruff check / ruff format   会检查。pyproject.toml 的 extend-exclude 只有
                                   .venv/build/dist/.tools，archive/ 刻意留在检查范围内，
                                   以免这些脚本随共享模块变更而静默漂移。
        mypy --strict              不检查。overrides 的 module 列表只覆盖 benchmarks、
                                   common、menus、modules、xhm 等包。
        coverage                   不统计。CI 跑 --source=common,menus,modules,xhm。
        code_quality（CC/行长等）   不检查。common/code_quality.py 的 _EXCLUDED_DIRS
                                   含 "archive" 与 "backup"。

    将来若需要复用这里的逻辑，正确做法是把所需函数搬进 modules/report/dpzs_data/
    之后再改，而不是直接修改本快照。
