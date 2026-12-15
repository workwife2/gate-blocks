# -*- coding: utf-8 -*-
"""integrity.py —— 闸门代码签名清单 + 外锚（2026-12-10）

为什么要有这一层：
  闸门拦的是"做事的人"。可如果做事的人能顺手改闸门本身，闸门就白设了。
  所以每个闸门脚本先算哈希登记进清单；workflow 每次启动先核清单，
  对不上就一个字都不跑。改闸门代码必须重新签（sign），不许自动放宽。

外锚：
  清单本身的哈希，额外写一份到**项目根之外**的锚点文件。
  这样"改闸门→重签→清单也变了"这种情况在外锚那里会露馅。

诚实边界（不许含糊）：
  Windows 单账号下，执行方理论上仍能改闸门、重签、改外锚。
  这一层做到的是「程序层校验 + 留痕」，不是物理隔离。
  真正的物理隔离要独立执行账号 + 目录 ACL 拒写，本机未建立，标记为未完成。
"""
import sys
sys.dont_write_bytecode = True
import hashlib
import json
import os
import datetime as dt

import anchor_store as AS

HERE = os.path.dirname(os.path.abspath(__file__))
MANIFEST = os.path.join(HERE, "integrity_manifest.json")

# 项目根之外的外锚目录：不在 gates 下，也不在 delivery/staging/_results 下
ANCHOR_DIR = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", "_工作流外锚"))
ANCHOR = os.path.join(ANCHOR_DIR, "integrity_anchor.json")


def set_anchor(path):
    """副本目录（层级与原件不同）用 --anchor 指向真实外锚；不指定时按相对路径算。"""
    global ANCHOR, ANCHOR_DIR
    ANCHOR = os.path.abspath(path)
    ANCHOR_DIR = os.path.dirname(ANCHOR)


# 受签的闸门与控制器（顺序固定，便于人眼比对）
GATE_FILES_EXPLICIT = [
    "workflow.py", "runner.py", "stack.py", "fixloop.py", "attack_suite.py",
    "preflight.py", "task_types.py", "integrity.py",
    "g1_start.py", "g2_repo.py", "g3a_commit.py", "g3b_ref.py",
    "g4_current.py", "g5_flow.py", "g6_handoff.py", "g7_data.py",
    "_lib.py",
    "agent_adapter.py", "repair_loop.py", "run_repair.cmd",
    "issue.py", "ledger_chain.py", "anchor_store.py",
]

# 2026-12-11 查出的漏洞：硬编码名单漏了 issue.py（发证器）和 ledger_chain.py（台账链），
# 改这两个文件，integrity 照样 PASS —— 谁能改发证器，谁就能自己签一张 PASS 的开工凭证。
# 改成「显式名单 + 目录扫描」：gates 下所有 .py / .cmd 一律受签，新加文件不用记得登记。
# 2026-12-11 查出的漏洞：硬编码名单漏了 issue.py（发证器）和 ledger_chain.py（台账链），
# 改这两个文件 integrity 照样 PASS —— 谁能改发证器，谁就能自己签一张 PASS 的开工凭证。
# 第二轮又查出三处：
#   只扫 .py/.cmd → 换成 .pyw/.bat/.ps1 启动器、或改 agent_config.json，哈希一点不变；
#   软链/junction 能把受签文件指到别处，盘上算的是被指向的副本；
#   深度没管、名字没归大小写，深一点的脚本改了就漏。
# 现在：显式名单 + 全深度扫描，realpath + normcase 归一，遇到看不懂的东西一律拒签（不看漏）。
SCAN_EXT = (".py", ".pyw", ".cmd", ".bat", ".ps1")
SCAN_NAMES = ("agent_config.json",)
# 2026-12-12：__pycache__ 从"跳过"名单里拿掉。原来整目录跳过，里面的 .pyc
# 从来不进拒绝清单 —— 而 pyc 能顶替同名模块被 import，等于留了一条绕过签名的路。
SCAN_SKIP_DIRS = {"_results", ".git", ".venv", "node_modules"}
EXEC_EXT = (".exe", ".dll", ".com", ".scr", ".vbs", ".js", ".jar", ".msi", ".lnk", ".pif")
PYC_EXT = (".pyc", ".pyo")
_REPARSE = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT


def _is_link(p):
    """软链 / junction / 任何重解析点：受签文件不许被指向别处。

    读不出来的时候一律当「是链接」。受签面宁可错拒，不可放行：
    把读不到判成「不是链接」，等于给一个指到别处的文件发了签名。
    """
    try:
        if os.path.islink(p):
            return True
    except OSError as e:
        print("LINK_CHECK_FAILED=%s 原因=%s（判成链接，拒绝签发）" % (p, e))
        return True
    try:
        return bool(getattr(os.lstat(p), "st_file_attributes", 0) & _REPARSE)
    except OSError as e:
        print("LINK_CHECK_FAILED=%s 原因=%s（判成链接，拒绝签发）" % (p, e))
        return True


def _rel_of(base, p):
    """受签键：相对 gates 目录、正斜杠。先 realpath 归一，软链和 .. 都拆平。"""
    real = os.path.realpath(os.path.abspath(p))
    try:
        return os.path.relpath(real, os.path.realpath(os.path.abspath(base))).replace("\\", "/")
    except ValueError:
        return os.path.abspath(p).replace("\\", "/")


def purge_cache():
    """清掉闸门目录里的 __pycache__，返回清掉的 pyc 个数。

    缓存是跑 python 时自动生成的，不是源码；但 pyc 不在受签名单里、又能顶替同名
    模块被 import，所以只有两条路：从源头不生成（sys.dont_write_bytecode），
    或者签之前显式清掉。这里给显式清的口子，删了多少个都打印出来，不静默。
    """
    n = 0
    for base, dirs, _files in os.walk(HERE):
        if "__pycache__" not in dirs:
            continue
        p = os.path.join(base, "__pycache__")
        for f in os.listdir(p):
            try:
                os.remove(os.path.join(p, f))
                n += 1
            except OSError as e:
                # 临时清理：删不掉可以继续，但路径和原因必须留下
                print("PYC_REMOVE_FAILED=%s 原因=%s"
                      % (os.path.join(p, f), e))
        try:
            os.rmdir(p)
        except OSError as e:
            # 临时清理：目录删不掉可以继续，但路径和原因必须留下
            print("PYC_RMDIR_FAILED=%s 原因=%s" % (p, e))
    return n


def scan():
    """扫 gates 目录，返回 (受签名单, 拒绝清单)。

    拒绝清单每条是 (相对路径, 为什么拒)。有拒绝项时 compute/check 一律 FAIL ——
    「这个怪东西我看不懂，先跳过」正是签名层最不能有的态度。
    """
    names, rejected, seen = [], [], {}
    for n in GATE_FILES_EXPLICIT:
        p = os.path.join(HERE, n)
        if not os.path.exists(p):
            rejected.append((n, "显式名单里的文件不在"))
            continue
        if _is_link(p):
            rejected.append((n, "是软链/junction，受签文件不许被指向别处"))
            continue
        key = _rel_of(HERE, p)
        fold = os.path.normcase(key)
        if fold in seen and seen[fold] != key:
            rejected.append((key, "与 %s 只有大小写不同，受签键必须唯一" % seen[fold]))
            continue
        seen[fold] = key
        names.append(key)

    for base, dirs, files in os.walk(HERE):
        keep = []
        for dname in dirs:
            dpath = os.path.join(base, dname)
            if dname in SCAN_SKIP_DIRS:
                continue
            if _is_link(dpath):
                rejected.append((_rel_of(HERE, dpath) + "/", "子目录是软链/junction，拒扫也拒签"))
                continue
            keep.append(dname)
        dirs[:] = keep
        for n in sorted(files):
            p = os.path.join(base, n)
            rel = _rel_of(HERE, p)
            ext = os.path.splitext(n)[1].lower()
            if ext in EXEC_EXT:
                rejected.append((rel, "闸门目录里出现可执行文件，不认也不签"))
                continue
            if ext in PYC_EXT:
                # 2026-12-12：原来只在子目录里拒，根目录下的 .pyc/.pyo 直接 continue ——
                # 等于「看不懂的先不算」。根目录的 pyc 一样能顶替同名模块被 import，
                # 一律拒签，不给静默通道。
                rejected.append((rel, "%s 出现在闸门目录里，不信任（清了缓存再签）"
                                 % ext.lstrip(".")))
                continue
            if _is_link(p):
                rejected.append((rel, "是软链/junction，受签文件不许被指向别处"))
                continue
            if ext not in SCAN_EXT and n not in SCAN_NAMES:
                continue
            fold = os.path.normcase(rel)
            if fold in seen:
                if seen[fold] != rel:
                    rejected.append((rel, "与 %s 只有大小写不同，受签键必须唯一" % seen[fold]))
                continue
            seen[fold] = rel
            names.append(rel)
    return names, rejected


def gate_files():
    """本次受签的全部文件（相对路径）。拒签项不进来，由 compute 报出来。"""
    return scan()[0]


def scan_problems():
    """盘上不该出现的东西（软链 / 可执行 / 深层 pyc / 同名不同大小写）。"""
    return scan()[1]


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def compute():
    """算当前盘上每个受签文件的哈希。返回 (哈希, 问题列表)。

    问题不只有「文件不在了」，还包括「盘上多出不该有的东西」（软链、可执行、
    源码目录里的 .pyc、同名不同大小写）。调用方拿到问题必须停，不许跳过。
    """
    names, rejected = scan()
    out, problems = {}, []
    for n in names:
        p = os.path.join(HERE, n.replace("/", os.sep))
        if os.path.isfile(p):
            out[n] = sha256_file(p)
        else:
            problems.append("受签文件不在了：%s" % n)
    for rel, why in rejected:
        problems.append("拒签 %s：%s" % (rel, why))
    return out, problems


def _json_load(p, default=None):
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _json_save(p, obj):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


VERIFY_OUT = os.path.join(HERE, "_results", "verify")


def reseal_pins():
    """签名时把每个 run 的迁移凭证整份哈希算出来，交给外锚一起签。

    只登记盘上真有这份凭证文件的 run；没有凭证的 run 一条都不写，不受影响。
    """
    pins = {}
    if not os.path.isdir(VERIFY_OUT):
        return pins
    for name in sorted(os.listdir(VERIFY_OUT)):
        p = os.path.join(VERIFY_OUT, name, "legacy_reseal_v1.json")
        if os.path.isfile(p) and not _is_link(p):
            pins[name] = {"path": p, "sha256": sha256_file(p), "at": _now()}
    return pins


def manifest_sha(man=None):
    man = man if man is not None else _json_load(MANIFEST, {})
    body = {k: v for k, v in man.items() if k not in ("sha",)}
    return hashlib.sha256(
        json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def sign(by="", reason="", purge=False):
    """重新签：把当前盘上闸门代码的哈希登记进清单，并刷新外锚。"""
    if purge:
        print("PURGE_CACHE=%d —— 已清掉闸门目录里的 __pycache__（缓存可再生，不是源码）"
              % purge_cache())
    hashes, problems = compute()
    if problems:
        return None, ("签不了，盘上有问题（有问题还签，等于把问题签成合格）：%s"
                      % "；".join(problems[:6]))
    man = {"spec": "integrity-manifest/1", "at": _now(), "by": by, "reason": reason,
           "gates_dir": HERE, "files": hashes}
    man["sha"] = manifest_sha(man)
    _json_save(MANIFEST, man)
    # 外锚：清单哈希 + 各台账链头合并记在项目根之外的一份锚里（anchor_store）。
    # 以前清单锚和台账锚分开，谁也不能一次核完；合并后一次读就能核清单、文件数和链头，
    # generation 只增不减，倒退就是被整份换过。
    try:
        pins = reseal_pins()
        gen = AS.set_manifest(man["sha"], len(hashes), path=ANCHOR,
                              extra={"legacy_reseal": pins})
        anchor_msg = "合并外锚已写：%s（generation=%d，迁移凭证已冻 %d 份）" % (
            ANCHOR, gen, len(pins))
    except Exception as e:
        try:
            _json_save(ANCHOR, {"spec": "integrity-anchor/1", "at": _now(),
                                "manifest_sha": man["sha"], "files": len(hashes),
                                "note": "降级：合并锚写不进去（%s）" % e})
            anchor_msg = ("合并外锚写失败（%s），只写进了清单哈希 —— 这一层降级为"
                          "「有清单哈希、没有台账链头」" % e)
        except Exception as e2:
            anchor_msg = ("外锚写不进去（%s / %s）—— 这一层降级为"
                          "「只有清单、没有外锚」" % (e, e2))
    return man["sha"], "已签 %d 个文件，清单哈希 %s；%s" % (len(hashes), man["sha"][:16], anchor_msg)


def check(strict_anchor=True):
    """核清单。返回 (ok, msgs)。ok=False 时调用方必须停下。"""
    msgs = []
    man = _json_load(MANIFEST, None)
    if not man:
        return False, ["没有签名清单（integrity_manifest.json）—— 闸门代码未签，不许往下跑。先 python integrity.py sign"]
    if man.get("sha") != manifest_sha(man):
        return False, ["签名清单本身被改过（清单里的 sha 对不上内容）"]

    now, problems = compute()
    if problems:
        msgs.extend(problems)
    was = man.get("files") or {}
    for n in sorted(was):
        if n not in now:
            continue
        if was[n] != now[n]:
            msgs.append("闸门代码被改过：%s（%s → %s）" % (n, was[n][:12], now[n][:12]))
    for n in sorted(now):
        if n not in was:
            msgs.append("多出未签的文件：%s" % n)
    if msgs:
        msgs.append("改了闸门代码必须重新签：python integrity.py sign --by <谁> --reason <为什么>")

    # 外锚
    anchor = _json_load(ANCHOR, None)
    if anchor is None:
        msg = "外锚不在：%s" % ANCHOR
        if strict_anchor:
            msgs.append(msg + "（清单可能被整个重签过，无法证明没被放宽）")
        else:
            msgs.append(msg + "（strict_anchor=False，只警告）")
    elif anchor.get("manifest_sha") != man.get("sha"):
        msgs.append("外锚与清单哈希不一致：清单可能被重签过（锚记 %s，清单 %s）"
                    % ((anchor.get("manifest_sha") or "")[:12], (man.get("sha") or "")[:12]))
    return (not msgs), msgs


def status():
    ok, msgs = check()
    man = _json_load(MANIFEST, {}) or {}
    lines = ["清单：%s" % MANIFEST,
             "外锚：%s" % ANCHOR,
             "签于：%s  签的人：%s  文件数：%d" % (man.get("at"), man.get("by"), len(man.get("files") or {})),
             "结果：%s" % ("PASS" if ok else "FAIL")]
    for m in msgs:
        lines.append("  - " + m)
    return ok, lines


def selftest():
    """造真错：软链、可执行、pyc、深层子目录，必须逐条拦住。"""
    import tempfile
    global HERE, MANIFEST, ANCHOR, ANCHOR_DIR
    keep = (HERE, MANIFEST, ANCHOR, ANCHOR_DIR)
    d = tempfile.mkdtemp(prefix="intg_st_")
    HERE = d
    MANIFEST = os.path.join(d, "integrity_manifest.json")
    ANCHOR = os.path.join(d, "_anchor", "integrity_anchor.json")
    ANCHOR_DIR = os.path.dirname(ANCHOR)
    checks = []

    def w(rel, body="x\n"):
        p = os.path.join(d, rel.replace("/", os.sep))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(body)
        return p

    try:
        for n in GATE_FILES_EXPLICIT:
            w(n)
        w("sub/deep/a/b/c/deep.py", "print(1)\n")
        w("agent_config.json", "{}\n")
        names, rej = scan()
        checks.append(("深层子目录（第 7 层）与 agent_config.json 都受签",
                       ("sub/deep/a/b/c/deep.py" in names)
                       and ("agent_config.json" in names) and not rej))
        checks.append(("显式名单里的文件一个不少",
                       all(n in names for n in GATE_FILES_EXPLICIT)))

        w("evil.exe", "MZ")
        _n, rej = scan()
        checks.append(("闸门目录里出现 .exe → 拒签",
                       any(r[0].endswith("evil.exe") for r in rej)))
        os.remove(os.path.join(d, "evil.exe"))

        w("sub/cache/x.pyc", "0")
        _n, rej = scan()
        checks.append(("源码目录里出现 .pyc → 拒签（不自动信任）",
                       any(r[0].endswith("x.pyc") for r in rej)))
        os.remove(os.path.join(d, "sub", "cache", "x.pyc"))

        # 2026-12-12：根目录下的 .pyc/.pyo 原来走静默 continue，不算也不算拒。
        w("stray.pyc", "0")
        _n, rej = scan()
        checks.append(("根目录出现 .pyc → 拒签（不再静默跳过）",
                       any(r[0] == "stray.pyc" for r in rej)))
        os.remove(os.path.join(d, "stray.pyc"))

        # 2026-12-12：__pycache__ 原来整目录跳过，里面的 pyc 一条都不拒。
        w("__pycache__/workflow.cpython-312.pyc", "0")
        _n, rej = scan()
        checks.append(("__pycache__ 里的 .pyc → 拒签（不再整目录跳过）",
                       any("__pycache__" in r[0] and r[0].endswith(".pyc") for r in rej)))
        checks.append(("__pycache__ 里的 .pyc 不进受签名单",
                       not any("__pycache__" in n for n in _n)))
        n_purged = purge_cache()
        _n2, rej2 = scan()
        checks.append(("显式清缓存之后扫描恢复干净（清掉 %d 个）" % n_purged,
                       n_purged >= 1 and not any("__pycache__" in r[0] for r in rej2)))

        w("stray.pyo", "0")
        _n, rej = scan()
        checks.append(("根目录出现 .pyo → 拒签", any(r[0] == "stray.pyo" for r in rej)))
        os.remove(os.path.join(d, "stray.pyo"))

        # 白名单配置：agent_config.json 改一个字节，签出来的哈希必须变
        w("agent_config.json", '{"agent": "a"}\n')
        h_c0, _pc = compute()
        w("agent_config.json", '{"agent": "b"}\n')
        h_c1, _pc = compute()
        checks.append(("白名单配置 agent_config.json 改一个字节 → 哈希变",
                       h_c0.get("agent_config.json") != h_c1.get("agent_config.json")))
        print("  （大小写同名文件这条：本机 NTFS 大小写不敏感，造不出两个只在大小写上"
              "不同的文件，跳过不测）")

        made = False
        try:
            os.symlink(os.path.join(d, "workflow.py"), os.path.join(d, "link.py"))
            made = True
        except Exception as e:
            print("  （本机建不了软链，这条反例跳过：%s）" % e)
        if made:
            _n, rej = scan()
            checks.append(("软链 → 拒签", any(r[0].endswith("link.py") for r in rej)))
            os.remove(os.path.join(d, "link.py"))

        h0, p0 = compute()
        checks.append(("干净目录 compute 没有问题项", not p0))
        w("sub/deep/a/b/c/deep.py", "print(2)\n")
        h1, _p = compute()
        checks.append(("第 7 层文件改一个字节 → 哈希真的变",
                       h0.get("sub/deep/a/b/c/deep.py") != h1.get("sub/deep/a/b/c/deep.py")))

        sha, _msg = sign("自测", "只是自测，不算真签")
        checks.append(("签名能落盘、外锚跟着写",
                       bool(sha) and os.path.isfile(MANIFEST) and os.path.isfile(ANCHOR)))

        w("evil.dll", "MZ")
        ok_bad, _m = check(strict_anchor=False)
        checks.append(("有可执行文件时 check 必须 FAIL", not ok_bad))
        os.remove(os.path.join(d, "evil.dll"))
        ok_good, _m2 = check(strict_anchor=False)
        checks.append(("清掉之后 check 恢复 PASS", ok_good))
    finally:
        HERE, MANIFEST, ANCHOR, ANCHOR_DIR = keep

    print("=" * 62)
    print("INTEGRITY 自测：怪东西必须拦住，正常文件必须签上")
    print("=" * 62)
    ok = 0
    for name, good in checks:
        ok += 1 if good else 0
        print("[%s] %s" % ("OK  " if good else "判错!", name))
    print("-" * 62)
    print("INTEGRITY_SELFTEST=%d/%d" % (ok, len(checks)))
    print("SELFTEST_RESULT=%s" % ("PASS" if ok == len(checks) else "FAIL"))
    return 0 if ok == len(checks) else 1


def main():
    import argparse
    ap = argparse.ArgumentParser(description="闸门代码签名清单与外锚")
    ap.add_argument("cmd", choices=["sign", "check", "status", "selftest"])
    ap.add_argument("--by", default="")
    ap.add_argument("--reason", default="")
    ap.add_argument("--anchor", default="",
                    help="外锚文件路径；副本目录必须指定，否则按相对路径算会算偏")
    ap.add_argument("--purge-cache", dest="purge_cache", action="store_true",
                    help="签之前先清掉 __pycache__（缓存里有 pyc 时签不了）")
    a = ap.parse_args()
    if a.anchor:
        set_anchor(a.anchor)
    if a.cmd == "selftest":
        return selftest()
    if a.cmd == "sign":
        if not a.by:
            print("签要写清是谁签的：--by <谁> --reason <为什么改>")
            return 3
        sha, msg = sign(a.by, a.reason, purge=bool(a.purge_cache))
        print("SIGN=" + ("OK" if sha else "FAIL"))
        print(msg)
        return 0 if sha else 1
    ok, lines = status()
    for ln in lines:
        print(ln)
    print("INTEGRITY=%s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    import sys
    import _lib as L
    sys.exit(L.main_guard(main, "integrity"))
