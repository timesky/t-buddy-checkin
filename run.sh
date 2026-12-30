#!/bin/sh
# 独立 CLI 入口：把 src 挂到 PYTHONPATH，零 pip 安装即可运行。
# 需要 Python >= 3.11（tomllib）。launchd 等最小 PATH 环境下 python3 可能解析到
# 系统 3.9，所以这里显式挑选满足版本要求的解释器（可用 BUDDY_PYTHON 覆盖）。
set -e
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$DIR"
export PYTHONPATH="$DIR/src${PYTHONPATH:+:$PYTHONPATH}"
# launchd 把 stdout 重定向到文件时 Python 默认块缓冲，日志会长期为空
export PYTHONUNBUFFERED=1

PY=""
if [ -n "$BUDDY_PYTHON" ]; then
    PY="$BUDDY_PYTHON"
else
    for cand in \
        /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.11 \
        /opt/homebrew/bin/python3 \
        /usr/local/bin/python3.13 /usr/local/bin/python3.12 /usr/local/bin/python3.11 \
        /usr/local/bin/python3 \
        python3.13 python3.12 python3.11 python3; do
        if command -v "$cand" >/dev/null 2>&1; then
            if "$cand" -c 'import sys, tomllib; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
                PY="$cand"
                break
            fi
        fi
    done
fi

if [ -z "$PY" ]; then
    echo "run.sh: 找不到 Python >= 3.11（需要 tomllib）。请安装后重试，或用 BUDDY_PYTHON 指定路径。" >&2
    exit 1
fi

# 第三方依赖（npm，必需）：agent-browser（CDP 通道）+ agent-desktop（≥5.14.1 AX 通道）。
# 开箱即用：缺失时自动 npm install（launchd 的 PATH 很窄，这里显式找 npm 并把其目录加进 PATH）。
BIN_DIR="$DIR/tools/node_modules/.bin"
if [ ! -x "$BIN_DIR/agent-desktop" ] || [ ! -x "$BIN_DIR/agent-browser" ]; then
    NPM=""
    for cand in npm /opt/homebrew/bin/npm /usr/local/bin/npm \
                "$HOME"/.workbuddy/binaries/node/platforms/*/versions/*/bin/npm; do
        if [ -x "$cand" ]; then NPM="$cand"; break; fi
        if command -v "$cand" >/dev/null 2>&1; then NPM=$(command -v "$cand"); break; fi
    done
    if [ -n "$NPM" ]; then
        echo "[run.sh] 缺少 npm 依赖（agent-browser / agent-desktop），自动安装：$NPM install" >&2
        PATH="$(dirname "$NPM"):$PATH"
        export PATH
        if ! (cd "$DIR/tools" && "$NPM" install --no-audit --no-fund); then
            echo "[run.sh] npm install 失败。请手动运行：cd $DIR/tools && npm install" >&2
            echo "[run.sh] 然后重跑 ./run.sh deps check 查看还缺什么。" >&2
        fi
    else
        echo "[run.sh] 缺少 npm 依赖（agent-browser / agent-desktop），且找不到 npm。" >&2
        echo "[run.sh] 请先安装 Node.js >= 22（brew install node@22），再运行：cd $DIR/tools && npm install" >&2
    fi
fi

exec "$PY" -m buddy_checkin "$@"
