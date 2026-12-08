#!/bin/bash
# macOS 一键取钥 + 喂密钥（双击即可运行）
# 微信数据分析大屏配套脚本 —— 云帆-H1088880
#
# 用法：双击运行；或在仓库根目录执行 bash scripts/一键取钥-Mac.command
# 首次运行可能需要：chmod +x scripts/一键取钥-Mac.command

# 关键：只用一次解析，取脚本自身所在目录的绝对路径。
# 不能在 cd 之后再对 $0 做 dirname —— $0 是调用时传入的相对路径、不随 cd 更新，
# 会二次拼出 scripts/scripts（客户实测踩坑：cd 成功后再 cd scripts 失败）。
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)" || exit 1
cd "$HERE" || exit 1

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

# 2) 找脚本（与本启动器同目录，绝对路径）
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
  REPO_ROOT="$(cd "$HERE/.." && pwd)"
  echo "   bash \"$REPO_ROOT/assets/app/启动大屏-Mac-Linux.command\""
else
  echo "未完成（退出码 $RC）。请把上面的诊断输出原样贴回作者。"
  echo "判据是每库页 1 的 HMAC 实证，不是微信版本号。"
fi
echo "按回车键关闭…"; read -r
exit $RC
