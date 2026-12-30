#!/bin/sh
set -eu

# 一键安装 codex_switcher / codex-switcher 全局命令与 macOS LaunchAgent 系统服务
# 用法:
#   ./scripts/install-macos.sh [--port 18765] [--token <访问密码>] [--python <python路径>] [--no-service]
#   ./scripts/install-macos.sh --uninstall

PROJECT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3.14 || command -v python3)}"
PORT=18765
TOKEN="${CODEX_SWITCHER_API_TOKEN:-}"
INSTALL_SERVICE=1
UNINSTALL=0
LABEL="local.codex-switcher"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
BIN_DIR="$HOME/.local/bin"
BREW_BIN="/opt/homebrew/bin"

while [ $# -gt 0 ]; do
  case "$1" in
    --port) PORT="$2"; shift 2 ;;
    --token) TOKEN="$2"; shift 2 ;;
    --python) PYTHON_BIN="$2"; shift 2 ;;
    --no-service) INSTALL_SERVICE=0; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    -h|--help)
      sed -n '3,7p' "$0"
      exit 0
      ;;
    *)
      echo "未知参数: $1" >&2
      exit 1
      ;;
  esac
done

UID_NUM=$(id -u)

if [ "$UNINSTALL" -eq 1 ]; then
  launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
  rm -f "$PLIST" "$BIN_DIR/codex_switcher" "$BIN_DIR/codex-switcher" \
        "$BREW_BIN/codex_switcher" "$BREW_BIN/codex-switcher"
  echo "已卸载全局命令与系统服务 ${LABEL}"
  exit 0
fi

mkdir -p "$BIN_DIR" "$HOME/.codex-switcher"

# 1. 全局命令（codex_switcher 与 codex-switcher）
cat > "$BIN_DIR/codex_switcher" <<EOF
#!/bin/sh
export PYTHONPATH="${PROJECT_DIR}\${PYTHONPATH:+:\$PYTHONPATH}"
exec "${PYTHON_BIN}" -m codex_switcher "\$@"
EOF
chmod 755 "$BIN_DIR/codex_switcher"
ln -sf "$BIN_DIR/codex_switcher" "$BIN_DIR/codex-switcher"
if [ -d "$BREW_BIN" ] && [ -w "$BREW_BIN" ]; then
  ln -sf "$BIN_DIR/codex_switcher" "$BREW_BIN/codex_switcher"
  ln -sf "$BIN_DIR/codex_switcher" "$BREW_BIN/codex-switcher"
fi
echo "已安装全局命令: codex_switcher / codex-switcher -> $BIN_DIR/codex_switcher"

# 2. macOS LaunchAgent 系统服务
if [ "$INSTALL_SERVICE" -eq 1 ]; then
  mkdir -p "$HOME/Library/LaunchAgents"
  TOKEN_XML=""
  if [ -n "$TOKEN" ]; then
    TOKEN_XML="		<key>CODEX_SWITCHER_API_TOKEN</key>
		<string>${TOKEN}</string>"
  fi
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>${LABEL}</string>
	<key>ProgramArguments</key>
	<array>
		<string>${BIN_DIR}/codex_switcher</string>
		<string>serve</string>
		<string>--port</string>
		<string>${PORT}</string>
	</array>
	<key>WorkingDirectory</key>
	<string>${PROJECT_DIR}</string>
	<key>EnvironmentVariables</key>
	<dict>
${TOKEN_XML}
		<key>PATH</key>
		<string>${BIN_DIR}:${HOME}/.npm-global/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
	</dict>
	<key>StandardOutPath</key>
	<string>${HOME}/.codex-switcher/server.log</string>
	<key>StandardErrorPath</key>
	<string>${HOME}/.codex-switcher/server.log</string>
	<key>RunAtLoad</key>
	<true/>
	<key>KeepAlive</key>
	<true/>
</dict>
</plist>
EOF
  chmod 600 "$PLIST"
  plutil -lint "$PLIST" >/dev/null
  pkill -f "codex_switcher serve --port ${PORT}" 2>/dev/null || true
  launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
  launchctl bootstrap "gui/${UID_NUM}" "$PLIST"
  echo "已安装并启动系统服务: ${LABEL} (端口 ${PORT})"
fi
