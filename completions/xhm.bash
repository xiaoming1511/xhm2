#!/bin/bash
# xhm bash 自动补全脚本
# OCR 批次二十五：用 COMP_WORDS[1] 识别一级子命令（原实现只看 prev，
# `xhm remote cmd <TAB>` 会退回补全顶层命令）；compgen 的 ${cur} 一律加引号
# 防分词。
# 评审：命令表不再写死——原静态列表跟着 xhm/__main__.py 的 _SPEC 手工同步，
# 已经漏过 dpzs/env/chq。现在改为现取 `xhm help --commands`（唯一来源
# common/command_catalog.py），取不到时退回最小值，不至于把补全弄坏。

_xhm_completions() {
    local cur prev first commands
    COMPREPLY=()
    cur="${COMP_WORDS[COMP_CWORD]}"
    prev="${COMP_WORDS[COMP_CWORD-1]}"
    first="${COMP_WORDS[1]:-}"

    # 命令列表：现取目录（失败时只留 help/version，宁可少补全也不要错补全）
    commands="$(xhm help --commands 2>/dev/null)"
    if [ -z "${commands}" ]; then
        commands="help version"
    fi

    # 一级子命令已确定时，按子命令补全参数/子命令（OCR 批次二十五）
    case "${first}" in
        remote)
            if [ "${COMP_CWORD}" -eq 2 ]; then
                COMPREPLY=( $(compgen -W "cmd cfg fetch copy clean archive" -- "${cur}") )
            else
                case "${COMP_WORDS[2]}" in
                    clean)    COMPREPLY=( $(compgen -W "--yes -y" -- "${cur}") ) ;;
                    search)   COMPREPLY=( $(compgen -W "--recent --json" -- "${cur}") ) ;;
                esac
            fi
            return 0
            ;;
        search)
            COMPREPLY=( $(compgen -W "--recent --json" -- "${cur}") )
            return 0
            ;;
        monitor)
            COMPREPLY=( $(compgen -W "--all --no-console --with-log --json -jar -nginx -redis -nacos" -- "${cur}") )
            return 0
            ;;
        beifen|sync)
            COMPREPLY=( $(compgen -W "--json" -- "${cur}") )
            return 0
            ;;
        query|sql)
            COMPREPLY=( $(compgen -W "--json --help" -- "${cur}") )
            return 0
            ;;
        help|version|config|env|doctor|services|code_quality)
            COMPREPLY=( $(compgen -W "--help --json" -- "${cur}") )
            return 0
            ;;
    esac

    # 默认补全一级命令
    COMPREPLY=( $(compgen -W "${commands} --help --json" -- "${cur}") )
    return 0
}

complete -F _xhm_completions xhm
