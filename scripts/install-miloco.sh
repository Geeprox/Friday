#!/bin/sh
# 只执行摘要匹配的同一份文件，成功后接入本机升级维护。
set -eu
if [ "$#" -lt 1 ] || [ ! -f "$1" ]; then
    echo '用法：install-miloco.sh 官方安装脚本 [安装参数…]' >&2
    exit 2
fi
source_file=$1
shift
root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
installer=$(mktemp "${TMPDIR:-/tmp}/friday-miloco-install.XXXXXXXX")
trap 'rm -f -- "$installer"' EXIT
trap 'exit 1' HUP INT TERM
cp -- "$source_file" "$installer"
python3 "$root/scripts/setup-dependencies.py" verify-installer --installer "$installer" >/dev/null
bash "$installer" "$@"
for option in "$@"; do
    case "$option" in
        --help|-h) exit 0 ;;
        --uninstall)
            python3 "$root/integrations/miloco_recovery/lifecycle.py" disable
            exit 0 ;;
    esac
done
python3 "$root/integrations/miloco_recovery/lifecycle.py" enable
