# -*- coding: utf-8 -*-
"""_run_all_selftest.py —— 一次把全部套件跑完，一张表列全，任何一行不满即整体 FAIL。

2026-12-10 改：原来只驱动七块闸，G7、fixloop、runner、stack、attack_suite、workflow
全在门外——「总自测」名不副实，报 PASS 也只覆盖一半。
现在：八块闸 + 五个套件，逐行给 n/n 和退出码。

不写 .cmd：这个环境里 .cmd 落盘会被截行首字符，跑不了。Python 驱动最稳。
"""
import os
import re
import subprocess
import sys
sys.dont_write_bytecode = True

# 环境适配：老版本 Python 或被重定向的 stdout 没有 reconfigure。
# 这不是清理也不是交付，失败就退回默认编码，不影响任何判据。
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable

SUITES = [
    ("g1_start", "闸1 开工凭证钉卡版本", ["selftest"]),
    ("g2_repo", "闸2 路径与仓库身份", ["selftest"]),
    ("g3a_commit", "闸3A 提交真实性", ["selftest"]),
    ("g3b_ref", "闸3B 引用真实性", ["selftest"]),
    ("g4_current", "闸4 唯一当前指针", ["selftest"]),
    ("g5_flow", "闸5 唯一现行流程", ["selftest"]),
    ("g6_handoff", "闸6 交接搬运与事件链", ["selftest"]),
    ("g7_data", "闸7 数据层真的学到了", ["selftest"]),
    ("fixloop", "修复闭环 + 同指纹拦截", ["selftest"]),
    ("runner", "串联器四条件 + 阶段材料", ["selftest"]),
    ("stack", "编制编排（人变了不改代码）", ["selftest"]),
    ("attack_suite", "十条攻击样例", []),
    ("workflow", "唯一入口 + 交付封条", ["selftest"]),
    ("agent_adapter", "执行体适配（禁区/不改盘/没配）", ["selftest"]),
    ("repair_loop", "无人值守返工闭环", ["selftest"]),
    ("red_p0_failopen", "P0 fail-open 反证", []),
    ("red_p1", "P1 反证", []),
    ("red_p2", "P2 运行时加固反证", []),
    ("red_p3", "P3 收尾三件反证（结果落盘/崩溃分类/服务前置）", []),
    ("red_stop_resume", "停牌与断点（按停干净/接续不重跑/不记失败）", []),
]

RATIO = re.compile(r"=(\d+)/(\d+)\s*$", re.MULTILINE)


def run_one(name, args):
    """返回 (ok, 汇总行, 判错行列表)。"""
    p = os.path.join(HERE, name + ".py")
    if not os.path.exists(p):
        return False, "(缺文件)", ["(缺 %s.py)" % name]
    try:
        r = subprocess.run([PY, p] + args, cwd=HERE, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=1800)
    except Exception as e:
        return False, "(跑不起来)", [str(e)]
    out = (r.stdout or "") + (r.stderr or "")
    pairs = [(int(a), int(b)) for a, b in RATIO.findall(out) if int(b) > 0]
    bad = [ln.strip() for ln in out.splitlines()
           if "[判错!" in ln or "[不过!" in ln or ln.strip().startswith("判错")]
    if not pairs:
        return False, "(无 n/n 汇总行)", bad
    n, m = max(pairs)
    ok = (r.returncode == 0) and not bad and all(a == b for a, b in pairs) and n == m
    return ok, "%d/%d" % (n, m), bad


def main():
    rows, failed = [], []
    for name, desc, args in SUITES:
        ok, tail, bad = run_one(name, args)
        rows.append("%-13s %-24s %-8s %s" % (name, desc, tail, "OK" if ok else "FAIL"))
        if not ok:
            failed.append(name)
            rows.extend(["      " + b for b in bad[:3]])
    print("=" * 82)
    print("总自测：八块闸 + 七个套件 + 三套红测（这张表就是全部证据，不拿旧日志代替）")
    print("=" * 82)
    for r in rows:
        print(r)
    print("-" * 82)
    print("SUITES=%d  通过=%d  失败=%d" % (len(SUITES), len(SUITES) - len(failed), len(failed)))
    if failed:
        print("ALL_SELFTEST=FAIL")
        print("没过的：" + "、".join(failed))
        return 1
    print("八块闸：g1_start g2_repo g3a_commit g3b_ref g4_current g5_flow g6_handoff g7_data")
    print("七个套件：fixloop runner stack attack_suite workflow agent_adapter repair_loop")
    print("五套红测：red_p0_failopen red_p1 red_p2 red_p3 red_stop_resume")
    print("ALL_SELFTEST=PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
