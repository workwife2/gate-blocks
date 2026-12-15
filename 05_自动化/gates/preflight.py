# -*- coding: utf-8 -*-
"""preflight.py —— 提交前预检。不是闸门，是"别把脏东西塞进历史"的那道门。

为什么单做这一个：
  G7 这一轮就是漏在"blocks.json 里登记了、runner 里没串"这个缝上——
  登记和串联是两处手写的清单，两边一定会漂。这脚本把这条缝焊住。

查什么（每条都可复核，只读，不改仓库）：
  A 闸门登记完整性：blocks.json 能解析，每块 file 在盘上真的存在
  B 登记↔串联一致性：blocks.json 的 phase 与 runner.PHASES 完全对齐，
                      ORDER 覆盖全部闸门（这是 G7 那类漏接的专用探针）
  C 暂存区干净：不含 __pycache__ / *.pyc / *.bak* / *.log / _results
  D 暂存区无大文件（> 5MB，指纹类库除外要人工确认）
  E 暂存区无明文密钥（sk- / ghp_ / AKIA / 私钥头）

用法：
  python preflight.py --repo D:\\...\\自组织_skills_4.0
  python preflight.py --repo ... --no-git     只查 A/B，不碰 git（没暂存东西时更快）

退出码：0 全过；1 有 BLOCK；2 脚本自己跑不动
"""
import argparse
import io
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

# blocks.json 用 before/during/handoff/submit/close，runner 用 start/handoff/submit/close。
# 两处叫法不一致是历史漂移；这里按别名对齐，只比真实归属，不改任何一边的现有叫法。
PHASE_ALIAS = {"before": "start", "during": "during"}

BIG_MB = 5
DIRTY_PAT = re.compile(r"(__pycache__/|\.pyc$|\.bak[^/]*$|\.log$|/_results/|\.tmp$|~$)", re.I)
SECRET_PAT = re.compile(r"(sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----)")

# 扫描器自己文件里就写着上面那些匹配式，不豁免就会把自己判成泄密（误报）。
# 台账、说明文档里贴了匹配式的同理，按文件名豁免，但豁免清单本身要短——长得像密钥的新文件不许往里加。
EXEMPT_SCAN = {"preflight.py"}

results = []   # (level, code, msg)


def ok(code, msg):
    results.append(("OK", code, msg))


def warn(code, msg):
    results.append(("WARN", code, msg))


def block(code, msg):
    results.append(("BLOCK", code, msg))


def norm_phase(p):
    p = str(p or "")
    return PHASE_ALIAS.get(p, p)


def git(repo, *args):
    cmd = ["git", "-c", "core.quotepath=false"] + list(args)
    r = subprocess.run(cmd, cwd=repo, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120)
    if r.returncode != 0:
        raise RuntimeError((r.stdout or "") + (r.stderr or ""))
    return r.stdout


# ------------------------------------------------------------------ A + B
def scan_secrets(root, staged):
    """扫暂存区的明文密钥，返回 (命中, 豁免, 读不出来)。

    读不出来的必须单独报出来：扫不了不等于没有密钥。
    原来这里是 except Exception: continue —— 一个读不了的文件就这样
    被当成了干净文件，等于给它发了通行证。
    """
    hits, skipped, unreadable = [], [], []
    for f in staged:
        if os.path.basename(f) in EXEMPT_SCAN:
            skipped.append(os.path.basename(f))
            continue
        p = os.path.join(root, f)
        if not os.path.exists(p):
            continue
        if not os.path.isfile(p):
            unreadable.append(f)
            continue
        if os.path.getsize(p) > 2 * 1024 * 1024:
            unreadable.append("%s(>2MB)" % f)
            continue
        try:
            body = io.open(p, "r", encoding="utf-8", errors="ignore").read()
        except Exception:
            unreadable.append(f)
            continue
        m = SECRET_PAT.search(body)
        if m:
            hits.append("%s（命中 %s…）" % (f, m.group(0)[:8]))
    return hits, skipped, unreadable


def e1_level(hits, skipped, unreadable):
    """E1 的结论。扫不了就不算扫过，必须 BLOCK。"""
    if hits or unreadable:
        return "BLOCK"
    return "OK"


def check_registry(repo):
    gates_dir = os.path.join(repo, "05_自动化", "gates")
    bj = os.path.join(gates_dir, "blocks.json")
    if not os.path.exists(bj):
        block("A0", "没有 blocks.json：%s" % bj)
        return
    try:
        spec = json.load(io.open(bj, "r", encoding="utf-8-sig"))
    except Exception as e:
        block("A0", "blocks.json 解析不了：%s" % e)
        return
    blocks = spec.get("blocks") or []
    ok("A1", "blocks.json 可解析，登记 %d 块闸门" % len(blocks))

    missing = [b.get("file") for b in blocks
               if not os.path.exists(os.path.join(gates_dir, str(b.get("file"))))]
    if missing:
        block("A2", "登记的闸门文件不在盘上：%s" % "、".join(map(str, missing)))
    else:
        ok("A2", "登记的 %d 个闸门文件都在盘上" % len(blocks))

    ids = [b.get("id") for b in blocks]
    dup = sorted({i for i in ids if ids.count(i) > 1})
    if dup:
        block("A3", "闸门 id 重复：%s" % "、".join(dup))
    else:
        ok("A3", "闸门 id 无重复")

    # B：登记 ↔ 串联
    sys.path.insert(0, gates_dir)
    try:
        import runner as R
    except Exception as e:
        block("B0", "runner.py 导入不了（串联清单读不到）：%s" % e)
        return

    reg = {b["id"].lower(): norm_phase(b.get("phase")) for b in blocks}
    wired = {}
    for phase, gs in R.PHASES.items():
        for g in gs:
            if g in wired:
                block("B1", "闸门 %s 被串在两个阶段：%s、%s" % (g, wired[g], phase))
            wired[g] = phase

    not_wired = sorted(set(reg) - set(wired))
    if not_wired:
        block("B2", "登记了但 runner 没串：%s（这正是 G7 漏接的那种缝）" % "、".join(not_wired))
    else:
        ok("B2", "登记的 %d 块全部已串进 runner" % len(reg))

    not_reg = sorted(set(wired) - set(reg))
    if not_reg:
        block("B3", "runner 串了但没登记：%s" % "、".join(not_reg))
    else:
        ok("B3", "runner 没串任何未登记的闸门")

    phase_bad = ["%s(登记 %s / 串联 %s)" % (g, reg.get(g), wired[g])
                 for g in sorted(set(reg) & set(wired)) if reg[g] != wired[g]]
    if phase_bad:
        block("B4", "阶段对不上：%s" % "；".join(phase_bad))
    else:
        ok("B4", "每个闸门的阶段两边一致（before≡start 按别名算）")

    order_miss = sorted(set(wired) - set(R.ORDER))
    if order_miss:
        block("B5", "在 PHASES 里有、ORDER 里没排：%s（all 阶段会漏跑）" % "、".join(order_miss))
    else:
        ok("B5", "ORDER 覆盖全部已串闸门（%d 块）" % len(R.ORDER))


# ------------------------------------------------------------------ C D E
def check_git(repo):
    try:
        root = git(repo, "rev-parse", "--show-toplevel").strip()
    except Exception as e:
        block("C0", "这里不是 git 仓库，或者 git 跑不动：%s" % str(e).strip().splitlines()[:1])
        return
    ok("C0", "git 仓库根=%s" % root)

    staged = [x for x in git(repo, "diff", "--cached", "--name-only").splitlines() if x.strip()]
    untracked = [x for x in git(repo, "ls-files", "--others", "--exclude-standard").splitlines() if x.strip()]
    if not staged:
        warn("C1", "暂存区是空的（没暂存任何东西），C/D/E 只做参考：未跟踪 %d 个" % len(untracked))
    else:
        ok("C1", "暂存 %d 个文件" % len(staged))

    dirty = [f for f in staged if DIRTY_PAT.search(f)]
    if dirty:
        block("C2", "暂存区里有不该进历史的文件（缓存/备份/日志/结果）：%s" % "、".join(dirty[:8]))
    else:
        ok("C2", "暂存区没有缓存/备份/日志/结果文件")

    gi = os.path.join(repo, ".gitignore")
    if os.path.exists(gi):
        body = io.open(gi, "r", encoding="utf-8", errors="replace").read()
        want = ["__pycache__", "*.pyc", "*.bak", "*.log", "_results"]
        lack = [w for w in want if w not in body]
        if lack:
            warn("C3", ".gitignore 里还缺：%s" % "、".join(lack))
        else:
            ok("C3", ".gitignore 覆盖缓存/备份/日志/结果四类")
    else:
        block("C3", "没有 .gitignore：随手 commit 就会把缓存带进历史")

    big = []
    for f in staged:
        p = os.path.join(root, f)
        if os.path.exists(p) and os.path.getsize(p) > BIG_MB * 1024 * 1024:
            big.append("%s(%.1fMB)" % (f, os.path.getsize(p) / 1048576.0))
    if big:
        warn("D1", "暂存了 %d 个大文件：%s —— 二进制库/包确认无误再提交" % (len(big), "、".join(big[:5])))
    else:
        ok("D1", "暂存区没有 >%dMB 的大文件" % BIG_MB)

    hits, skipped, unreadable = scan_secrets(root, staged)
    if hits:
        block("E1", "暂存区疑似明文密钥：%s" % "、".join(hits))
    elif unreadable:
        block("E1", "暂存区有 %d 个文件扫不了，不能算扫过：%s"
              % (len(unreadable), "、".join(unreadable[:5])))
    elif skipped:
        ok("E1", "暂存区没有疑似明文密钥（扫描器自身已豁免：%s）" % "、".join(skipped))
    else:
        ok("E1", "暂存区没有疑似明文密钥")


def main():
    # 每次跑都从空开始。原来是模块级一直往上堆：连着跑两次，
    # 第二轮会把第一轮的条目再算一遍，BLOCK 数翻倍，看着像这轮更糟。
    del results[:]
    ap = argparse.ArgumentParser(description="提交前预检")
    ap.add_argument("--repo", default=None, help="仓库根，默认取本脚本上两级")
    ap.add_argument("--no-git", action="store_true", help="只查闸门登记与串联一致性")
    a = ap.parse_args()
    repo = a.repo or os.path.abspath(os.path.join(HERE, "..", ".."))

    print("=" * 68)
    print("提交前预检 · 仓库=%s" % repo)
    print("=" * 68)
    check_registry(repo)
    if not a.no_git:
        check_git(repo)

    for lv, code, msg in results:
        print("[%-5s] %-4s %s" % (lv, code, msg))
    blocks = [r for r in results if r[0] == "BLOCK"]
    warns = [r for r in results if r[0] == "WARN"]
    print("-" * 68)
    print("PREFLIGHT=%s  BLOCK=%d  WARN=%d  OK=%d"
          % ("BLOCK" if blocks else "PASS", len(blocks), len(warns),
             len([r for r in results if r[0] == "OK"])))
    return 1 if blocks else 0


if __name__ == "__main__":
    import _lib as L
    # 原来崩溃给 2，保持原退出码不变
    sys.exit(L.main_guard(main, "preflight", crash_code=2))
