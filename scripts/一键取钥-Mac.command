#!/bin/bash
# macOS 一键取钥 + 喂密钥（双击即可运行）
# 微信数据分析大屏配套脚本 —— 云帆-H1088880
#
# 用法：把这个文件放到 Scripts 目录，双击运行；或在终端里执行
#       bash "一键取钥-Mac.command"
# 首次运行可能需要：chmod +x "一键取钥-Mac.command"

cd "$(dirname "$0")" || exit 1

echo "=============================================="
echo " macOS 一键取钥 + 喂密钥 · 微信数据分析大屏"
echo "=============================================="
echo ""

# 1) 找 Python3
PY="$(command -v python3 || command -v python)"
if [ -z "$PY" ]; then
  echo "[XX] 未找到 Python3。请先安装："
  echo "     https://www.python.org/downloads/  或  brew install python"
  echo "按回车键关闭…"; read -r; exit 1
fi

# 2) 找脚本（与本启动器同目录）
HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/mac_key_setup.py"
if [ ! -f "$SCRIPT" ]; then
  echo "[XX] 找不到 mac_key_setup.py，请确认它与本文件在同一目录。"
  echo "按回车键关闭…"; read -r; exit 1
fi

# 3) 依赖：wcdb_ctx 用到 pycryptodome（HMAC 校验走标准库，AES 解密才需要）
"$PY" -c "import Crypto" 2>/dev/null || {
  echo "[..] 正在安装依赖 pycryptodome（仅首次）…"
  "$PY" -m pip install --user pycryptodome
}

# 4) 运行向导
"$PY" "$SCRIPT" "$@"
RC=$?

echo ""
if [ $RC -eq 0 ]; then
  echo "取钥与写入完成。接下来运行启动器打开大屏："
  echo "   bash assets/app/启动大屏-Mac-Linux.command"
else
  echo "未完成（退出码 $RC）。请把上面的诊断输出原样贴回作者。"
  echo "判据是每库页 1 的 HMAC 实证，不是微信版本号。"
fi
echo "按回车键关闭…"; read -r
exit $RC
