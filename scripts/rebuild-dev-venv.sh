#!/usr/bin/env bash
# ============================================================================
# rebuild-dev-venv.sh — 按 requirements-dev.txt 的精确版本创建/重建 dev venv
#
# 用法（仓库任意目录）：
#   scripts/rebuild-dev-venv.sh
#   scripts/rebuild-dev-venv.sh --python /path/to/python3.13 --venv /path/to/venv
#   XHM_DEV_PYTHON=/path/to/python3.13 scripts/rebuild-dev-venv.sh
#   XHM_DEV_VENV=/path/to/venv scripts/rebuild-dev-venv.sh
#
# 约定（详见 docs/DEV_VENV.md）：
#   - 解释器最低 Python 3.13.17（见 xhm/env_check.py 与 pyproject.toml），
#     默认取 PATH 上的 python3.13，可用 XHM_DEV_PYTHON 或 --python 覆盖；
#   - venv 默认放在持久目录 ${XHM_DEV_VENV:-$HOME/.venvs/xhm-dev}，不默认 /tmp；
#   - 目标目录若已是 venv（含 pyvenv.cfg）则删除重建，重复运行幂等；
#     已存在但不是 venv 的非空目录或符号链接会拒绝删除并报错退出；
#   - 先按 requirements.lock（--require-hashes）安装运行时依赖，再按
#     requirements-dev.txt 的精确 pin 安装开发工具（requirements-dev.txt 头部
#     约定与 ci.yml 的安装顺序一致）；
#   - set -euo pipefail：任一步骤失败立即非零退出；完成后打印关键版本。
# ============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"

PYTHON_REQUESTED="${XHM_DEV_PYTHON:-python3.13}"
VENV_DIR="${XHM_DEV_VENV:-$HOME/.venvs/xhm-dev}"

usage() {
    cat << 'EOF'
用法: scripts/rebuild-dev-venv.sh [--python PATH] [--venv DIR]

按 requirements-dev.txt 的精确版本创建/重建 dev venv。

选项:
  --python PATH   指定解释器（默认: $XHM_DEV_PYTHON，未设置时为 python3.13）
  --venv DIR      指定 venv 目录（默认: $XHM_DEV_VENV，未设置时为 $HOME/.venvs/xhm-dev）
  -h, --help      显示本帮助

解释器最低要求 Python 3.13.17（与 xhm/env_check.py 一致）。
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --python)
            if [ "$#" -lt 2 ]; then
                echo "错误：--python 需要一个参数" >&2
                exit 2
            fi
            PYTHON_REQUESTED="$2"
            shift 2
            ;;
        --python=*)
            PYTHON_REQUESTED="${1#--python=}"
            shift
            ;;
        --venv)
            if [ "$#" -lt 2 ]; then
                echo "错误：--venv 需要一个参数" >&2
                exit 2
            fi
            VENV_DIR="$2"
            shift 2
            ;;
        --venv=*)
            VENV_DIR="${1#--venv=}"
            shift
            ;;
        -h | --help)
            usage
            exit 0
            ;;
        *)
            echo "错误：未知参数：$1（用 --help 查看用法）" >&2
            exit 2
            ;;
    esac
done

if [ -z "$VENV_DIR" ]; then
    echo "错误：venv 目录不能为空" >&2
    exit 2
fi
case "$VENV_DIR" in
    /*) ;;
    *) VENV_DIR="$PWD/$VENV_DIR" ;;
esac
if [ "$VENV_DIR" = "/" ]; then
    echo "错误：拒绝把 / 作为 venv 目录" >&2
    exit 2
fi

if ! PY_BIN="$(command -v -- "$PYTHON_REQUESTED" 2> /dev/null)"; then
    echo "错误：找不到 Python 解释器：$PYTHON_REQUESTED" >&2
    echo "      需要 Python >= 3.13.17；可用 XHM_DEV_PYTHON 或 --python 指定解释器路径" >&2
    exit 1
fi
if ! PY_VERSION="$("$PY_BIN" -c 'import sys; print("{}.{}.{}".format(*sys.version_info[:3]))' 2> /dev/null)"; then
    echo "错误：无法执行 Python 解释器：$PY_BIN" >&2
    exit 1
fi
if ! "$PY_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 13, 17) else 1)'; then
    echo "错误：Python ${PY_VERSION} 不满足最低要求 3.13.17（${PY_BIN}）" >&2
    echo "      请安装或指定 Python 3.13.17+（本仓 CI 使用 ubuntu-22.04 + Python 3.13.17）" >&2
    exit 1
fi

if [ ! -f "$REPO_ROOT/requirements-dev.txt" ] || [ ! -f "$REPO_ROOT/requirements.lock" ]; then
    echo "错误：仓库根缺少 requirements-dev.txt 或 requirements.lock：$REPO_ROOT" >&2
    exit 1
fi

if [ -L "$VENV_DIR" ]; then
    echo "错误：$VENV_DIR 是符号链接，拒绝自动删除或覆盖" >&2
    exit 1
elif [ -e "$VENV_DIR" ]; then
    if [ ! -d "$VENV_DIR" ]; then
        echo "错误：$VENV_DIR 已存在但不是目录" >&2
        exit 1
    fi
    if [ -f "$VENV_DIR/pyvenv.cfg" ]; then
        echo "[*] 删除已有 venv：$VENV_DIR"
        rm -rf -- "$VENV_DIR"
    elif [ -z "$(ls -A -- "$VENV_DIR")" ]; then
        rmdir -- "$VENV_DIR"
    else
        echo "错误：$VENV_DIR 已存在且不是 venv（缺少 pyvenv.cfg），拒绝自动删除" >&2
        echo "      请换一个 XHM_DEV_VENV/--venv 路径，或确认内容后手工清理" >&2
        exit 1
    fi
fi

echo "[*] 创建 venv：${VENV_DIR}（Python ${PY_VERSION}，解释器 ${PY_BIN}）"
mkdir -p -- "$(dirname -- "$VENV_DIR")"
"$PY_BIN" -m venv "$VENV_DIR"
VENV_PY="$VENV_DIR/bin/python"
if [ ! -x "$VENV_PY" ]; then
    echo "错误：venv 创建后未找到可执行解释器：$VENV_PY" >&2
    exit 1
fi

echo "[*] 升级 pip"
"$VENV_PY" -m pip install --upgrade pip
echo "[*] 安装运行时依赖（requirements.lock，--require-hashes）"
"$VENV_PY" -m pip install --require-hashes -r "$REPO_ROOT/requirements.lock"
echo "[*] 安装开发依赖（requirements-dev.txt，精确 pin）"
"$VENV_PY" -m pip install -r "$REPO_ROOT/requirements-dev.txt"
echo "[*] 校验已安装依赖一致性（pip check）"
"$VENV_PY" -m pip check

print_pkg() {
    local name="$1"
    local version=""
    version="$("$VENV_PY" -c 'import importlib.metadata as m, sys; print(m.version(sys.argv[1]))' "$name" 2> /dev/null || true)"
    if [ -z "$version" ]; then
        version="未安装（requirements-dev.txt 未包含）"
    fi
    printf '  %-16s %s\n' "$name" "$version"
}

echo "[+] 关键版本（${VENV_DIR}）"
printf '  %-16s %s\n' "python" "$("$VENV_PY" --version 2>&1)"
printf '  %-16s %s\n' "pip" "$("$VENV_PY" -m pip --version 2>&1)"
for pkg in ansible-core ansible-lint ruff mypy coverage pre-commit bandit httpx PyYAML types-PyYAML pip-audit actionlint-py shellcheck-py zizmor radon; do
    print_pkg "$pkg"
done
echo "[+] dev venv 重建完成：${VENV_PY}"
