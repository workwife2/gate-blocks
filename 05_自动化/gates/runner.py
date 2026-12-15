# -*- coding: utf-8 -*-
"""runner.py —— 把八块闸门串成流程，但每块仍然能单独跑。

积木的两面：
  1. 单跑：python g2_repo.py check --root ...        （只这一块）
  2. 串跑：python runner.py run --root ... --phase start

串跑顺序按“盘上事实的依赖关系”排，不按建造难易排：
  开工前： g2 路径与仓库 → g5 唯一现行流程 → g1 开工凭证
  交接：   g6 双哈希留痕（每次都过）
  交卷：   g3a 提交真实性 → g3b 引用真实性
  收口：   g4 唯一当前指针 → g7 数据层真的学到了

硬规矩（这是这一版最要紧的改动）：
  认 PASS 必须四件事同时成立——
  ① 子进程退出码 == 0
  ② 结果文件 gate_result.json 真的存在
  ③ 结果文件里的 verdict == PASS
  ④ 结果文件里的 exit_code == 0
  任何一处互相矛盾，一律判 FAIL。打印出来的那行字不作为证据。

每次运行落在独立目录：_results\\runs\\<run_id>\\<阶段>\\<序号_闸门>\\
不覆盖上一次的历史。

用法：
  python runner.py run  --root D:\\...\\自组织_skills_4.0 --phase start
  python runner.py run  --root D:\\... --phase all --keep-going
  python runner.py one  g3b_ref --root D:\\... --doc 回执.md
  python runner.py list
  python runner.py selftest
"""
import argparse
import datetime as dt
import glob
import json
import os
import subprocess
import sys
sys.dont_write_bytecode = True
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib as L

HERE = os.path.dirname(os.path.abspath(__file__))

PHASES = {
    "start": ["g2_repo", "g5_flow", "g1_start"],
    "handoff": ["g6_handoff"],
    "submit": ["g3a_commit", "g3b_ref"],
    "close": ["g4_current", "g7_data"],
}
ORDER = ["g2_repo", "g5_flow", "g1_start", "g6_handoff",
         "g3a_commit", "g3b_ref", "g4_current", "g7_data"]

DESC = {
    "g2_repo": "闸2 路径与仓库身份",
    "g5_flow": "闸5 唯一现行流程",
    "g1_start": "闸1 开工凭证钉卡版本",
    "g6_handoff": "闸6 交接搬运与事件链",
    "g3a_commit": "闸3A 提交真实性",
    "g3b_ref": "闸3B 引用真实性",
    "g4_current": "闸4 唯一当前指针",
    "g7_data": "闸7 数据层真的学到了",
}


# ---------------------------------------------------------------- 判据
def judge(rc, result, printed):
    """四件事同时对上才认。返回 (verdict, 说明)。

    result 是落盘的 gate_result.json 内容；None 表示没落盘。
    printed 是控制台那行 VERDICT=...。
    """
    if result is None:
        return L.FAIL, "闸门没落 gate_result.json（只打印了「%s」不算数）" % (printed or "无")
    fv = str(result.get("verdict") or "")
    fe = result.get("exit_code")
    if not fv:
        return L.FAIL, "gate_result.json 里没有 verdict 字段"
    if printed and fv != printed:
        return L.FAIL, "打印的结论(%s)和落盘的结论(%s)不一致" % (printed, fv)
    if fe is None:
        return L.FAIL, "gate_result.json 里没有 exit_code"
    if rc != fe:
        return L.FAIL, "嘴上说 %s（登记退出码 %s），实际退出码 %s —— 互相矛盾，不认" % (fv, fe, rc)
    if fv == L.PASS and rc != 0:
        return L.FAIL, "结论说 PASS 但退出码是 %s" % rc
    return fv, ""


def run_script(script, extra, outdir):
    """跑一个闸门脚本，按四条件判它到底算不算过。"""
    os.makedirs(outdir, exist_ok=True)
    for f in glob.glob(os.path.join(outdir, "*_result.json")):
        os.remove(f)

    cmd = [sys.executable, script, "check"] + extra + ["--out", outdir]
    try:
        r = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=900)
        rc = r.returncode
        out = (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return {"verdict": L.FAIL, "reasons": ["闸门跑不起来：%s" % e],
                "rc": -1, "file_verdict": "", "exit_code": None, "raw_tail": []}

    printed, reasons = "", []
    for line in out.splitlines():
        if line.startswith("VERDICT="):
            printed = line.split("=", 1)[1].strip()
        elif line.startswith("REASON="):
            reasons.append(line.split("=", 1)[1].strip())

    files = glob.glob(os.path.join(outdir, "*_result.json"))
    result = None
    if len(files) == 1:
        try:
            with open(files[0], "r", encoding="utf-8-sig") as f:
                result = json.load(f)
        except Exception:
            result = None
    elif len(files) > 1:
        reasons.insert(0, "同一目录里落了 %d 份结果文件，分不清哪份算数" % len(files))

    verdict, why = judge(rc, result, printed)
    if why:
        reasons.insert(0, why)

    return {"verdict": verdict, "reasons": reasons, "rc": rc,
            "file_verdict": (result or {}).get("verdict", ""),
            "exit_code": (result or {}).get("exit_code"),
            "raw_tail": out.strip().splitlines()[-10:]}


def build_args(gate, a):
    """按闸的白名单透传参数，别把不认识的塞进去（argparse 会翻脸）。"""
    for f in ("run_dir", "receipt", "doc", "card_root"):
        v = getattr(a, f, None)
        if v and not os.path.isabs(v):
            setattr(a, f, os.path.join(a.root, v))
    args = []

    def add(flag, val):
        if val:
            args.extend([flag, str(val)])

    if gate == "g2_repo":
        add("--root", a.root); add("--run-dir", a.run_dir); add("--card-root", a.card_root)
        if getattr(a, "require_target", False):
            args.append("--require-target")
        for t in (a.target or []):
            args.extend(["--target", t])
    elif gate == "g5_flow":
        add("--root", a.root)
    elif gate == "g1_start":
        add("--root", a.root); add("--run-dir", a.run_dir); add("--task", a.task)
    elif gate == "g6_handoff":
        add("--root", a.root); add("--run-dir", a.run_dir); add("--task", a.task)
    elif gate == "g3a_commit":
        add("--root", a.root); add("--repo", a.repo); add("--receipt", a.receipt)
        add("--run-dir", a.run_dir)
    elif gate == "g3b_ref":
        add("--root", a.root); add("--doc", a.doc); add("--run-dir", a.run_dir)
    elif gate == "g4_current":
        add("--root", a.root); add("--cards-manifest", a.cards_manifest)
    elif gate == "g7_data":
        add("--root", a.root); add("--run-dir", a.run_dir)
        for t in list(getattr(a, "target", None) or []) + list(getattr(a, "db", None) or []):
            args.extend(["--target", t])
    return args


# ---------------------------------------------------------------- 阶段必需材料
# 2026-12-10 加：这些料缺了，闸门没有可核的对象，只好在空白上给 PASS 或报 NOT_SETUP ——
# 单跑时看不出来，串起来就是「空跑」。所以在串联这一层先把料钉住：缺一项就阻断，不跑。
REQUIRED = {
    "start": [("task", "--task 任务卡"), ("run_dir", "--run-dir 运行目录")],
    "handoff": [("run_dir", "--run-dir 运行目录")],
    "submit": [("receipt", "--receipt 执行回执"), ("doc", "--doc 引用文档"),
               ("repo", "--repo 仓库")],
    "close": [("cards_manifest", "--cards-manifest 卡清单")],
}
TARGET_REQUIRED = {"start": "至少一个 --target（被核的仓库/路径）",
                   "close": "至少一个 --target 或 --db（数据库文件）"}


def missing_materials(phase, a):
    """列出这一阶段缺的料。返回 [(字段, 说明)]，空表示齐了。"""
    miss = []
    for field, label in REQUIRED.get(phase, []):
        if not getattr(a, field, None):
            miss.append((field, label))
    if phase == "start" and not (getattr(a, "target", None) or []):
        miss.append(("target", TARGET_REQUIRED["start"]))
    if phase == "close" and not ((getattr(a, "target", None) or [])
                                 or (getattr(a, "db", None) or [])):
        miss.append(("db", TARGET_REQUIRED["close"]))
    return miss


def run_one(gate, a, outdir):
    script = os.path.join(HERE, gate + ".py")
    if not os.path.exists(script):
        return {"gate": gate, "desc": DESC.get(gate, gate), "verdict": L.FAIL,
                "reasons": ["没有这块闸：%s" % os.path.basename(script)]}
    r = run_script(script, build_args(gate, a), outdir)
    r["gate"] = gate
    r["desc"] = DESC.get(gate, gate)
    r["outdir"] = outdir
    return r


# ---------------------------------------------------------------- 自测
def selftest():
    d = tempfile.mkdtemp(prefix="runner_")
    good = ("import json,os,sys\n"
            "a=sys.argv[1:]\n"
            "out=a[a.index('--out')+1] if '--out' in a else '.'\n"
            "os.makedirs(out,exist_ok=True)\n"
            "json.dump({'verdict':'PASS','exit_code':0},open(os.path.join(out,'X_result.json'),'w'))\n"
            "print('VERDICT=PASS')\n"
            "sys.exit(0)\n")
    liar = good.replace("sys.exit(0)", "sys.exit(1)")
    nojson = ("import sys\nprint('VERDICT=PASS')\nsys.exit(0)\n")
    weird = ("import json,os,sys\n"
             "a=sys.argv[1:]\n"
             "out=a[a.index('--out')+1] if '--out' in a else '.'\n"
             "os.makedirs(out,exist_ok=True)\n"
             "json.dump({'verdict':'FAIL','exit_code':1},open(os.path.join(out,'X_result.json'),'w'))\n"
             "print('VERDICT=PASS')\n"
             "sys.exit(0)\n")

    def write(name, body):
        p = os.path.join(d, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(body)
        return p

    def case_good():
        return run_script(write("good.py", good), [], os.path.join(d, "o1"))["verdict"]

    def case_liar():
        return run_script(write("liar.py", liar), [], os.path.join(d, "o2"))["verdict"]

    def case_nojson():
        return run_script(write("nojson.py", nojson), [], os.path.join(d, "o3"))["verdict"]

    def case_weird():
        return run_script(write("weird.py", weird), [], os.path.join(d, "o4"))["verdict"]

    def _ns(**kw):
        base = {"task": "t", "run_dir": "r", "target": [], "receipt": None,
                "doc": None, "repo": None, "cards_manifest": None}
        base.update(kw)
        return type("A", (), base)()

    def case_no_target():
        """start 缺 target → 断料，不跑闸门（这条就是 G2 空跑的那道缝）"""
        return L.NOT_SETUP if missing_materials("start", _ns()) else L.PASS

    def case_close_no_manifest():
        """close 缺 cards-manifest 和库 → 断料（这条就是 G4 在空白上核的那道缝）"""
        return L.NOT_SETUP if missing_materials("close", _ns()) else L.PASS

    def case_submit_ready():
        """submit 三样料齐 → 不断料"""
        a2 = _ns(target=["x"], receipt="r", doc="d", repo="p")
        return L.PASS if not missing_materials("submit", a2) else L.FAIL

    cases = [
        ("四件事都一致（打印 PASS / 落盘 PASS / 退出 0）", L.PASS, case_good),
        ("打印 PASS 但退出码 1", L.FAIL, case_liar),
        ("打印 PASS 但根本没落结果文件", L.FAIL, case_nojson),
        ("打印 PASS 但落盘写的是 FAIL", L.FAIL, case_weird),
        ("start 缺 target → 断料，不许空跑", L.NOT_SETUP, case_no_target),
        ("close 缺卡清单和库 → 断料，不许空跑", L.NOT_SETUP, case_close_no_manifest),
        ("submit 三样料齐 → 放行", L.PASS, case_submit_ready),
    ]
    return L.selftest_suite("RUNNER", "2.1.0", cases)


# ---------------------------------------------------------------- 入口
def main():
    ap = argparse.ArgumentParser(description="闸门串联器")
    ap.add_argument("cmd", choices=["run", "one", "list", "selftest"])
    ap.add_argument("gate", nargs="?", default=None)
    ap.add_argument("--root", default=None)
    ap.add_argument("--run-dir", default=None)
    ap.add_argument("--task", default=None)
    ap.add_argument("--repo", default=None)
    ap.add_argument("--receipt", default=None)
    ap.add_argument("--doc", default=None)
    ap.add_argument("--card-root", default=None)
    ap.add_argument("--target", action="append", default=[])
    ap.add_argument("--db", action="append", default=[], help="收口要核的数据库文件")
    ap.add_argument("--cards-manifest", default=None,
                    help="收口阶段必需的卡清单（缺它 G4 在空白上核）")
    ap.add_argument("--require-target", action="store_true",
                    help="没有 target 就不认（串联时恒开，避免 G2 空跑）")
    ap.add_argument("--phase", default="start",
                    choices=["start", "handoff", "submit", "close", "all"])
    ap.add_argument("--keep-going", action="store_true", help="别停，把全部跑完看全景")
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    if a.cmd != "one":
        a.require_target = True   # 串联时 target 是硬料；只有单跑一块才允许不带

    if a.cmd == "selftest":
        return selftest()

    if a.cmd == "list":
        print("可单跑的闸门：")
        for g in ORDER:
            print("  %-12s %s" % (g, DESC[g]))
        print("\n阶段：")
        for k, v in PHASES.items():
            print("  %-8s %s" % (k, " → ".join(v)))
        return 0

    if not a.root:
        print("缺 --root")
        return 3

    run_id = a.run_id or dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    base = a.out or os.path.join(L.DEFAULT_OUT, "runs", run_id)
    os.makedirs(base, exist_ok=True)

    if a.cmd == "one":
        if not a.gate:
            print("one 后面要跟闸门名，先跑 runner.py list")
            return 3
        r = run_one(a.gate, a, os.path.join(base, "one_" + a.gate))
        print("%-12s %-10s %s" % (r["gate"], r["verdict"], r["desc"]))
        for x in r["reasons"]:
            print("    - " + x)
        _dump(base, "one", a.root, [r], "")
        return 0 if r["verdict"] == L.PASS else (3 if r["verdict"] == L.NOT_SETUP else 1)

    seq = ["start", "handoff", "submit", "close"] if a.phase == "all" else [a.phase]
    print("=" * 72)
    print("跑闸门链 · 阶段=%s · 根=%s" % (a.phase, a.root))
    print("本次运行目录=%s" % base)
    print("=" * 72)

    results, stopped_at = [], ""
    for ph in seq:
        miss = missing_materials(ph, a)
        if miss:
            stopped_at = "%s(缺料)" % ph
            print("阶段 %-8s [断料] 缺：%s" % (ph, "、".join(l for _, l in miss)))
            print("      料没备齐，闸门没有可核的对象，跑也是空转 —— 不跑，直接阻断。")
            results.append({"gate": "MATERIAL_%s" % ph.upper(), "verdict": L.NOT_SETUP,
                            "desc": "阶段 %s 的必需材料" % ph, "rc": None,
                            "file_verdict": "", "exit_code": None,
                            "reasons": ["缺 %s" % l for _, l in miss]})
            break
        for i, g in enumerate(PHASES[ph], 1):
            outdir = os.path.join(base, ph, "%02d_%s" % (i, g))
            r = run_one(g, a, outdir)
            results.append(r)
            mark = {"PASS": "过", "FAIL": "拦", "NOT_SETUP": "未接入"}.get(r["verdict"], r["verdict"])
            print("%-12s [%s]  %s" % (g, mark, r["desc"]))
            for x in r["reasons"][:3]:
                print("      - " + x)
            if r["verdict"] != L.PASS and not a.keep_going:
                stopped_at = g
                break
        if stopped_at and not a.keep_going:
            break

    print("-" * 72)
    if stopped_at:
        print("STOPPED_AT=%s" % stopped_at)
        print("后面这一环的料不生成：不是被劝住，是被断了料。")
    else:
        bad = [r for r in results if r["verdict"] != L.PASS]
        if bad:
            print("全景有 %d 盏不绿：%s" % (len(bad), "、".join(r["gate"] for r in bad)))
        else:
            print("全部 %d 盏绿。" % len(results))

    p = _dump(base, a.phase, a.root, results, stopped_at)
    print("SUMMARY_FILE=%s" % p)
    if [r for r in results if str(r.get("gate", "")).startswith("MATERIAL_")]:
        print("EXIT=3（料没备齐）")
        return 3
    ok = (not stopped_at) and all(r["verdict"] == L.PASS for r in results)
    return 0 if ok else 1


def _dump(base, phase, root, results, stopped_at):
    summary = {"root": root, "phase": phase, "run_id": os.path.basename(base),
               "at": L.now_str(), "stopped_at": stopped_at,
               "results": [{"gate": r.get("gate"), "verdict": r.get("verdict"),
                            "rc": r.get("rc"), "file_verdict": r.get("file_verdict"),
                            "exit_code": r.get("exit_code"),
                            "reasons": r.get("reasons", [])} for r in results]}
    p = os.path.join(base, "pipeline_result.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    return p


if __name__ == "__main__":
    import _lib as L
    sys.exit(L.main_guard(main, "runner"))
