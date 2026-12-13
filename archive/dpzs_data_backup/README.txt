dpzs 报表模块历史版本归档（2026-11-10 整合）

dpzs_temp.py
    dpzs.py 改造前的旧版。含 capability_map 归一化与 8.8.8.8 探测的旧实现。
    仅作回溯参考，不再运行。

dpzs20261015.py
    dpzs.py + collect 采集子系统的合并体。collect 部分已抽到
    ../dpzs_collect.py，v1/v2/v3 部分当时与 ../dpzs.py 一致。

整合后的结构：
    dpzs.py         入口 + v1/v2/v3 格式
    dpzs_collect.py collect 采集模式
    dpzs_common.py  两边共用的配置/主机信息/推送

本目录位于 archive/，common/code_quality.py 的 _EXCLUDED_DIRS 含 "archive" 与 "backup"：
从仓库根遍历时会排除本目录；显式把 archive/ 或其中某个文件当检查目标时仍会检查（口径见
下方冻结说明）。ruff 仍会检查。
（原路径 modules/report/dpzs_data/backup 依赖 "backup" 目录名命中排除规则，评审 P3-⑭ 归档）。

冻结说明
    本目录是 2026-10-15 状态的历史快照（2026-11-10 整合时归档留存），已作逻辑冻结：
    不参与构建、不被任何代码导入、不参与部署；不再改行为、不修 bug、不重构。

    注意它已不是任何一版 master 的逐字副本：归档后被风格批次（9aef4a3）与全仓
    ruff format（7908d80）改写过，行为未变但代码已重排。后续的格式化工具仍可能重写
    排版，这是刻意允许的，不算破坏逻辑冻结。

    保留它的目的是回溯「当时怎么写的」，因此不做重构，也不追求与现行
    modules/report/dpzs_data/dpzs.py 同步。dpzs20261015.py 中 _build_collect_rows（CC 19）
    与 process_data_by_collect（D 29）的复杂度是有意保留的，不是待办：重构一份不运行的
    快照没有收益。

    各工具的实际口径（不要笼统理解成「不参与质量门禁」）：
        ruff check / ruff format   会检查。pyproject.toml 的 extend-exclude 只有
                                   .venv/build/dist/.tools，archive/ 刻意留在检查范围内，
                                   以免这些脚本随共享模块变更而静默漂移。
        mypy --strict              不检查。overrides 的 module 列表只覆盖 benchmarks、
                                   common、menus、modules、xhm 等包。
        coverage                   不统计。CI 跑 --source=common,menus,modules,xhm。
        code_quality（CC/行长等）   从仓库根遍历时不检查。_EXCLUDED_DIRS 含 "archive"
                                   与 "backup"，_iter_python_files 的 os.walk 会跳过它们；
                                   但显式以 archive/ 或其中文件为目标时仍会检查（目录排除
                                   只发生在遍历阶段，_should_exclude_file 不看目录名）。

    将来若需要复用这里的逻辑，正确做法是把所需函数搬进 modules/report/dpzs_data/
    之后再改，而不是直接修改本快照。
