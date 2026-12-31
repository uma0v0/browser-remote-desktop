#!/usr/bin/env bash
# Linux Mint 用の起動スクリプト
#   ./start.sh                  サーバーを起動する
#   ./start.sh --set-pin        PIN を設定する
#   ./start.sh --autostart-on   ログイン時に自動で起動する
#   ./start.sh --autostart-off  自動起動をやめる
cd "$(dirname "$(readlink -f "$0")")" || exit 1

# ---- 設定（使う行の先頭の # を消す） ----
# export RD_H264=libx264
# export RD_FPS=30
# -----------------------------------------

autostart="${XDG_CONFIG_HOME:-$HOME/.config}/autostart/browser-remote-desktop.desktop"
case "$1" in
    --autostart-on)
        case "$PWD" in
            *[\"\`\$\\%]*) echo "フォルダ名に使えない記号（\" \` \$ \\ %）が入っています。場所を変えてください。"; exit 1 ;;
        esac
        mkdir -p "$(dirname "$autostart")" && cat > "$autostart" <<EOF || exit 1
[Desktop Entry]
Type=Application
Name=ブラウザ用リモートデスクトップ
Exec="$PWD/start.sh"
Terminal=true
X-GNOME-Autostart-enabled=true
EOF
        echo "次のログインから自動で起動します。"
        exit 0 ;;
    --autostart-off)
        rm -f "$autostart"
        echo "自動起動をやめました。"
        exit 0 ;;
esac

if [ ! -x .venv/bin/python ] || ! .venv/bin/python -m pip --version >/dev/null 2>&1; then
    echo "[1/3] Python の専用環境（.venv）を作っています..."
    if ! python3 -m venv .venv; then
        echo
        echo "専用環境を作れませんでした。次を実行してから、もう一度起動してください:"
        echo "  sudo apt install python3-venv"
        exit 1
    fi
fi
command -v parec >/dev/null || echo "※ 音声を使うには sudo apt install pulseaudio-utils を実行してください"

while true; do
    echo "[2/3] ライブラリを確認しています...（初回は 1〜2 分かかります）"
    # 一度入っていれば、ネットにつながっていないときもそのまま起動する
    if ! .venv/bin/python -m pip install -q --disable-pip-version-check -r requirements.txt; then
        echo "ライブラリを入れられませんでした。上のメッセージを確認してください。"
        exit 1
    fi
    .venv/bin/python -m pip install -q --disable-pip-version-check --only-binary=:all: av ||
        echo "※ H.264 用の部品を入れられませんでした。JPEG で動きます。"
    echo "[3/3] サーバーを起動します..."
    .venv/bin/python server.py "$@"
    code=$?
    # 終了コード 3 = ブラウザから再起動が押された
    [ "$code" -eq 3 ] || exit "$code"
done
