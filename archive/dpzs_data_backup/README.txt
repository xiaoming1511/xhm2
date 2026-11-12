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

本目录位于 archive/，已加入 common/code_quality.py 的 _EXCLUDED_DIRS，不参与质量门禁
（原路径 modules/report/dpzs_data/backup 依赖 "backup" 目录名命中排除规则，评审 P3-⑭ 归档）。
