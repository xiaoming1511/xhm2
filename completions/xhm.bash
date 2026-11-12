#!/bin/bash
# xhm bash 自动补全脚本

_xhm_completions() {
    local cur prev commands
    COMPREPLY=()
    cur="${COMP_WORDS[COMP_CWORD]}"
    prev="${COMP_WORDS[COMP_CWORD-1]}"
    
    # 命令列表
    commands="help version monitor beifen sync ansible svc service alert sql query nacos nginx filecheck dispatch hshyj hshsz config services code_quality remote search"
    
    # 子命令
    case "${prev}" in
        remote)
            COMPREPLY=( $(compgen -W "cmd cfg fetch copy clean archive" -- ${cur}) )
            return 0
            ;;
        search)
            COMPREPLY=( $(compgen -W "--recent --json" -- ${cur}) )
            return 0
            ;;
        monitor)
            COMPREPLY=( $(compgen -W "--all --no-console --with-log --json -jar -nginx -redis -nacos" -- ${cur}) )
            return 0
            ;;
        beifen|sync)
            COMPREPLY=( $(compgen -W "--json" -- ${cur}) )
            return 0
            ;;
    esac
    
    # 默认补全命令
    COMPREPLY=( $(compgen -W "${commands} --help --json" -- ${cur}) )
    return 0
}

complete -F _xhm_completions xhm
