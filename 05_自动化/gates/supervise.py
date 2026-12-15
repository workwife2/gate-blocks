# -*- coding: utf-8 -*-
"""supervise.py —— 闸门自愈：错由闸门自己发现、自己归类、自己决定要不要再试。

它的定位只有一句话：
    你不是那个发现错的人，闸门才是。你只在"闸门自己修不了"的时候才被叫来。

跑一轮之后它做三件事：
  1. 把每个失败折算成一个「失败签名」（哪块闸 + 它自己说了什么）。
  2. 按签名查账本：这个错见过几次、上次是什么时候。
  3. 自己判能不能接着试；能试就再来一轮，不能试就停下来写清"该谁来"。

-------- 防死循环：四道闸，任何一道触发都立刻停 --------
  A 无进展闸：本轮失败签名集合 == 上一轮 → 停（这就是死循环的定义）
  B 单签名上限：同一个签名出现次数 > max_per_sig → 停
  C 轮次上限：--max-rounds 用完 → 停
  D 该人管的直接停：NOT_SETUP（缺凭证）这类重试一万次也不会自己长出凭证，
     第一轮就停，不浪费你等它试

A 和 B 都不是"建议"，是循环里的硬判断：只要签名不变，最多两轮就出来。
这一点在 selftest 里用"永远失败"的假闸验证过——不是声明，是跑出来的。

-------- 它不做什么 --------
  它不会自己伪造凭证。G1 说"没有放行凭证"，它就报 HUMAN_REQUIRED，
  不会自己写一份 start_permission.json 把闸哄过去。那等于闸门自己骗自己。
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
RESULTS = os.path.join(HERE, "_results")
RUNS = os.path.join(RESULTS, "runs")
INC_DIR = os.path.join(RESULTS, "incidents")
LEDGER = os.path.join(INC_DIR, "ledger.json")
SUP_DIR = os.path.join(RESULTS, "supervise")

MAX_ROUNDS_DEFAULT = 3
MAX_PER_SIG_DEFAULT = 2


# ---------------------------------------------------------------- 小工具
def load_json(path, default):
    if not os.path.isfile(path):
        return default
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def parse_reasons(stdout):
    reasons = []
    for ln in (stdout or "").splitlines():
        if ln.startswith("REASON="):
            reasons.append(ln[7:].strip())
    return reasons


def failure_sig(gate, reasons):
    """同一个错 = 同一块闸 + 同样的理由集合。理由顺序不算差别，去重排序后算。"""
    norm = "|".join(sorted(set(r for r in reasons if r)))
    if not norm:
        norm = "<没给理由>"
    raw = "%s##%s" % (gate, norm)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def classify(verdict, reasons):
    """这个错该谁处理。只有两类，别搞复杂。"""
    if verdict == "NOT_SETUP":
        return "HUMAN_REQUIRED", "闸门缺前置手续（凭证/指针这类），重试不会自己长出来，得有人补"
    blob = " ".join(reasons)
    for kw, why in (("凭证", "缺凭证"), ("不存在", "对象不存在"), ("没有", "缺东西")):
        if kw in blob:
            return "UNKNOWN", "闸门报了「%s」，但脚本没有把握自动修，交给人看" % why
    return "UNKNOWN", "闸门报了失败，脚本没有对应的自动修法，交给人看"


def latest_run_payload():
    if not os.path.isdir(RUNS):
        return None, None
    ids = sorted(d for d in os.listdir(RUNS) if os.path.isdir(os.path.join(RUNS, d)))
    for rid in reversed(ids):
        p = os.path.join(RUNS, rid, "stack_result.json")
        if os.path.isfile(p):
            return rid, load_json(p, {})
    return None, None


# ---------------------------------------------------------------- 真实跑一轮
def real_runner(root, team):
    """跑一次 stack.py run，把它这轮的失败抠出来。"""
    argv = [sys.executable, os.path.join(HERE, "stack.py"), "run", "--root", root or ""]
    if team:
        argv += ["--team", team]
    r = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace")
    rid, payload = latest_run_payload()
    failures = []
    for x in (payload or {}).get("results", []):
        v = x.get("verdict")
        if v in ("FAIL", "NOT_SETUP"):
            failures.append({"gate": x.get("gate"), "verdict": v,
                             "reasons": parse_reasons(x.get("stdout"))})
    return {"run_id": rid, "failures": failures, "exit": r.returncode,
            "stdout_tail": (r.stdout or "")[-800:]}


# ---------------------------------------------------------------- 循环本体
def supervise_loop(runner, ledger, max_rounds, max_per_sig, log=print):
    """返回 (verdict, rounds_used, trace)。runner() 必须返回 {run_id, failures}。"""
    trace = []
    prev_sigs = None
    rounds = 0

    while rounds < max_rounds:
        rounds += 1
        res = runner()
        fails = res.get("failures") or []
        log("— 第 %d 轮（%s）：%d 处失败" % (rounds, res.get("run_id") or "?", len(fails)))

        if not fails:
            trace.append({"round": rounds, "run_id": res.get("run_id"), "failures": 0,
                          "verdict": "DONE"})
            return "DONE", rounds, trace

        sigs = []
        detail = []
        for f in fails:
            sig = failure_sig(f.get("gate"), f.get("reasons"))
            sigs.append(sig)
            cls, why = classify(f.get("verdict"), f.get("reasons"))
            e = ledger.setdefault(sig, {"gate": f.get("gate"), "count": 0,
                                        "first_seen": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
            e["count"] += 1
            e["last_seen"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            e["verdict"] = f.get("verdict")
            e["class"] = cls
            e["why"] = why
            e["gate"] = f.get("gate")
            e["last_reasons"] = f.get("reasons")
            detail.append({"gate": f.get("gate"), "verdict": f.get("verdict"),
                           "sig": sig, "count": e["count"], "class": cls, "why": why})

        cur = set(sigs)
        rec = {"round": rounds, "run_id": res.get("run_id"), "failures": len(fails),
               "sigs": sorted(cur), "detail": detail}
        trace.append(rec)

        # D 该人管的直接停：不浪费轮次
        human = [d for d in detail if d["class"] == "HUMAN_REQUIRED"]
        if human:
            rec["verdict"] = "HUMAN_REQUIRED"
            log("  停：%s 要人处理，再跑也不会变" % "、".join(sorted({d["gate"] for d in human})))
            return "HUMAN_REQUIRED", rounds, trace

        # A 无进展闸：签名集合跟上轮一字不差 = 死循环
        if prev_sigs is not None and cur == prev_sigs:
            rec["verdict"] = "STOP_NO_PROGRESS"
            log("  停：这一轮的失败跟上一轮一模一样，再跑也是这个结果")
            return "STOP_NO_PROGRESS", rounds, trace

        # B 单签名上限
        over = [s for s in sigs if ledger[s]["count"] > max_per_sig]
        if over:
            rec["verdict"] = "STOP_LOOP"
            log("  停：同一个错已经出现超过 %d 次" % max_per_sig)
            return "STOP_LOOP", rounds, trace

        prev_sigs = cur

    trace[-1]["verdict"] = "STOP_MAX_ROUNDS"
    log("  停：轮次用完了（%d）" % max_rounds)
    return "STOP_MAX_ROUNDS", rounds, trace


# ---------------------------------------------------------------- 自测
def selftest():
    cases = []

    def case_done():
        ledger = {}
        r = iter([{"run_id": "r1", "failures": []}])
        v, n, _ = supervise_loop(lambda: next(r), ledger, 3, 2, log=lambda *a: None)
        return "PASS" if (v == "DONE" and n == 1) else "FAIL(%s/%d)" % (v, n)

    def case_forever_same():
        """永远返回同一个错——最关键的一条：必须在两轮内停，不能转圈。"""
        ledger = {}
        calls = {"n": 0}

        def runner():
            calls["n"] += 1
            return {"run_id": "r%d" % calls["n"],
                    "failures": [{"gate": "G2_REPO", "verdict": "FAIL",
                                  "reasons": ["目标路径不是 git 仓库"]}]}
        v, n, _ = supervise_loop(runner, ledger, 99, 2, log=lambda *a: None)
        return "PASS" if (v == "STOP_NO_PROGRESS" and n == 2) else "FAIL(%s/%d)" % (v, n)

    def case_human():
        ledger = {}
        r = iter([{"run_id": "r1", "failures": [{"gate": "G1_START", "verdict": "NOT_SETUP",
                                                 "reasons": ["没有 start_permission.json"]}]}])
        v, n, _ = supervise_loop(lambda: next(r), ledger, 5, 2, log=lambda *a: None)
        return "PASS" if (v == "HUMAN_REQUIRED" and n == 1) else "FAIL(%s/%d)" % (v, n)

    def case_changing_then_stuck():
        """每轮换一个新错，换到轮次上限必须停，不能无限换下去。"""
        ledger = {}
        seq = [{"run_id": "r1", "failures": [{"gate": "G2_REPO", "verdict": "FAIL", "reasons": ["a"]}]},
               {"run_id": "r2", "failures": [{"gate": "G3A_COMMIT", "verdict": "FAIL", "reasons": ["b"]}]},
               {"run_id": "r3", "failures": [{"gate": "G4_CURRENT", "verdict": "FAIL", "reasons": ["c"]}]}]
        it = iter(seq)
        v, n, _ = supervise_loop(lambda: next(it), ledger, 3, 2, log=lambda *a: None)
        return "PASS" if (v == "STOP_MAX_ROUNDS" and n == 3) else "FAIL(%s/%d)" % (v, n)

    def case_sig_stable():
        """理由顺序变了但内容一样，必须算同一个签名——否则它会永远"看起来有新进展"。"""
        a = failure_sig("G2_REPO", ["甲", "乙"])
        b = failure_sig("G2_REPO", ["乙", "甲"])
        c = failure_sig("G2_REPO", ["甲"])
        return "PASS" if (a == b and a != c) else "FAIL"

    def case_ledger_counts():
        ledger = {}
        calls = {"n": 0}

        def runner():
            calls["n"] += 1
            return {"run_id": "r%d" % calls["n"],
                    "failures": [{"gate": "G2_REPO", "verdict": "FAIL", "reasons": ["x"]}]}
        supervise_loop(runner, ledger, 99, 2, log=lambda *a: None)
        return "PASS" if list(ledger.values())[0]["count"] == 2 else "FAIL"

    cases = [
        ("全通过，一轮就结束", "PASS", case_done),
        ("永远同一个错——必须两轮内停，不许转圈", "PASS", case_forever_same),
        ("缺凭证——第一轮就停，不白试", "PASS", case_human),
        ("每轮换新错——轮次上限必须兜住", "PASS", case_changing_then_stuck),
        ("理由顺序不同算同一个签名", "PASS", case_sig_stable),
        ("账本真的在累加次数", "PASS", case_ledger_counts),
    ]
    print("=" * 62)
    print("SUPERVISE 自愈逻辑自测（不碰真闸门，用假 runner 验循环）")
    print("=" * 62)
    ok = total = 0
    for name, want, fn in cases:
        total += 1
        try:
            got = fn()
        except Exception as e:
            got = "EXCEPTION:%s" % e
        good = got == want
        ok += 1 if good else 0
        print("[%s] %s" % ("OK  " if good else "判错!", name))
        if not good:
            print("        实得 %s" % got)
    print("-" * 62)
    print("SELFTEST=%d/%d" % (ok, total))
    print("SUPERVISE_SELFTEST=%s" % ("PASS" if ok == total else "FAIL"))
    return 0 if ok == total else 1


# ---------------------------------------------------------------- 入口
def main():
    ap = argparse.ArgumentParser(description="闸门自愈：自己发现错、自己判能不能再试")
    ap.add_argument("cmd", choices=["run", "selftest", "ledger"])
    ap.add_argument("--root", default=None, help="项目根")
    ap.add_argument("--team", default=None, help="编制文件")
    ap.add_argument("--max-rounds", type=int, default=MAX_ROUNDS_DEFAULT)
    ap.add_argument("--max-per-sig", type=int, default=MAX_PER_SIG_DEFAULT)
    a = ap.parse_args()

    if a.cmd == "selftest":
        return selftest()

    if a.cmd == "ledger":
        led = load_json(LEDGER, {})
        if not led:
            print("账本还是空的：%s" % LEDGER)
            print("ICIDENTS=0")
            return 0
        print("=" * 62)
        print("错误账本（按见过次数排）")
        print("=" * 62)
        for sig, e in sorted(led.items(), key=lambda kv: -kv[1].get("count", 0)):
            print("%-12s %-12s 见过 %d 次  最近 %s" % (
                sig, e.get("gate"), e.get("count", 1), e.get("last_seen", "")))
            print("             归类：%s —— %s" % (e.get("class"), e.get("why")))
            for r in (e.get("last_reasons") or [])[:2]:
                print("             · %s" % r)
        print("-" * 62)
        print("SIGS=%d" % len(led))
        return 0

    ledger = load_json(LEDGER, {})
    sid = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    runner = lambda: real_runner(a.root, a.team)

    verdict, rounds, trace = supervise_loop(runner, ledger, a.max_rounds, a.max_per_sig)

    save_json(LEDGER, ledger)
    report = {"session": sid, "verdict": verdict, "rounds": rounds,
              "at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
              "root": a.root, "max_rounds": a.max_rounds, "max_per_sig": a.max_per_sig,
              "trace": trace,
              "open_incidents": [{"sig": s, "gate": e.get("gate"), "count": e.get("count"),
                                  "class": e.get("class"), "why": e.get("why"),
                                  "reasons": e.get("last_reasons")}
                                 for s, e in ledger.items()]}
    save_json(os.path.join(SUP_DIR, sid, "report.json"), report)

    print("=" * 62)
    print("SUPERVISE_VERDICT=%s" % verdict)
    print("ROUNDS=%d" % rounds)
    print("REPORT=%s" % os.path.join(SUP_DIR, sid, "report.json"))
    if verdict != "DONE":
        print("要人处理的（闸门自己修不了）：")
        for e in report["open_incidents"]:
            if e["count"] > 0:
                print("  - %s %s（见过 %d 次）%s" % (e["gate"], e["sig"], e["count"], e["why"]))
    # 只要有没解决的，退出码就是 1；但"停下来等"本身不是错误，用一个区分码
    if verdict == "DONE":
        return 0
    if verdict.startswith("STOP_"):
        return 2   # 2 = 我主动停的，不是闸门判错
    return 1


if __name__ == "__main__":
    import _lib as L
    sys.exit(L.main_guard(main, "supervise"))
