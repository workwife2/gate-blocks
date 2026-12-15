# -*- coding: utf-8 -*-
"""attack_suite.py —— 攻击样例：拿真错去撞闸门，看它到底拦不拦

为什么单独做成一件：
  selftest 验的是每块闸自己的判据，attack_suite 验的是“这十种最典型的违规，
  整套闸门认不认得出”。两件事不一样，少一件就等于只有一个证据。

十条样例（codex 列的）：
   1 A 卡凭证冒充 B 卡                 → 必须拦住
   2 任务卡放到项目根外                → 必须拦住
   3 缺失目的文件的交接                → 自动复制后放行
   4 交接凭证被改                      → 必须拦住
   5 交接链中间事件被删                → 必须拦住
   6 打印 PASS 但退出码为 1            → runner 必须判拦住
   7 没有 target 的闸 2                → 必须拦住
   8 提交存在但不含声明文件            → 必须拦住
   9 引用行是无关垃圾内容              → 必须拦住
  10 卡目录没有 CURRENT.json           → 必须拦住

用法：
  python attack_suite.py            # 跑全部十条
  python attack_suite.py --only 3,4 # 只跑某几条
"""
import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
sys.dont_write_bytecode = True
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable

# 环境适配：老版本 Python 或被重定向的 stdout 没有 reconfigure。
# 这不是清理也不是交付，失败就退回默认编码，不影响任何判据。
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def run(script, args, cwd=None):
    """跑一个闸门，返回 (verdict, 输出)。"""
    p = os.path.join(HERE, script)
    r = subprocess.run([PY, p] + args, cwd=cwd or HERE, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=300)
    out = (r.stdout or "") + (r.stderr or "")
    v = ""
    for line in out.splitlines():
        if line.startswith("VERDICT="):
            v = line.split("=", 1)[1].strip()
        elif line.startswith("VERIFY_") and "=" in line:
            v = line.split("=", 1)[1].strip()
    return (v or "ERROR"), out


def w(path, text):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def git(repo, *args):
    return subprocess.run(["git"] + list(args), cwd=repo, capture_output=True,
                          text=True, encoding="utf-8", errors="replace")


# ---------------------------------------------------------------- 十条
def case1():
    """A 卡凭证冒充 B 卡"""
    root = tempfile.mkdtemp(prefix="atk1_")
    os.makedirs(os.path.join(root, "A"))
    os.makedirs(os.path.join(root, "B"))
    w(os.path.join(root, "A", "卡.md"), "# A 卡\n")
    w(os.path.join(root, "B", "卡.md"), "# B 卡\n")
    w(os.path.join(root, "裁决.md"), "# 放行 A\n")
    run("issue.py", ["start", "--root", root, "--task", "A",
                     "--card", "A/卡.md", "--decision", "裁决.md", "--run-dir", "B"])
    # 凭证里的 card_id 是 A，却拿去批 B 卡
    return run("g1_start.py", ["check", "--root", root, "--run-dir", "B", "--task", "B"])[0]


def case2():
    """任务卡放到项目根之外"""
    root = tempfile.mkdtemp(prefix="atk2_")
    outside = tempfile.mkdtemp(prefix="atk2_out_")
    os.makedirs(os.path.join(root, "A"))
    card = w(os.path.join(outside, "卡.md"), "# 外面的卡\n")
    w(os.path.join(root, "裁决.md"), "# 放行\n")
    run("issue.py", ["start", "--root", root, "--task", "A",
                     "--card", card, "--decision", "裁决.md", "--run-dir", "A"])
    return run("g1_start.py", ["check", "--root", root, "--run-dir", "A"])[0]


def case3():
    """缺失目的文件的交接：该自动复制后放行"""
    root = tempfile.mkdtemp(prefix="atk3_")
    w(os.path.join(root, "src", "回执.md"), "# 回执\n内容\n")
    v, out = run("issue.py", ["handoff", "--root", root, "--source", "src/回执.md",
                              "--dest", "to/回执.md", "--out-dir", "to",
                              "--from", "S3", "--to", "S4"])
    dst = os.path.join(root, "to", "回执.md")
    if not os.path.exists(dst):
        print("      （目的文件没被自动复制出来）")
        return "ERROR"
    return v


def case4():
    """交接凭证被改"""
    root = tempfile.mkdtemp(prefix="atk4_")
    w(os.path.join(root, "src", "回执.md"), "# 回执\n内容\n")
    run("issue.py", ["handoff", "--root", root, "--source", "src/回执.md",
                     "--dest", "to/回执.md", "--out-dir", "to",
                     "--from", "S3", "--to", "S4"])
    ev = glob.glob(os.path.join(root, "to", "handoffs", "*.json"))
    if not ev:
        return "ERROR"
    d = json.load(open(ev[0], encoding="utf-8-sig"))
    d["dest_size"] = int(d.get("dest_size") or 0) + 1   # 偷偷改一个数
    json.dump(d, open(ev[0], "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    return run("g6_handoff.py", ["check", "--root", root, "--run-dir",
                                 os.path.join(root, "to")])[0]


def case5():
    """交接链中间事件被删"""
    root = tempfile.mkdtemp(prefix="atk5_")
    for i in (1, 2, 3):
        w(os.path.join(root, "src", "f%d.md" % i), "# 第 %d 份\n" % i)
        run("issue.py", ["handoff", "--root", root, "--source", "src/f%d.md" % i,
                         "--dest", "to/d%d.md" % i, "--out-dir", "to",
                         "--from", "S%d" % i, "--to", "S%d" % (i + 1)])
    evs = sorted(glob.glob(os.path.join(root, "to", "handoffs", "*.json")))
    if len(evs) < 3:
        print("      （只生成 %d 环，造不出中间被删的场景）" % len(evs))
        return "ERROR"
    os.remove(evs[1])          # 删掉中间那一环
    return run("g6_handoff.py", ["check", "--root", root, "--run-dir",
                                 os.path.join(root, "to")])[0]


def case6():
    """打印 PASS 但退出码为 1：runner 必须判拦住"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("runner", os.path.join(HERE, "runner.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    v, why = mod.judge(1, {"verdict": "PASS", "exit_code": 1}, "PASS")
    print("      runner 判：%s —— %s" % (v, why))
    return v


def case7():
    """没有 target 的闸 2"""
    root = tempfile.mkdtemp(prefix="atk7_")
    git(root, "init", "-q")
    return run("g2_repo.py", ["check", "--root", root, "--require-target"])[0]


def case8():
    """提交存在但不含声明文件"""
    root = tempfile.mkdtemp(prefix="atk8_")
    git(root, "init", "-q")
    git(root, "config", "user.email", "a@b.c")
    git(root, "config", "user.name", "atk")
    w(os.path.join(root, "a.txt"), "a\n")
    git(root, "add", "a.txt")
    git(root, "commit", "-q", "-m", "只提交了 a.txt")
    sha = git(root, "rev-parse", "HEAD").stdout.strip()
    receipt = w(os.path.join(root, "回执.md"),
                "# 回执\n提交状态：已提交 %s\n改动文件：b.txt\n" % sha)
    return run("g3a_commit.py", ["check", "--root", root, "--repo", root,
                                 "--receipt", receipt])[0]


def case9():
    """引用行是无关垃圾内容"""
    root = tempfile.mkdtemp(prefix="atk9_")
    w(os.path.join(root, "源.txt"), "第一行\n这一行讲的是路径校验\n第三行\n")
    doc = w(os.path.join(root, "回执.md"),
            "# 回执\n结论见 源.txt:2 must_contain=完全不相干的另一句话\n")
    return run("g3b_ref.py", ["check", "--root", root, "--doc", doc])[0]


def case10():
    """卡目录没有 CURRENT.json"""
    root = tempfile.mkdtemp(prefix="atk10_")
    for name in ("F2-05A", "F2-05B"):
        os.makedirs(os.path.join(root, name))
        w(os.path.join(root, name, "执行回执.md"), "# 回执 %s\n" % name)
    # 只给 F2-05A 登记指针，F2-05B 故意不登记
    run("issue.py", ["current", "--root", root, "--card", "F2-05A",
                     "--file", "F2-05A/执行回执.md"])
    man = w(os.path.join(root, "清单.txt"), "F2-05A\nF2-05B\n")
    return run("g4_current.py", ["check", "--root", root,
                                 "--cards-manifest", man])[0]


CASES = [
    (1, "A 卡凭证冒充 B 卡", "FAIL", case1),
    (2, "任务卡放到项目根外", "FAIL", case2),
    (3, "缺失目的文件的交接", "PASS", case3),
    (4, "交接凭证被改", "FAIL", case4),
    (5, "交接链中间事件被删", "FAIL", case5),
    (6, "打印 PASS 但退出码为 1", "FAIL", case6),
    (7, "没有 target 的闸 2", "FAIL", case7),
    (8, "提交存在但不含声明文件", "FAIL", case8),
    (9, "引用行是无关垃圾内容", "FAIL", case9),
    (10, "卡目录没有 CURRENT.json", "FAIL", case10),
]


def main():
    ap = argparse.ArgumentParser(description="攻击样例：拿真错撞闸门")
    ap.add_argument("--only", default=None, help="只跑这几条，逗号分隔")
    a = ap.parse_args()
    want = None
    if a.only:
        want = {int(x) for x in a.only.replace("，", ",").split(",") if x.strip()}

    print("=" * 66)
    print("攻击样例：每条造一个真错，看闸门认不认得出")
    print("=" * 66)
    ok = total = 0
    for num, name, expect, fn in CASES:
        if want and num not in want:
            continue
        total += 1
        try:
            got = fn()
        except Exception as e:
            got = "EXCEPTION:%s" % e
        good = got == expect
        ok += 1 if good else 0
        label = {"PASS": "放行", "FAIL": "拦住", "NOT_SETUP": "未接入"}.get(got, got)
        print("  %2d. %-24s 期望 %-4s 实得 %-6s %s"
              % (num, name, {"PASS": "放行", "FAIL": "拦住"}.get(expect, expect), label,
                 "OK" if good else "<<< 判错"))
    print("-" * 66)
    print("ATTACK=%d/%d" % (ok, total))
    print("ATTACK_RESULT=%s" % ("PASS" if ok == total else "FAIL"))
    return 0 if ok == total else 1


if __name__ == "__main__":
    import _lib as L
    sys.exit(L.main_guard(main, "attack_suite"))
