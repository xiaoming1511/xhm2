#!/bin/bash
# xhm bash 自动补全脚本
# OCR 批次二十五：用 COMP_WORDS[1] 识别一级子命令（原实现只看 prev，
# `xhm remote cmd <TAB>` 会退回补全顶层命令）；compgen 的 ${cur} 一律加引号
# 防分词。
# 评审：命令表不再写死——原静态列表跟着 xhm/__main__.py 的 _SPEC 手工同步，
# 已经漏过 dpzs/env/chq。现在改为现取 `xhm help --commands`（唯一来源
# common/command_catalog.py），取不到时退回最小值，不至于把补全弄坏。
#
# 兼容性：macOS /bin/bash 是 3.2，本文件只用 bash 3.2 特性（read -a 会只读
# 首行，故候选按行 while-read 收集，不使用 mapfile/关联数组等 bash 4 特性）。

# 把 compgen 的候选词写入 COMPREPLY。
# 原先 `COMPREPLY=( $(compgen ...) )` 依赖分词（shellcheck SC2207），还会
# 受路径通配影响；这里按行读取，候选词原样保留，行为与旧实现一致。
_xhm_compreply() {
    local word_list="${1}" cur="${2}" line
    COMPREPLY=()
    while IFS= read -r line; do
        COMPREPLY+=("${line}")
    done < <(compgen -W "${word_list}" -- "${cur}")
}

_xhm_completions() {
    local cur first commands
    COMPREPLY=()
    cur="${COMP_WORDS[COMP_CWORD]}"
    first="${COMP_WORDS[1]:-}"

    # 命令列表：现取目录（失败时只留 help/version，宁可少补全也不要错补全）
    commands="$(xhm help --commands 2> /dev/null)"
    if [ -z "${commands}" ]; then
        commands="help version"
    fi

    # 一级子命令已确定时，按子命令补全参数/子命令（OCR 批次二十五）
    case "${first}" in
        remote)
            if [ "${COMP_CWORD}" -eq 2 ]; then
                _xhm_compreply "cmd cfg fetch copy clean archive" "${cur}"
            else
                case "${COMP_WORDS[2]}" in
                    clean) _xhm_compreply "--yes -y" "${cur}" ;;
                    search) _xhm_compreply "--recent --json" "${cur}" ;;
                esac
            fi
            return 0
            ;;
        search)
            _xhm_compreply "--recent --json" "${cur}"
            return 0
            ;;
        monitor)
            _xhm_compreply "--all --no-console --with-log --json -jar -nginx -redis -nacos" "${cur}"
            return 0
            ;;
        beifen | sync)
            _xhm_compreply "--json" "${cur}"
            return 0
            ;;
        query | sql)
            _xhm_compreply "--json --help" "${cur}"
            return 0
            ;;
        help | version | config | env | doctor | services | code_quality)
            _xhm_compreply "--help --json" "${cur}"
            return 0
            ;;
    esac

    # 默认补全一级命令
    _xhm_compreply "${commands} --help --json" "${cur}"
    return 0
}

complete -F _xhm_completions xhm
