#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
macOS 一键取钥 + 喂密钥（微信数据分析大屏配套脚本）

用途
----
解决客户在 Mac 上「能探测到加密库、但取不到密钥、大屏解不开」的问题。
把三件原本分散、且 macOS 后端有实现缺陷的事，收敛成一条向导式闭环：

    环境自检 → 权限处理（ad-hoc 重签，可选）→ lldb dump 进程内存
    → 按 WCDB codec 结构提取逐库密钥 → 每库页 1 HMAC-SHA512 实证校验
    → 写入本工具密钥环 keyring.json → 报告并提示启动大屏

为什么需要独立脚本（而不是直接点界面上的按钮）
------------------------------------------------
现有 keycap.py 的 macOS 后端有两处会「静默取到 0 个密钥」的实现缺陷：

  1) process save-core 用了非法的 --o 选项，较新 lldb 下 dump 直接失败；
  2) _regions_from_core 用 0x464C6147 当 Mach-O magic，而标准 64 位 core
     的 magic 是 0xfeedfacf / 0xcffaedfe，导致段映射解析为空。

本脚本自带修正版 dump 命令与段映射解析（兼容大小端 / 32/64 位 / FAT），
密钥定位与校验仍然复用项目现成的 wcdb_ctx.py，写入复用 keyring.py，
因此与项目主程序完全同构，不引入第二套密钥格式。

安全边界
--------
* 只读目标进程内存（lldb process save-core），不注入、不改写微信进程。
* 唯一有副作用的操作是「ad-hoc 重签微信 App」，且**必须显式 --resign
  或在向导里确认**才会执行；默认绝不改动微信。
* 密钥只写入本机 ~/.wb_analyzer/keyring.json（可用 WX_KEYRING_PATH 覆盖），
  不联网、不上传、不写进 Skill 目录。

用法
----
    # 交互向导（推荐给客户）：自动判断是否需要重签，逐步引导
    python3 scripts/mac_key_setup.py

    # 全自动（Agent / CI 调用）：需要重签时直接执行，不再询问
    python3 scripts/mac_key_setup.py --yes --resign

    # 只复用已有密钥 + 尝试直接 attach（不重签、不改任何东西）
    python3 scripts/mac_key_setup.py --no-resign

    # 指定加密库目录 / 跳过 HMAC 校验（排错用）
    python3 scripts/mac_key_setup.py --db-dir "/path/to/db_storage" --no-verify

注意：本脚本只能在 macOS + 已登录的微信 4.x 上运行；作者无法在客户端
机器实测，遇到问题请把「诊断报告」部分原样贴回，判据是 HMAC 实证而非版本号。
"""

from __future__ import print_function

import argparse
import glob
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time

PY3 = sys.version_info[0] >= 3

# ---------------------------------------------------------------- 输出工具
_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(text, code):
    return "\033[%sm%s\033[0m" % (code, text) if _COLOR else text


def ok(msg):
    print(_c("[ OK ] ", "32") + msg)


def info(msg):
    print(_c("[ .. ] ", "36") + msg)


def warn(msg):
    print(_c("[!!] ", "33") + msg)


def err(msg):
    print(_c("[XX] ", "31") + msg)


def step(n, total, msg):
    print("\n" + _c("=== [%d/%d] %s ===" % (n, total, msg), "1;36"))


def ask(prompt, default="y"):
    try:
        raw = input(_c(prompt, "1;33")).strip().lower()
    except (EOFError, KeyboardInterrupt):
        raw = ""
    return (raw or default).startswith("y")


# ---------------------------------------------------------------- 子进程
def run(cmd, timeout=60):
    """返回 (returncode, stdout_text, stderr_text)，命令不存在时抛异常。"""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out, e = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        out, e = p.communicate()
        return -1, _dec(out), _dec(e) + "\n[timeout]"
    return p.returncode, _dec(out), _dec(e)


def _dec(b):
    if not b:
        return ""
    try:
        return b.decode("utf-8", "ignore")
    except Exception:
        return str(b)


# ---------------------------------------------------------------- 模块定位
def locate_app_dir(explicit=None):
    """定位含 keycap.py / wcdb_ctx.py / keyring.py 的 app 目录。

    候选顺序：显式指定 → 当前脚本的上级常见布局 → 环境变量 → 当前目录。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = []
    if explicit:
        candidates.append(explicit)
    if os.environ.get("WB_APP_DIR"):
        candidates.append(os.environ["WB_APP_DIR"])
    candidates += [
        os.path.join(here, "..", "assets", "app"),   # Skill 包布局
        os.path.join(here, ".."),                    # scripts/ 在 app 下
        here,                                        # 脚本与模块同目录
        os.getcwd(),
    ]
    seen = set()
    for c in candidates:
        c = os.path.abspath(c)
        if c in seen:
            continue
        seen.add(c)
        if all(os.path.isfile(os.path.join(c, m)) for m in
               ("wcdb_ctx.py", "keyring.py")):
            return c
    return None


# ---------------------------------------------------------------- 环境诊断
def diag_environment():
    report = []
    report.append("平台: %s %s" % (sys.platform, os.uname().release
                                   if hasattr(os, "uname") else ""))
    report.append("Python: %s" % sys.version.split()[0])

    # SIP 状态
    sip = "unknown"
    if shutil.which("csrutil"):
        rc, out, e = run(["csrutil", "status"], timeout=15)
        m = re.search(r"(enabled|disabled)", (out + e).lower())
        sip = m.group(1) if m else "unknown"
    report.append("SIP: %s" % sip)

    # lldb
    lldb = shutil.which("lldb")
    report.append("lldb: %s" % (lldb or "缺失（xcode-select --install）"))

    # 微信进程与签名
    pids = wechat_pids()
    report.append("微信进程 PID: %s" % (",".join(map(str, pids)) or "未运行"))
    app = find_wechat_app()
    runtime = None
    if app:
        report.append("微信 App: %s" % app)
        rc, out, e = run(["codesign", "-d", "--verbose=4", app], timeout=20)
        flags = out + e
        runtime = ("runtime" in flags.lower())
        report.append("Hardened Runtime: %s" %
                      ("是（会拒绝 lldb attach）" if runtime else "否或未检测到"))
    else:
        report.append("微信 App: 未在 /Applications 找到")

    return report, {"sip": sip, "lldb": lldb, "pids": pids,
                    "app": app, "runtime": runtime}


def wechat_pids():
    pids = []
    for pat in ("WeChat", "Weixin"):
        rc, out, _ = run(["pgrep", "-x", pat], timeout=10)
        pids += [int(x) for x in out.split() if x.strip().isdigit()]
        rc, out, _ = run(["pgrep", "-fl", pat], timeout=10)
        for line in out.splitlines():
            head = line.strip().split(None, 1)[0] if line.strip() else ""
            if head.isdigit():
                pids.append(int(head))
    return sorted(set(pids))


def find_wechat_app():
    for p in ("/Applications/WeChat.app", "/Applications/Weixin.app",
              os.path.expanduser("~/Applications/WeChat.app")):
        if os.path.isdir(p):
            return p
    return None


# ---------------------------------------------------------------- 加密库定位
def find_db_storage(explicit=None):
    """返回 (db_storage 目录, 账号名)。"""
    if explicit:
        return os.path.abspath(explicit), os.path.basename(
            os.path.dirname(os.path.abspath(explicit))) or "wechat"

    home = os.path.expanduser("~")
    bases = [
        os.path.join(home, "Library", "Containers",
                     "com.tencent.xinWeChat", "Data", "Documents",
                     "xwechat_files"),
        os.path.join(home, "Library", "Containers",
                     "com.tencent.xinWeChat", "Data", "Library",
                     "Application Support", "com.tencent.xinWeChat"),
        os.path.join(home, "Library", "Application Support",
                     "com.tencent.xinWeChat"),
    ]
    found = []
    for base in bases:
        if not os.path.isdir(base):
            continue
        for path in glob.glob(os.path.join(base, "**", "db_storage"),
                              recursive=True):
            if os.path.isdir(path):
                found.append(path)
    if not found:
        return None, None
    # 选 .db 最多的那个（最可能是主账号）
    found.sort(key=lambda p: len(glob.glob(os.path.join(p, "*.db"))),
               reverse=True)
    best = found[0]
    acct = os.path.basename(os.path.dirname(best)) or "wechat"
    return best, acct


def encrypted_dbs(db_dir):
    out = []
    for path in glob.glob(os.path.join(db_dir, "**", "*.db"),
                          recursive=True):
        try:
            with open(path, "rb") as f:
                head = f.read(16)
            if head != b"SQLite format 3\x00":   # 非明文 = 加密库
                out.append(path)
        except OSError:
            continue
    return sorted(out)


# ---------------------------------------------------------------- 权限处理
def ad_hoc_resign(app, yes=False):
    """对微信 App 做 ad-hoc 重签，移除 Hardened Runtime。需 sudo。"""
    if not app or not os.path.isdir(app):
        err("找不到微信 App，无法重签。")
        return False
    warn("即将对微信做 ad-hoc 重签，这是本脚本唯一的写操作：")
    print("     sudo codesign --force --deep --sign - %s" % app)
    print("  影响：微信自动更新后签名可能还原（需重跑本脚本）；")
    print("         个别 TCC 权限（截图/公众号）可能需重新授权。")
    if not yes and not ask("确认执行重签？[y/N] ", default="n"):
        info("已跳过重签。")
        return False

    # 优先 sudo -n（免密），失败再提示用户输入密码
    attempts = [
        ["sudo", "-n", "codesign", "--force", "--deep", "--sign", "-", app],
        ["sudo", "codesign", "--force", "--deep", "--sign", "-", app],
    ]
    for cmd in attempts:
        info("执行: %s" % " ".join(cmd[:2]) + " codesign ...")
        rc, out, e = run(cmd, timeout=300)
        if rc == 0:
            ok("重签成功。")
            return True
        warn("重签未成功（rc=%s）: %s" % (rc, (e or out).strip()[-200:]))
        if "-n" in cmd:
            info("将尝试交互式 sudo（可能提示输入密码）…")
    err("重签失败。可改用 --no-resign 并手动关闭 SIP，或检查 sudo 权限。")
    return False


# ---------------------------------------------------------------- lldb dump
def lldb_dump_core(pid, dest):
    """用 lldb 附加进程并 dump 内存为 core 文件，返回是否成功。

    兼容不同 lldb 版本的 save-core 语法；不使用项目旧实现里非法的 --o 选项。
    """
    variants = [
        ["process", "save-core", "--force", dest],
        ["process", "save-core", dest],
        ["process", "save-core", "-s", "mach-o", dest],
    ]
    for extra in variants:
        if os.path.exists(dest):
            try:
                os.remove(dest)
            except OSError:
                pass
        cmd = ["lldb", "-p", str(pid)]
        for e in extra:
            cmd += ["-o", e]
        cmd += ["-o", "detach", "-o", "quit"]
        info("lldb dump 尝试: %s" % " ".join(extra))
        rc, out, e = run(cmd, timeout=600)
        if os.path.exists(dest) and os.path.getsize(dest) > 0:
            ok("core 已生成: %.1f MB" % (os.path.getsize(dest) / 1048576.0))
            return True
        tail = (e or out).strip()[-200:]
        if tail:
            warn("dump 失败: %s" % tail)
        if "not allowed" in (e + out).lower() or "denied" in (e + out).lower():
            break   # 权限被拒，换语法无意义
    return False


# ---------------------------------------------------------------- core 解析（修正版）
# Mach-O / FAT 的合法 magic。旧实现只认 0x464C6147，会漏掉绝大多数真实 core。
_MAGICS = {
    0xFEEDFACF: "<",  # MH_MAGIC_64  (小端读到的值)
    0xCFFAEDFE: ">",  # MH_CIGAM_64
    0xFEEDFACE: "<",  # MH_MAGIC 32
    0xCEFAEDFE: ">",  # MH_CIGAM 32
    0x464C6147: "<",  # 旧实现兼容（'GLaF'）
}
_FAT_MAGICS = {0xCAFEBABE, 0xBEBAFECA, 0xCAFEBABF, 0xBFBAFECA}


def regions_from_core(path):
    """解析 Mach-O core 的段映射，返回 [(vaddr, file_off, size)]。

    修正点：
      * 兼容 MH_MAGIC_64 / CIGAM / 32 位 / FAT；
      * 按 magic 推断字节序，而不是写死小端；
      * LC_SEGMENT(0x1) 与 LC_SEGMENT_64(0x19) 都支持。
    """
    regions = []
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return regions
    if len(data) < 32:
        return regions

    magic = struct.unpack_from("<I", data, 0)[0]
    endian = _MAGICS.get(magic)
    if endian is None and magic in _FAT_MAGICS:
        # FAT：遍历每个 architecture 的 offset/size，取第一个 Mach-O
        nfat = struct.unpack_from(">I", data, 4)[0]
        fat_endian = ">" if magic in (0xCAFEBABE, 0xCAFEBABF) else "<"
        for i in range(min(nfat, 32)):
            off = 8 + i * 20
            if off + 20 > len(data):
                break
            sub_off = struct.unpack_from(fat_endian + "I", data, off + 8)[0]
            sub_sz = struct.unpack_from(fat_endian + "I", data, off + 12)[0]
            sub = _parse_macho(data[sub_off:sub_off + sub_sz])
            if sub:
                return sub
        return regions
    if endian is None:
        warn("未知 core magic: 0x%08X" % magic)
        return regions
    return _parse_macho(data, endian)


def _parse_macho(data, endian="<"):
    regions = []
    try:
        if len(data) < 32:
            return regions
        ncmds = struct.unpack_from(endian + "I", data, 16)[0]
        off = 32
        for _ in range(min(ncmds, 2000)):
            if off + 8 > len(data):
                break
            cmd, cmdsize = struct.unpack_from(endian + "II", data, off)
            if cmdsize < 8 or off + cmdsize > len(data):
                break
            if cmd == 0x19:                      # LC_SEGMENT_64
                # segment_command_64.nsects 是 uint32 @ +64（不是 uint64）
                nsects = struct.unpack_from(endian + "I", data, off + 64)[0]
                soff = off + 72
                for i in range(min(nsects, 1000)):
                    s = soff + i * 80
                    if s + 80 > len(data):
                        break
                    # section_64: addr/size 是 uint64 @ +32/+40，offset 是 uint32 @ +48
                    addr = struct.unpack_from(endian + "Q", data, s + 32)[0]
                    size = struct.unpack_from(endian + "Q", data, s + 40)[0]
                    foff = struct.unpack_from(endian + "I", data, s + 48)[0]
                    if size and size < (1 << 31):
                        regions.append((addr, foff, size))
            elif cmd == 0x1:                     # LC_SEGMENT (32-bit)
                # segment_command.nsects 是 uint32 @ +48
                nsects = struct.unpack_from(endian + "I", data, off + 48)[0]
                soff = off + 56
                for i in range(min(nsects, 1000)):
                    s = soff + i * 68
                    if s + 68 > len(data):
                        break
                    # section: addr/size/offset 均为 uint32 @ +32/+36/+40
                    addr = struct.unpack_from(endian + "I", data, s + 32)[0]
                    size = struct.unpack_from(endian + "I", data, s + 36)[0]
                    foff = struct.unpack_from(endian + "I", data, s + 40)[0]
                    if size and size < (1 << 31):
                        regions.append((addr, foff, size))
            off += cmdsize
    except Exception as e:
        warn("core 段解析异常: %s" % e)
    return regions


# ---------------------------------------------------------------- 提取密钥
def extract_keys_from_core(blob, regions, page1_map, wcdb_ctx, progress=None):
    """复用 wcdb_ctx 的 codec 解析 + 高熵兜底，返回 {salt_hex: key_hex}。"""
    def read(addr, size):
        for base, foff, size_ in regions:
            if base <= addr < base + size_:
                s = foff + (addr - base)
                return blob[s:s + size]
        return b""

    keys = {}
    t0 = time.time()
    try:
        addrs = wcdb_ctx.scan_pattern(read, [(b, s) for b, _, s in regions])
        if progress:
            progress("codec 上下文候选 %d 处" % len(addrs))
        for a in addrs:
            if time.time() - t0 > 120:
                break
            for salt_hex, key_hex in wcdb_ctx.parse_codec_context(
                    read, a, page1_map):
                keys[salt_hex] = key_hex
        if keys:
            return keys
    except Exception as e:
        if progress:
            progress("codec 解析异常: %s" % e)

    # 兜底：高熵候选 + 页 1 HMAC 实证
    need = len(page1_map or {})
    try:
        for cand in wcdb_ctx.scan_entropy_candidates(
                read, [(b, s) for b, _, s in regions],
                budget_sec=120, max_candidates=6000, progress=progress):
            for salt_hex, page1 in page1_map.items():
                try:
                    if wcdb_ctx.verify_key(cand, page1):
                        keys.setdefault(salt_hex, cand.hex())
                        break
                except Exception:
                    continue
            if need and len(keys) >= need:
                break
    except Exception as e:
        if progress:
            progress("高熵扫描异常: %s" % e)
    return keys


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser(
        description="macOS 一键取钥 + 喂密钥（微信数据分析大屏）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="判据是每库页 1 的 HMAC-SHA512 实证，不是微信版本号。")
    ap.add_argument("--yes", action="store_true", help="全自动，不再询问确认")
    ap.add_argument("--resign", action="store_true",
                    help="允许 ad-hoc 重签微信（移除 Hardened Runtime）")
    ap.add_argument("--no-resign", action="store_true",
                    help="绝不重签；只复用已有密钥并尝试直接 attach")
    ap.add_argument("--db-dir", default=None, help="指定 db_storage 目录")
    ap.add_argument("--app-dir", default=None,
                    help="指定含 keyring.py / wcdb_ctx.py 的 app 目录")
    ap.add_argument("--no-verify", action="store_true",
                    help="跳过写入前的 HMAC 复核（排错用，不推荐）")
    ap.add_argument("--report-only", action="store_true",
                    help="只输出环境诊断报告，不取钥")
    args = ap.parse_args()

    print(_c("macOS 一键取钥 + 喂密钥 · 微信数据分析大屏", "1;36"))
    print("-" * 46)

    if not sys.platform.startswith("darwin"):
        err("本脚本只能在 macOS 上运行（当前平台: %s）。" % sys.platform)
        err("Windows 请用界面上的「从微信进程提取」按钮。")
        return 2

    # 1) 环境
    step(1, 5, "环境自检")
    report, env = diag_environment()
    for line in report:
        print("    " + line)
    if args.report_only:
        return 0
    if not env["lldb"]:
        err("缺少 lldb，请先执行: xcode-select --install")
        return 3
    if not env["pids"]:
        err("未找到微信进程。请打开微信并登录，且保持运行，然后重跑本脚本。")
        return 4

    # 2) 模块
    step(2, 5, "定位项目模块")
    app_dir = locate_app_dir(args.app_dir)
    if not app_dir:
        err("找不到 wcdb_ctx.py / keyring.py。请用 --app-dir 指定 app 目录。")
        return 5
    ok("app 目录: %s" % app_dir)
    if app_dir not in sys.path:
        sys.path.insert(0, app_dir)
    try:
        import wcdb_ctx
        import keyring as kr
    except Exception as e:
        err("导入项目模块失败: %s" % e)
        return 6

    # 3) 加密库
    step(3, 5, "定位加密库")
    db_dir, account = find_db_storage(args.db_dir)
    if not db_dir:
        err("找不到 db_storage。请用 --db-dir 指定。")
        return 7
    dbs = encrypted_dbs(db_dir)
    if not dbs:
        err("在 %s 下没有找到加密库（或库已是明文）。" % db_dir)
        return 8
    ok("账号: %s；加密库 %d 个: %s" %
       (account, len(dbs), ", ".join(os.path.basename(x) for x in dbs[:6])))

    # 复用已验证密钥：只要 keyring 已覆盖全部库，就不必再 dump 内存
    known = kr.keys_for("wechat", account)
    page1_map = {}
    for path in dbs:
        try:
            with open(path, "rb") as f:
                p1 = f.read(wcdb_ctx.PAGE_SIZE)
            if len(p1) == wcdb_ctx.PAGE_SIZE:
                page1_map[p1[:wcdb_ctx.SALT_BYTES].hex()] = p1
        except OSError:
            continue
    missing = [s for s in page1_map if s not in known]
    if not missing:
        ok("密钥环已覆盖全部 %d 个库，无需从内存提取。" % len(page1_map))
        return 0

    # 4) 权限 + dump + 提取
    step(4, 5, "权限处理与内存取钥")
    if env["runtime"] and env["sip"] != "disabled":
        warn("微信带 Hardened Runtime 且 SIP 开启，lldb attach 会被拒绝。")
        if args.resign or (not args.no_resign and
                           (args.yes or ask("是否 ad-hoc 重签微信并继续？[y/N] ",
                                            default="n"))):
            if not ad_hoc_resign(env["app"], yes=args.yes):
                warn("未重签，继续尝试直接 dump（可能失败）。")
            else:
                warn("重签完成。请退出微信并重新打开、登录，"
                     "使新签名生效后按回车继续…")
                try:
                    input()
                except (EOFError, KeyboardInterrupt):
                    pass
                env["pids"] = wechat_pids()
        else:
            warn("已跳过重签。若随后 dump 失败，请加 --resign 重跑。")
    else:
        info("权限看起来允许 attach（SIP=%s, Runtime=%s），直接 dump。" %
             (env["sip"], env["runtime"]))

    keys = {}
    dump_path = os.path.join(tempfile.gettempdir(),
                             "wb_mac_core_%d" % os.getpid())
    try:
        for pid in env["pids"]:
            info("尝试附加 pid %d …" % pid)
            if not lldb_dump_core(pid, dump_path):
                continue
            regions = regions_from_core(dump_path)
            info("core 段映射 %d 个" % len(regions))
            if not regions:
                warn("core 解析为空——可能 magic 非标准，请把本报告贴回作者。")
                continue
            with open(dump_path, "rb") as f:
                blob = f.read()
            keys = extract_keys_from_core(
                blob, regions, page1_map, wcdb_ctx,
                progress=lambda m: info("   " + m))
            if keys and len(keys) >= len(missing):
                break
    finally:
        if os.path.exists(dump_path):
            try:
                os.remove(dump_path)
            except OSError:
                pass

    if not keys:
        err("未能从内存提取到任何密钥。请把上面的诊断报告原样贴回作者。")
        err("常见原因：微信未登录 / 未重签 / SIP 开启 / core magic 非标准。")
        return 9
    ok("提取到 %d 个库密钥（共需 %d）" % (len(keys), len(page1_map)))

    # 5) 实证校验 + 写库
    step(5, 5, "实证校验并写入密钥环")
    verified = {}
    for salt_hex, key_hex in keys.items():
        kb = _hex_bytes(key_hex)
        page1 = page1_map.get(salt_hex)
        if not kb:
            continue
        if args.no_verify or (page1 and _safe_verify(wcdb_ctx, kb, page1)):
            verified[salt_hex] = key_hex
        else:
            warn("HMAC 未通过，丢弃: salt=%s…" % salt_hex[:12])
    if not verified:
        err("没有任何密钥通过 HMAC 实证，未写入密钥环。")
        return 10

    n = kr.remember_many("wechat", account, verified,
                         source="mac-key-setup",
                         hint="lldb+core (mac_key_setup.py)")
    if n <= 0:
        err("写入 keyring 失败，请检查 WX_KEYRING_PATH 是否可写。")
        return 11
    ok("已写入 %d 条逐库密钥到密钥环。" % n)
    print("\n" + _c("完成。", "1;32"))
    print("  现在运行启动器打开大屏：")
    print("     assets/app/启动大屏-Mac-Linux.command")
    print("  若提示仍要密钥，点「⚡ 一键探测 + 解密 + 加载」，"
          "它会直接复用刚写入的密钥环。")
    return 0


def _hex_bytes(s):
    try:
        return bytes.fromhex(s.strip()) if PY3 else bytes(bytearray.fromhex(s))
    except Exception:
        return None


def _safe_verify(wcdb_ctx, key_bytes, page1):
    try:
        return bool(wcdb_ctx.verify_key(key_bytes, page1))
    except Exception:
        return False


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已中断。")
        sys.exit(130)
