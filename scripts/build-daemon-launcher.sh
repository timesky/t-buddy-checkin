#!/bin/sh
# 编译 daemon 启动器（TCC 授权绑定的稳定身份，见 launcher/daemon_launcher.c）。
# 重编会改变 cdhash，导致系统设置里的辅助功能/屏幕录制授权失效，需重新添加。
set -e
DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
mkdir -p "$DIR/bin"
clang -O2 -Wall -Wextra -o "$DIR/bin/buddy-checkin-daemon" "$DIR/launcher/daemon_launcher.c"
# 显式 ad-hoc 签名，避免链接器自动签名差异
codesign --force --sign - "$DIR/bin/buddy-checkin-daemon" >/dev/null 2>&1 || true
echo "built: $DIR/bin/buddy-checkin-daemon"
codesign -dv "$DIR/bin/buddy-checkin-daemon" 2>&1 | grep -E "Identifier|CDHash" || true
