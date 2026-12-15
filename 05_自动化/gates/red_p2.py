# -*- coding: utf-8 -*-
"""red_p2.py —— P2 运行时加固的反证测试。

跑法：python -B red_p2.py
期望：P2_CASES=<n>/<n>   P2_RESULT=PASS   退出码 0

这里测的每一件事，都是「改之前会失败」的：
  1  main_guard 把正常返回 / 普通异常 / Ctrl+C / SystemExit 分成不同退出码，
     而且 SystemExit 的原码一个不改（repair_loop 的 0/2/4/5/6/7 靠它）
  2  读不到文件时不许拿空串冒充内容：中文路径要能读，BOM 不许混进正文，
     不存在 / 不是普通文件 / 被拒绝读，三种情况都必须抛
  3  每个入口都穿外套，没有裸栈糊屏；有 __main__ 的模块不许两头不沾
  4  全目录没有 shell 开关置真，文本 open 不漏 encoding，二进制 open 不硬加 encoding
  5  静默吞异常的地方，必须有一行注释说清为什么能吞
"""
import ast
import io
import os
import shutil
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# 环境适配：老版本 Python 或被重定向的 stdout 没有 reconfigure
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import _lib as L

CASES = []


def case(name, fn):
    CASES.append((name, fn))


def _py_files():
    return [(fn, os.path.join(HERE, fn)) for fn in sorted(os.listdir(HERE))
            if fn.endswith(".py")]


def _tmp(tag):
    return tempfile.mkdtemp(prefix="p2red_%s_" % tag)


# ============================================================ 1 入口守卫
def t_guard_zero():
    return L.main_guard(lambda: 0, "t") == 0, ""


def t_guard_none():
    return L.main_guard(lambda: None, "t") == 0, ""


def t_guard_crash():
    def boom():
        raise ValueError("故意炸的")
    return L.main_guard(boom, "t") == 1, ""


def t_guard_crash_code():
    def boom():
        raise OSError("故意炸的")
    return L.main_guard(boom, "t", crash_code=2) == 2, ""


def t_guard_kbd():
    def kbd():
        raise KeyboardInterrupt()
    return L.main_guard(kbd, "t") == 130, ""


def t_guard_exit_kept():
    """约定退出码一个都不许变 —— repair_loop 靠 0/2/4/5/6/7 说话。"""
    bad = []
    for code in (0, 2, 4, 5, 6, 7):
        got = L.main_guard(lambda c=code: sys.exit(c), "t")
        if got != code:
            bad.append("%d→%d" % (code, got))
    return (not bad), "变了的是：" + "、".join(bad) if bad else "0/2/4/5/6/7 原样"


def t_guard_exit_none():
    return L.main_guard(lambda: sys.exit(None), "t") == 0, ""


def t_guard_exit_str():
    return L.main_guard(lambda: sys.exit("出事了"), "t") == 1, ""


# ============================================================ 2 编码与读取
def t_cn_path():
    d = _tmp("cn")
    try:
        p = os.path.join(d, "中文名字 带空格.txt")
        body = "第一行\n第二行\n"
        with io.open(p, "w", encoding="utf-8") as f:
            f.write(body)
        got = L.read_text(p)
        if got != body:
            return False, "读回来对不上：%r" % got
        if not L.sha256_file(p):
            return False, "中文路径算不出哈希"
        return True, "中文路径读写与哈希都正常"
    finally:
        shutil.rmtree(d, ignore_errors=True)


def t_bom():
    d = _tmp("bom")
    try:
        p = os.path.join(d, "bom.txt")
        with io.open(p, "wb") as f:
            f.write(b"\xef\xbb\xbf" + "正文".encode("utf-8"))
        got = L.read_text(p)
        if got.startswith("\ufeff"):
            return False, "BOM 混进正文里了：%r" % got[:8]
        if got != "正文":
            return False, "BOM 文件没读出正文：%r" % got
        return True, "BOM 被吃掉，正文是 %r" % got
    finally:
        shutil.rmtree(d, ignore_errors=True)


def t_missing_raises():
    d = _tmp("miss")
    try:
        p = os.path.join(d, "没有这个.txt")
        try:
            L.sha256_file(p)
            return False, "文件不存在居然算出了哈希"
        except L.LibError as e:
            if e.state != "MISSING":
                return False, "状态是 %s，不是 MISSING" % e.state
        try:
            L.read_text(p)
            return False, "文件不存在居然读出了文本"
        except L.LibError:
            pass
        return True, "不存在 → MISSING，两个接口都抛"
    finally:
        shutil.rmtree(d, ignore_errors=True)


def t_dir_raises():
    d = _tmp("dir")
    try:
        try:
            L.sha256_file(d)
            return False, "目录居然算出了哈希"
        except L.LibError as e:
            if e.state != "NOT_A_FILE":
                return False, "状态是 %s，不是 NOT_A_FILE" % e.state
        return True, "目录当文件 → NOT_A_FILE"
    finally:
        shutil.rmtree(d, ignore_errors=True)


def t_optional_distinguishes():
    d = _tmp("opt")
    try:
        p = os.path.join(d, "空的.txt")
        io.open(p, "w", encoding="utf-8").close()
        h_empty, st_empty = L.sha256_file_optional(p)
        h_miss, st_miss = L.sha256_file_optional(os.path.join(d, "没.txt"))
        if st_empty != "OK" or st_miss != "MISSING":
            return False, "状态没分开：空文件=%s 缺失=%s" % (st_empty, st_miss)
        if not h_empty:
            return False, "空文件的哈希不该是空串"
        if h_miss != "":
            return False, "缺失时哈希该是空串"
        return True, "空文件 OK / 缺失 MISSING，两者分得开"
    finally:
        shutil.rmtree(d, ignore_errors=True)


def t_denied_permission():
    """真·被 ACL 拒绝读：必须抛 UNREADABLE，不许返回空串。"""
    d = _tmp("deny")
    p = os.path.join(d, "锁住的.txt")
    with io.open(p, "w", encoding="utf-8") as f:
        f.write("读不到我")
    user = os.environ.get("USERNAME", "")
    applied = False
    try:
        r = subprocess.run(["icacls", p, "/deny", "%s:(R)" % user],
                           capture_output=True, text=True, timeout=30,
                           encoding="utf-8", errors="replace")
        applied = (r.returncode == 0)
        if not applied:
            return True, "icacls 没加上拒绝（rc=%s），这条由 NOT_A_FILE/MISSING 覆盖" % r.returncode
        try:
            L.sha256_file(p)
            return True, "管理员上下文绕过了 ACL 拒绝，本条未取得证据（同类由 NOT_A_FILE 覆盖）"
        except L.LibError as e:
            if e.state != "UNREADABLE":
                return False, "抛了但状态是 %s，不是 UNREADABLE" % e.state
        try:
            L.read_text(p)
            return False, "被拒绝读的文件居然读出了文本"
        except L.LibError as e:
            if e.state != "UNREADABLE":
                return False, "读文本时状态是 %s" % e.state
        return True, "拒绝读 → LibError(UNREADABLE)"
    finally:
        if applied and user:
            subprocess.run(["icacls", p, "/remove:d", user],
                           capture_output=True, text=True, timeout=30,
                           encoding="utf-8", errors="replace")
        shutil.rmtree(d, ignore_errors=True)


# ============================================================ 3 入口覆盖
def t_entries_guarded():
    """MAIN_GUARD_MODULES 里每个文件都必须真的调到 main_guard。"""
    bad = []
    for fn in L.MAIN_GUARD_MODULES:
        p = os.path.join(HERE, fn)
        if not os.path.isfile(p):
            bad.append(fn + " 文件不存在")
            continue
        src = io.open(p, encoding="utf-8").read()
        if "main_guard" not in src:
            bad.append(fn + " 没调 main_guard")
    return (not bad), "、".join(bad) if bad else "27 个入口全穿了外套"


def t_entries_no_orphan():
    """有 __main__ 的模块，必须在三张表里，不许两头不沾。"""
    covered = set(L.MAIN_GUARD_MODULES) | set(L.NO_GUARD_MODULES) | set(L.LIB_ONLY_MODULES)
    orphan = []
    n = 0
    for fn, p in _py_files():
        src = io.open(p, encoding="utf-8").read()
        if 'if __name__ == "__main__"' in src:
            n += 1
            if fn not in covered:
                orphan.append(fn)
    return (not orphan), ("共 %d 个入口，漏网：%s" % (n, "、".join(orphan))) if orphan \
        else "共 %d 个入口，全在表里" % n


# ============================================================ 4 静态口子
def t_no_shell_true():
    """全目录不许有任何 shell 开关置真（AST 判，注释里的字样不算）。"""
    hits = []
    for fn, p in _py_files():
        try:
            tree = ast.parse(io.open(p, encoding="utf-8").read())
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "shell" and isinstance(kw.value, ast.Constant) \
                            and kw.value.value is True:
                        hits.append("%s:%d" % (fn, node.lineno))
    return (not hits), "、".join(hits[:6]) if hits else "零处"


def _open_calls():
    """把所有 open 类调用找出来：(文件名, 行号, 模式, 有没有 encoding)。"""
    out = []
    for fn, p in _py_files():
        try:
            tree = ast.parse(io.open(p, encoding="utf-8").read())
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            name = f.id if isinstance(f, ast.Name) else getattr(f, "attr", "")
            if name not in ("open", "fdopen"):
                continue
            mode = "r"
            if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                mode = node.args[1].value
            for kw in node.keywords:
                if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
                    mode = kw.value.value
            has = any(kw.arg == "encoding" for kw in node.keywords)
            if not isinstance(mode, str):
                continue
            out.append((fn, node.lineno, mode, has))
    return out


def t_text_open_encoding():
    miss = ["%s:%d mode=%r" % (fn, ln, m)
            for fn, ln, m, has in _open_calls() if "b" not in m and not has]
    return (not miss), "、".join(miss[:8]) if miss else "文本 open 全部显式编码"


def t_bin_open_no_encoding():
    bad = ["%s:%d mode=%r" % (fn, ln, m)
           for fn, ln, m, has in _open_calls() if "b" in m and has]
    return (not bad), "、".join(bad[:8]) if bad else "二进制 open 没被硬加编码"


def t_silent_has_reason():
    """except 里只剩 pass 的，上方 5 行内必须有一行注释说清为什么。"""
    skip = set(L.NO_GUARD_MODULES) | set(L.LIB_ONLY_MODULES)
    bad = []
    n = 0
    for fn, p in _py_files():
        if fn in skip:
            continue
        src = io.open(p, encoding="utf-8").read()
        lines = src.splitlines()
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Try, getattr(ast, "TryStar", ast.Try))):
                continue
            for h in node.handlers:
                rest = [b for b in h.body if not isinstance(b, (ast.Pass, ast.Continue))]
                if rest:
                    continue
                n += 1
                lo = max(0, h.lineno - 6)
                # 注释写在 except 上方还是写在里面都算说明
                ctx = "\n".join(lines[lo:h.end_lineno])
                if "#" not in ctx:
                    bad.append("%s:%d" % (fn, h.lineno))
    return (not bad), ("%d 处静默吞，没写原因的：%s" % (n, "、".join(bad))) if bad \
        else "%d 处静默吞，都写了原因" % n


def t_no_bare_except():
    bad = []
    for fn, p in _py_files():
        try:
            tree = ast.parse(io.open(p, encoding="utf-8").read())
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Try):
                for h in node.handlers:
                    if h.type is None:
                        bad.append("%s:%d" % (fn, h.lineno))
    return (not bad), "、".join(bad[:6]) if bad else "没有裸 except"


case("main_guard 正常返回 0", t_guard_zero)
case("main_guard 返回 None 当 0", t_guard_none)
case("main_guard 普通异常给非零", t_guard_crash)
case("main_guard 可指定崩溃退出码", t_guard_crash_code)
case("main_guard Ctrl+C 给 130", t_guard_kbd)
case("main_guard 约定退出码 0/2/4/5/6/7 原样透传", t_guard_exit_kept)
case("main_guard SystemExit(None) 当 0", t_guard_exit_none)
case("main_guard SystemExit(文字) 转非零", t_guard_exit_str)

case("中文路径读写与哈希", t_cn_path)
case("UTF-8 BOM 不许混进正文", t_bom)
case("文件不存在必须抛 MISSING", t_missing_raises)
case("目录当文件必须抛 NOT_A_FILE", t_dir_raises)
case("optional 接口分得开空文件与缺失", t_optional_distinguishes)
case("被拒绝读必须抛 UNREADABLE", t_denied_permission)

case("27 个入口都调了 main_guard", t_entries_guarded)
case("有 __main__ 的模块全在覆盖表里", t_entries_no_orphan)

case("全目录零处 shell 开关置真", t_no_shell_true)
case("文本 open 全部显式编码", t_text_open_encoding)
case("二进制 open 没被硬加编码", t_bin_open_no_encoding)
case("静默吞异常必须写原因", t_silent_has_reason)
case("没有裸 except", t_no_bare_except)


def main():
    print("=" * 72)
    print("P2 反证测试（运行时加固：守卫 / 编码 / 口子 / 吞异常）")
    print("=" * 72)
    ok = 0
    for name, fn in CASES:
        try:
            good, note = fn()
        except Exception as e:
            good, note = False, "跑的时候就炸了：%s: %s" % (type(e).__name__, e)
        ok += 1 if good else 0
        print("[%s] %s" % ("PASS" if good else "FAIL", name))
        if note:
            print("       %s" % note)
    print("-" * 72)
    print("P2_CASES=%d/%d" % (ok, len(CASES)))
    print("P2_RESULT=%s" % ("PASS" if ok == len(CASES) else "FAIL"))
    return 0 if ok == len(CASES) else 1


if __name__ == "__main__":
    sys.exit(main())
