# -*- coding: utf-8 -*-
"""hub.py —— 主巢。唯一的入口，自己不干活，只调度三件零件。

为什么要有一个"自己什么都不干"的主巢：
  如果一个程序既跑闸门、又判错、又决定重试，那它就有动机把错判成"还能再试"，
  因为它想继续干活。这就是之前"AI 和闸门一起陷入死循环"的根：
  判的人、改的人、喊停的人，是同一个。

所以拆成三个各管一段、彼此不信任的零件：
  监察 watchdog —— 在外面掐（它不看内容，只看有没有超线）
  执行 stack   —— 只跑闸门、只报红绿
  审查 reviewer —— 只判原因、只说要谁处理，不动手
  主巢 hub     —— 只做四件事：按顺序叫它们、收结果、决定停不停、把状态落盘

三条防死循环的线，分别在三个不同的进程里，谁都不能替谁兜：
  线1 watchdog：总时长/同错次数/心跳停跳 —— 物理 kill，不管里面在干什么
  线2 reviewer：同一个签名只准自动修一次，第二次强制转人
  线3 hub     ：总轮次上限，且只要有人要求 HUMAN，这一轮立刻结束

主巢最硬的一条规矩：它不会自己改任何文件去让闸门变绿。
  能绿的只有"真的把手续办了"，不是"把检查绕过去"。
"""
import argparse
import datetime as dt
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
HUB_DIR = os.path.join(HERE, "_results", "hub")
RUNS_DIR = os.path.join(HERE, "_results", "runs")
PARTS_FILE = os.path.join(HUB_DIR, "parts.json")

FAKE_STACK = r'''import datetime as dt, json, os
here = os.path.dirname(os.path.abspath(__file__))
d = os.path.join(here, "_results", "runs", "selftest_" + dt.datetime.now().strftime("%H%M%S%f"))
os.makedirs(d, exist_ok=True)
with open(os.path.join(d, "stack_result.json"), "w", encoding="utf-8") as f:
    json.dump({"results": [{"gate": "G2_REPO", "verdict": "PASS", "stdout": "VERDICT=PASS"}]}, f)
print("VERDICT=PASS")
'''

DEFAULT_MAX_ROUNDS = 2
DEFAULT_MAX_SEC = 300


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_json(path, default):
    if not os.path.isfile(path):
        return default
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return default


def run_part(script, args, timeout):
    """在子进程里跑一个零件，拿它的 stdout。超时直接杀。"""
    argv = [sys.executable, os.path.join(HERE, script)] + list(args)
    try:
        r = subprocess.run(argv, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        return r.returncode, r.stdout or "", (r.stderr or "")
    except subprocess.TimeoutExpired as e:
        return 2, (e.stdout or ""), "TIMEOUT"


def parse_kv(stdout, key):
    for ln in (stdout or "").splitlines():
        if ln.startswith(key + "="):
            return ln.split("=", 1)[1].strip()
    return None


def parse_reasons(stdout):
    return [ln[7:].strip() for ln in (stdout or "").splitlines() if ln.startswith("REASON=")]


def run_ids():
    """盘上现有的运行目录集合。跑之前记一份，跑完比一比，才知道哪一个是"这一轮"的。"""
    runs = RUNS_DIR
    if not os.path.isdir(runs):
        return set()
    return {d for d in os.listdir(runs) if os.path.isdir(os.path.join(runs, d))}


def latest_run():
    runs = RUNS_DIR
    if not os.path.isdir(runs):
        return None, {}
    ids = sorted(d for d in os.listdir(runs) if os.path.isdir(os.path.join(runs, d)))
    for rid in reversed(ids):
        p = os.path.join(runs, rid, "stack_result.json")
        if os.path.isfile(p):
            return rid, load_json(p, {})
    return None, {}


def orchestrate(root, team, max_rounds, max_sec, use_watchdog=True, stub_stack=None, log=print,
                runs_dir=None):
    """主巢本体。stub_stack / runs_dir 只在自测时用。"""
    global RUNS_DIR
    if runs_dir:
        RUNS_DIR = runs_dir  # 自测专用：把结果写到临时目录，不脏真实历史
    parts = []
    history = []
    sig_counts = {}
    verdict = "UNKNOWN"

    for rnd in range(1, max_rounds + 1):
        before = run_ids()   # 跑之前的盘子，用来认"这一轮"到底产出了没有
        log("═" * 64)
        log("主巢 第 %d 轮 / 上限 %d 轮" % (rnd, max_rounds))
        log("═" * 64)

        # ---- 执行段：交给 watchdog 在外面盯 ----
        if stub_stack is not None:
            stack_cmd = stub_stack
        else:
            stack_cmd = [sys.executable, os.path.join(HERE, "stack.py"), "run",
                         "--root", root or ""]
            if team:
                stack_cmd += ["--team", team]

        if use_watchdog:
            code, out, err = run_part("watchdog.py",
                                      ["run", "--max-sec", str(max_sec), "--max-loop", "3",
                                       "--"] + stack_cmd,
                                      timeout=max_sec + 60)
            wd = parse_kv(out, "WATCHDOG_VERDICT") or ("ERROR" if code else "FINISHED")
            parts_wd = {"id": "WATCHDOG", "name": "监察", "state":
                        ("PASS" if wd == "FINISHED" else "KILLED"),
                        "detail": (parse_kv(out, "WATCHDOG_HIT") or "没碰到硬线，让它跑完了")}
            if wd.startswith("KILLED"):
                parts.append(parts_wd)
                history.append({"round": rnd, "watchdog": wd})
                verdict = wd
                log("主巢停：监察把执行掐断了（%s）" % wd)
                break
        else:
            argv = stack_cmd
            try:
                r = subprocess.run(argv, capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=max_sec)
                code, out, err = r.returncode, r.stdout or "", r.stderr or ""
            except subprocess.TimeoutExpired:
                code, out, err = 2, "", "TIMEOUT"
            parts_wd = {"id": "WATCHDOG", "name": "监察", "state": "OFF",
                        "detail": "这一轮没开监察（--no-watchdog）"}
        parts = [p for p in parts if p["id"] != "WATCHDOG"] + [parts_wd]

        # ---- 收执行结果 ----
        # 只认"这一轮新出来的"那个目录。本轮崩了或被杀，盘上没有新目录——
        # 这时候绝不能退回去读上一轮的 stack_result.json，那会把旧错当成这一轮的错。
        new_ids = run_ids() - before
        if not new_ids:
            parts = [p for p in parts if p["id"] != "STACK"] + [{
                "id": "STACK", "name": "闸门编排", "state": "NO_RESULT",
                "detail": "这一轮没跑到写结果就结束了，不拿上一轮的数据冒充这一轮"}]
            history.append({"round": rnd, "run_id": None, "failures": None})
            verdict = "NO_RESULT"
            log("主巢停：这一轮执行段没有产出任何结果。")
            break
        rid = sorted(new_ids)[-1]
        payload = load_json(os.path.join(RUNS_DIR, rid, "stack_result.json"), {})
        failures = []
        for x in (payload or {}).get("results", []):
            v = x.get("verdict")
            if v in ("FAIL", "NOT_SETUP"):
                failures.append({"gate": x.get("gate"), "verdict": v,
                                 "reasons": parse_reasons(x.get("stdout"))})
        all_res = (payload or {}).get("results", [])
        stack_bad = [x["gate"] for x in all_res
                     if x.get("verdict") in ("FAIL", "NOT_SETUP", "ERROR")]
        stack_skip = [x["gate"] for x in all_res if x.get("verdict") == "SKIPPED"]
        if stack_bad:
            stack_state = "FAIL"
            stack_detail = "红的：%s" % "、".join(stack_bad)
            if stack_skip:
                stack_detail += "；没跑：%s" % "、".join(stack_skip)
        elif stack_skip:
            stack_state = "PARTIAL"
            stack_detail = "没跑：%s（在更前面那块失败处就停住了）" % "、".join(stack_skip)
        else:
            stack_state = "PASS"
            stack_detail = "七块全过"
        parts = [p for p in parts if p["id"] != "STACK"] + [{
            "id": "STACK", "name": "闸门编排",
            "state": stack_state,
            "detail": stack_detail
        }]
        history.append({"round": rnd, "run_id": rid, "failures": len(failures)})

        if not failures:
            verdict = "DONE"
            parts = [p for p in parts if p["id"] != "REVIEWER"] + [{
                "id": "REVIEWER", "name": "问题审查", "state": "PASS",
                "detail": "没有失败可审"}]
            log("主巢：这一轮全过，收工。")
            break

        # ---- 审查段：交给 reviewer 判，它只判不动手 ----
        payload_path = os.path.join(HUB_DIR, "_review_in.json")
        save_json(payload_path, {"failures": failures})
        rcode, rout, rerr = run_part("reviewer.py", ["json", "--payload", payload_path], 60)
        total = parse_kv(rout, "REVIEW_TOTAL") or "0"
        human = parse_kv(rout, "REVIEW_HUMAN") or "0"

        reviewed = load_json(os.path.join(HERE, "_results", "reviewer", "review.json"), {"items": []})
        items = reviewed.get("items") or []
        for it in items:
            sig_counts[it["sig"]] = sig_counts.get(it["sig"], 0) + 1

        parts = [p for p in parts if p["id"] != "REVIEWER"] + [{
            "id": "REVIEWER", "name": "问题审查",
            "state": "HUMAN" if int(human) > 0 else "SELF",
            "detail": "%d 条失败，%s 条要人处理" % (len(items), human)
        }]

        log("审查结论：")
        for it in items:
            log("  · %-12s %-18s 该谁：%-6s 再试：%s" % (
                it["gate"], it["class"], it["owner"], "YES" if it["retry"] else "NO"))

        # 只要有一条要人，这一轮立刻结束——不浪费轮次
        if int(human) > 0:
            verdict = "HUMAN_REQUIRED"
            log("主巢停：有 %s 条要人处理，重试不会自己变好。" % human)
            break

        # 允许自己修的那一类，同一个签名只修一次
        retryable = [it for it in items if it["retry"] and sig_counts.get(it["sig"], 1) <= 1]
        if not retryable:
            verdict = "STOP_NO_PROGRESS"
            log("主巢停：能自己修的都已经修过一次了，再跑就是转圈。")
            break

        verdict = "RETRY"

    if verdict == "RETRY":
        verdict = "STOP_MAX_ROUNDS"
        log("主巢停：轮次用完了（%d）。" % max_rounds)

    report = {
        "at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "verdict": verdict,
        "rounds": len(history),
        "max_rounds": max_rounds,
        "root": root,
        "parts": parts,
        "history": history,
    }
    save_json(PARTS_FILE, report)
    return report


# ---------------------------------------------------------------- 自测
def selftest():
    import tempfile

    tmp = tempfile.mkdtemp(prefix="hub_")
    py = sys.executable

    def fake(script_path, content):
        with open(script_path, "w", encoding="utf-8") as f:
            f.write(content)
        return script_path

    def case_watchdog_kills_zombie():
        """执行段是个永不结束的死循环，监察必须把它掐断，主巢不许陪着挂。"""
        z = fake(os.path.join(tmp, "zombie.py"),
                 "import time\nwhile True:\n    time.sleep(0.3)\n")
        rep = orchestrate(None, None, 2, 5, use_watchdog=True,
                          stub_stack=[py, z], log=lambda *a: None)
        return "PASS" if rep["verdict"].startswith("KILLED") else "FAIL(%s)" % rep["verdict"]

    def case_no_watchdog_would_hang_but_timeout():
        """关掉监察时，靠 hub 自己的 timeout 兜——两层不能都失灵。"""
        z = fake(os.path.join(tmp, "zombie2.py"),
                 "import time\nwhile True:\n    time.sleep(0.3)\n")
        t0 = dt.datetime.now()
        rep = orchestrate(None, None, 1, 2, use_watchdog=False,
                          stub_stack=[py, z], log=lambda *a: None)
        el = (dt.datetime.now() - t0).total_seconds()
        return "PASS" if el < 30 else "FAIL(耗时%.0f秒,没兜住)" % el

    def case_parts_written():
        """三件零件状态都要落到盘上。执行段必须真造出一份本轮结果，
        否则主巢会正确地判 NO_RESULT——那测的就是空盘，不是落盘。"""
        fk = fake(os.path.join(tmp, "fake_stack.py"), FAKE_STACK)
        rep = orchestrate(None, None, 1, 30, use_watchdog=False,
                          stub_stack=[py, fk], log=lambda *a: None,
                          runs_dir=os.path.join(tmp, "_results", "runs"))
        ids = {p["id"] for p in rep["parts"]}
        return "PASS" if {"WATCHDOG", "STACK", "REVIEWER"} <= ids else "FAIL(%s)" % ids

    cases = [
        ("执行段是死循环 → 监察掐断，主巢不陪挂", "PASS", case_watchdog_kills_zombie),
        ("关掉监察 → hub 自己的超时也得兜住", "PASS", case_no_watchdog_would_hang_but_timeout),
        ("三件零件状态都要落到盘上", "PASS", case_parts_written),
    ]
    print("=" * 64)
    print("HUB 主巢自测：它自己不干活，但必须保证不死在里面")
    print("=" * 64)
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
    print("-" * 64)
    print("SELFTEST=%d/%d" % (ok, total))
    print("HUB_SELFTEST=%s" % ("PASS" if ok == total else "FAIL"))
    return 0 if ok == total else 1


def main():
    ap = argparse.ArgumentParser(description="主巢：调度三件零件，自己不干活")
    ap.add_argument("cmd", choices=["run", "selftest", "status"])
    ap.add_argument("--root", default=None)
    ap.add_argument("--team", default=None)
    ap.add_argument("--max-rounds", type=int, default=DEFAULT_MAX_ROUNDS)
    ap.add_argument("--max-sec", type=int, default=DEFAULT_MAX_SEC)
    ap.add_argument("--no-watchdog", action="store_true")
    a = ap.parse_args()

    if a.cmd == "selftest":
        return selftest()

    if a.cmd == "status":
        rep = load_json(PARTS_FILE, None)
        if not rep:
            print("还没跑过：%s" % PARTS_FILE)
            print("HUB_STATUS=NEVER")
            return 3
        print("=" * 64)
        print("主巢状态（%s）" % rep.get("at"))
        print("=" * 64)
        for p in rep.get("parts") or []:
            print("[%-8s] %-8s %s" % (p["state"], p["name"], p["detail"]))
        print("-" * 64)
        print("HUB_VERDICT=%s" % rep.get("verdict"))
        print("ROUNDS=%s" % rep.get("rounds"))
        return 0 if rep.get("verdict") == "DONE" else 1

    rep = orchestrate(a.root, a.team, a.max_rounds, a.max_sec, not a.no_watchdog)

    print("=" * 64)
    for p in rep["parts"]:
        print("[%-8s] %-8s %s" % (p["state"], p["name"], p["detail"]))
    print("-" * 64)
    print("HUB_VERDICT=%s" % rep["verdict"])
    print("HUB_ROUNDS=%s" % rep["rounds"])
    print("HUB_PARTS=%s" % PARTS_FILE)

    if rep["verdict"] == "DONE":
        return 0
    if rep["verdict"] in ("HUMAN_REQUIRED", "STOP_NO_PROGRESS", "STOP_MAX_ROUNDS"):
        return 2
    return 1


if __name__ == "__main__":
    import _lib as L
    sys.exit(L.main_guard(main, "hub"))
