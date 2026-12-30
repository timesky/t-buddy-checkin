#!/bin/sh
# 一键安装依赖（新机器开箱即用）：
#   1) 检查 node / npm（缺了给安装指引）
#   2) 在 tools/ 下 npm install（agent-browser + agent-desktop，均为必需依赖）
#   3) 生成 config.toml（若不存在）
#   4) 运行 ./run.sh deps check 验证
# 用法：bash scripts/setup.sh   （在仓库任意目录执行均可）
set -e
DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$DIR"

find_npm() {
    for cand in npm /opt/homebrew/bin/npm /usr/local/bin/npm \
                "$HOME"/.workbuddy/binaries/node/platforms/*/versions/*/bin/npm; do
        if [ -x "$cand" ]; then echo "$cand"; return 0; fi
        if command -v "$cand" >/dev/null 2>&1; then command -v "$cand"; return 0; fi
    done
    return 1
}

NPM=$(find_npm || true)
if [ -z "$NPM" ]; then
    echo "[setup] 找不到 npm。请先安装 Node.js >= 22：" >&2
    echo "        brew install node@22   （或 nvm install 22；WorkBuddy 自带 node 也可）" >&2
    exit 1
fi
NODE_BIN_DIR=$(dirname "$NPM")
PATH="$NODE_BIN_DIR:$PATH"; export PATH
NODE_VER=$("$NODE_BIN_DIR/node" --version 2>/dev/null || true)
echo "[setup] node: $NODE_VER   npm: $NPM"

echo "[setup] 安装 npm 依赖（agent-browser + agent-desktop）..."
(cd "$DIR/tools" && "$NPM" install --no-audit --no-fund)

if [ ! -f "$DIR/config.toml" ]; then
    cp "$DIR/config.example.toml" "$DIR/config.toml"
    echo "[setup] 已生成 config.toml（默认 engine=auto：按 WorkBuddy 版本自动选 CDP / agent-desktop）"
else
    echo "[setup] config.toml 已存在，保持不动"
fi

echo "[setup] 依赖自检："
BUDDY_FREE_MODEL=1 ./run.sh deps check
