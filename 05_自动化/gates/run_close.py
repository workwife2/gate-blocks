# -*- coding: utf-8 -*-
"""run_close.cmd 的干活部分：先 selftest，再跑 close 阶段，最后把每块结论摊开。

为什么不全写在 .cmd 里：两个真实库路径带中文，cmd 读中文会拆断命令，
所以路径放在这个 utf-8 的 py 里，.cmd 只管转发。
"""
import argparse
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.normpath(os.path.join(HERE, "..", ".."))
LOG_DIR = os.path.join(HERE, "_results", "manual")


def resolve_targets(targets, manifest):
    """决定这次核哪些库，返回 (列表, 错误)。

    必须显式给：--target 或 --manifest；什么都不给就拒。
    2026-12-12 之前这里写死了两个 3.20 的 workspace.db，于是在任何版本的
    仓库里跑，看的都是那两个旧库 —— 结论看着是 PASS，其实是拿旧库的账
    盖新版本的头。
    """
    got = [str(t).strip() for t in (targets or []) if str(t).strip()]
    if got:
        return got, None
    if manifest:
        p = os.path.abspath(str(manifest))
        if not os.path.isfile(p):
            return [], "缺少目标库来源：清单不在盘上 %s" % p
        try:
            with open(p, "r", encoding="utf-8-sig") as f:
                doc = json.load(f)
        except Exception as e:
            return [], "缺少目标库来源：清单读不了或不是 JSON（%s）：%s" % (p, e)
        tg = doc.get("targets") if isinstance(doc, dict) else None
        picked = [str(t).strip() for t in (tg or []) if str(t).strip()]
        if not picked:
            return [], "缺少目标库来源：清单里没有 targets，或者它是空的 %s" % p
        return picked, None
    return [], ("缺少目标库来源：既没给 --target，也没给 --manifest。"
                "不知道核哪几个库就没法判；以前这里偷偷用了写死的两个旧库，"
                "跑到哪儿都拿它们的账当这次的结论。")


def step(title, args):
    print("=" * 72)
    print(title)
    print("> python " + " ".join(args))
    print("-" * 72)
    rc = subprocess.call([sys.executable, "runner.py"] + args, cwd=HERE)
    print("-" * 72)
    print("退出码=%d" % rc)
    return rc


def newest_summary():
    runs = os.path.join(HERE, "_results", "runs")
    if not os.path.isdir(runs):
        return None
    best, best_t = None, -1.0
    for name in os.listdir(runs):
        p = os.path.join(runs, name, "pipeline_result.json")
        if os.path.isfile(p):
            t = os.path.getmtime(p)
            if t > best_t:
                best, best_t = p, t
    return best


def main(argv=None):
    ap = argparse.ArgumentParser(description="跑 close 阶段，并把每块结论摊开")
    ap.add_argument("--target", action="append", default=[],
                    help="要核的库，可给多次")
    ap.add_argument("--manifest", default=None,
                    help='清单 JSON，内容形如 {"targets": ["...db"]}')
    a = ap.parse_args(argv)

    targets, err = resolve_targets(a.target, a.manifest)
    if err:
        print("[STOP] " + err)
        return 3

    missing = [t for t in targets if not os.path.isfile(t)]
    if missing:
        print("[WARN] 这些库现在不在盘上，G7 会按缺库判：")
        for t in missing:
            print("       " + t)
        print("       照样往下跑，别把这种情况当成代码有问题。")
    if not os.path.isdir(LOG_DIR):
        os.makedirs(LOG_DIR)

    rc_self = step("第 1 步 / 2：runner 自测（判据本身对不对）", ["selftest"])
    if rc_self != 0:
        print()
        print("[STOP] selftest 没过，后面的实跑就不作数了。先修再跑。")
        return 2

    args = ["run", "--root", REPO, "--phase", "close", "--keep-going"]
    for t in targets:
        args += ["--target", t]
    rc_run = step("第 2 步 / 2：close 阶段实跑（g4_current + g7_data）", args)

    p = newest_summary()
    print()
    print("=" * 72)
    if not p:
        print("[WARN] 没找到 pipeline_result.json，实跑没落盘。")
        return 1
    with open(p, "r", encoding="utf-8") as f:
        s = json.load(f)
    print("本次运行目录 = %s" % os.path.dirname(p))
    print("SUMMARY_FILE = %s" % p)
    print("run_id=%s  阶段=%s  时间=%s" % (s.get("run_id"), s.get("phase"), s.get("at")))
    print("停在 = %s" % (s.get("stopped_at") or "没停，全跑完"))
    print("-" * 72)
    for r in s.get("results", []):
        print("%-12s %-10s rc=%s" % (r.get("gate"), r.get("verdict"), r.get("exit_code")))
        for x in r.get("reasons", [])[:3]:
            print("      - " + x)
    print("=" * 72)
    print("想复核 G7 的原始数：_results\\G7_DATA_result.json")
    return rc_run


if __name__ == "__main__":
    import _lib as L
    sys.exit(L.main_guard(main, "run_close"))
