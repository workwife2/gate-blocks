# -*- coding: utf-8 -*-
"""fixloop.py —— 【仅兼容保留 · 不是主流程】

状态（2026-12-11）：本文件保留只为兼容旧的会话目录与旧自测，**不再作为返工闭环的入口**。
   返工闭环（跑闸 → 交待修单 → 执行体改 → 重跑 → 同答案重推即拒 → 到上限停机）
   现在由 repair_loop.py + agent_adapter.py 承担，闸门结论仍只由 workflow.py 出。
   两边维护同一件事就会各存一套状态、互相打架，所以在这里划死：新流程不要调本文件。
   本文件不删，是因为它还在 integrity 签名清单与 _run_all_selftest.py 里，删了要连带重签重算。

原说明（保留）
---
fixloop.py —— 闸门不通过之后：谁跟进、修到什么程度算完、同一个答案不许推第二遍。

两个问题（2026-12-10 提的）：
  一、闸门能报不通过，但报完之后谁去改、改到通过为止？没人管，闸门就只是个报警器。
  二、允许不停重推的话，同一个答案反复送进去，永远不通过也永远不锁死，这就是死循环。

机制一 · 跟进修复闭环
  FAIL / NOT_SETUP
    → 自动出 fix_ticket.json（哪块闸、为什么不过、要改哪个文件、什么证据才算过）
    → 修复方去改
    → 再提交
    → PASS 收工；仍不过就下一轮；到上限直接 LOCKED，必须人带理由解锁

机制二 · 同指纹二次提交拦截（link 文件）
  每次提交算一个实质内容指纹：
      fp = sha256( 被核对象逐个哈希或 MISSING + 各闸门脚本哈希 )
  指纹相同 = 盘上被核的东西一个字没变 = 这一遍跑多少次结果必然一样。
  所以同指纹二次提交直接 REJECT_DUPLICATE：不跑闸门、不计尝试次数、不放行。
  这不是靠劝，是输入哈希一样，输出被算死了。

link 文件：_results\\fixsessions\\<会话>\\fixloop_link.json
  把 指纹 → 结论 → 下一轮 串成一条不能跳步的链，每轮记 prev，
  重复提交在链上就是一条 REJECT_DUPLICATE，一眼能看见。

退出码：0 通过 / 1 待修 / 2 锁死 / 4 重复提交被拒
"""
import argparse
import datetime as dt
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib as L

HERE = os.path.dirname(os.path.abspath(__file__))
RES = os.path.join(HERE, "_results")
SESSIONS = os.path.join(RES, "fixsessions")
CURRENT = os.path.join(RES, "CURRENT_FIXSESSION.json")
LEDGER = os.path.join(RES, "submission_ledger.json")

CLOSED, NEEDS, LOCKED, DUP = "CLOSED_PASS", "NEEDS_FIX", "LOCKED", "REJECT_DUPLICATE"
EXIT = {CLOSED: 0, NEEDS: 1, LOCKED: 2, DUP: 4}

SKIP_DIR = {".git", "__pycache__", "_results", "node_modules", ".venv", "logs", "work", "dist", "build"}
SKIP_EXT = {".pyc", ".log", ".db-wal", ".db-shm", ".tmp"}
PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"'<>|*?]+")
TRIM = ".,;:，。；：、）)]}】》\"'"

# 闸门脚本自身也进指纹：改了判据就得重判，但要留痕说清是判据变了
GATE_FILES = ["g1_start.py", "g2_repo.py", "g3a_commit.py", "g3b_ref.py",
              "g4_current.py", "g5_flow.py", "g6_handoff.py", "g7_data.py",
              "runner.py", "_lib.py"]


# ---------------------------------------------------------------- 指纹
def _walk(d, lim=300):
    out = []
    for base, dirs, files in os.walk(d):
        dirs[:] = [x for x in dirs if x not in SKIP_DIR]
        for n in sorted(files):
            if os.path.splitext(n)[1].lower() in SKIP_EXT:
                continue
            out.append(os.path.join(base, n))
            if len(out) >= lim:
                return out
    return out


def _item(p):
    """一个被核对象的指纹条目。缺失用 MISSING 占位——补上了指纹就变，这是补料类失败的出路。"""
    p = os.path.normpath(p)
    if not os.path.exists(p):
        return "%s|MISSING" % p
    if os.path.isdir(p):
        fs = _walk(p)
        h = hashlib.sha256()
        for f in fs:
            h.update(("%s|%s\n" % (os.path.relpath(f, p), L.sha256_file(f))).encode("utf-8"))
        return "%s|DIR|%d|%s" % (p, len(fs), h.hexdigest())
    return "%s|%s" % (p, L.sha256_file(p))


def fingerprint(paths):
    items = sorted(set(_item(p) for p in paths))
    fp = hashlib.sha256("\n".join(items).encode("utf-8")).hexdigest()
    return fp, items


def scan_tree(root, lim=400):
    """把项目树本身收进指纹，不依赖上一轮的结果文件有没有写 inputs。

    2026-12-10 修：闸门报 NOT_SETUP 时 inputs 往往是空的，只靠它捞，
    指纹就退化成「闸门脚本的哈希」——盘上改没改都一个样，
    于是同一份答案反复推、每次都算「新提交」。这就是那道缝。
    """
    out = []
    root = os.path.abspath(root)
    for base, dirs, files in os.walk(root):
        rel = os.path.relpath(base, root)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if depth > 3:
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if d not in SKIP_DIR]
        for n in sorted(files):
            if os.path.splitext(n)[1].lower() in SKIP_EXT:
                continue
            out.append(os.path.join(base, n))
            if len(out) >= lim:
                return out
    return out


def collect_watch(base, extras, root=None):
    """被核对象 = ① 上一轮结果里声明的 inputs ② 项目树 ③ 闸门脚本 ④ 额外指定。"""
    paths = set(extras or [])
    seen_inputs = 0
    for f in glob.glob(os.path.join(base, "**", "*_result.json"), recursive=True):
        r, _ = L.read_json(f)
        if not r:
            continue
        for v in (r.get("inputs") or {}).values():
            if isinstance(v, str) and (PATH_RE.search(v) or "/" in v or "\\" in v):
                paths.add(v.strip(TRIM))
                seen_inputs += 1
        blob = " ".join(r.get("reasons") or [])
        for m in PATH_RE.findall(blob):
            paths.add(m.strip(TRIM))
    if root and os.path.isdir(root):
        paths.update(scan_tree(root))
    for g in GATE_FILES:
        p = os.path.join(HERE, g)
        if os.path.exists(p):
            paths.add(p)
    return sorted(paths), seen_inputs


# ---------------------------------------------------------------- 台账与链
def load(path, default):
    r, _ = L.read_json(path)
    return r if isinstance(r, dict) else default


def save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def ledger_get(target):
    led = load(LEDGER, {"spec": "submission-ledger/1", "entries": []})
    return led, [e for e in led.get("entries", []) if e.get("target") == target]


def ledger_add(fp, target, session, verdict, note=""):
    led, _ = ledger_get(target)
    led["entries"].append({"fp": fp, "target": target, "session": session,
                           "verdict": verdict, "at": L.now_str(), "note": note})
    save(LEDGER, led)


# ---------------------------------------------------------------- 修复票
def build_ticket(base, results, root, note=""):
    """把失败翻成一张能照着做的待修单。"""
    items = []
    for r in results:
        if r.get("verdict") == L.PASS:
            continue
        reasons = r.get("reasons") or []
        items.append({
            "gate": r.get("gate"),
            "desc": r.get("desc", ""),
            "verdict": r.get("verdict"),
            "kind": "SETUP" if r.get("verdict") == L.NOT_SETUP else "FIX",
            "why": reasons[:5],
            "改什么": ("这一块还没接入或材料没备齐，先补料/接机制，不是改代码能解决的。"
                       if r.get("verdict") == L.NOT_SETUP else
                       "按上面 why 逐条改盘上的事实，改完再提交；只改措辞不算改。"),
            "什么证据才算过": "重跑同一块闸，gate_result.json 里 verdict=PASS 且 exit_code=0 且进程退出码 0",
        })
    ticket = {"spec": "fix-ticket/1", "at": L.now_str(), "root": root,
              "pipeline": os.path.join(base, "pipeline_result.json"),
              "open_count": len(items), "note": note, "items": items}
    p = os.path.join(base, "fix_ticket.json")
    save(p, ticket)
    return ticket, p


def run_pipeline(root, phase, base, runner_cmd=None):
    """跑一遍闸门链，回 (results, 说明)。认结果只认落盘的那份。"""
    pdir = os.path.join(base, "pipeline")
    os.makedirs(pdir, exist_ok=True)
    if runner_cmd:
        cmd = list(runner_cmd)
    else:
        cmd = [sys.executable, os.path.join(HERE, "runner.py")]
    cmd += ["run", "--root", root, "--phase", phase, "--out", pdir, "--keep-going"]
    try:
        r = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=1800)
        rc, out = r.returncode, (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return [], "闸门链跑不起来：%s" % e, pdir

    pf = os.path.join(pdir, "pipeline_result.json")
    pr, err = L.read_json(pf)
    if not pr:
        return [], "没落 pipeline_result.json（只打印不算数）：%s" % (err or "无"), pdir
    res = pr.get("results") or []
    if not res:
        return [], "pipeline_result.json 里一条闸门结果都没有", pdir
    return res, "", pdir


# ---------------------------------------------------------------- 主流程
def do_run(root, phase="start", max_attempts=3, extras=None,
           runner_cmd=None, base=None, note="", force_new=False, quiet=False):
    root = os.path.abspath(root)
    # 2026-12-10 修：去重键不能带阶段。带阶段等于每个阶段各一条链，
    # 换个阶段推同一份答案就绕过了重复检查——00:44 start 与 00:46 close
    # 指纹都是 293c110b、两次都放行，漏的就是这道缝。
    target = root
    cur = load(CURRENT, {})

    new_session = force_new or (not cur.get("session")) or cur.get("state") == CLOSED
    sid = dt.datetime.now().strftime("%Y%m%d_%H%M%S") if new_session else cur["session"]
    base = base or os.path.join(SESSIONS, sid)
    os.makedirs(base, exist_ok=True)
    linkf = os.path.join(base, "fixloop_link.json")
    link = load(linkf, {"spec": "fixloop-link/1", "session": sid, "chain": [],
                        "attempts": 0, "max_attempts": max_attempts, "state": "NEW"})
    if new_session:
        link = {"spec": "fixloop-link/1", "session": sid, "root": root, "phase": phase,
                "created": L.now_str(), "attempts": 0, "max_attempts": max_attempts,
                "state": "NEW", "chain": [], "unlocks": []}
    link["max_attempts"] = max_attempts

    def record(entry):
        prev = link["chain"][-1]["fp"] if link["chain"] else ""
        entry["n"] = len(link["chain"]) + 1
        entry["at"] = L.now_str()
        entry["phase"] = phase
        entry["prev"] = prev
        link["chain"].append(entry)
        save(linkf, link)
        return entry

    # —— 已经锁死：不许跑，除非带理由解锁
    if not new_session and link.get("state") == LOCKED:
        if not quiet:
            print("FIXLOOP_STATE=%s" % LOCKED)
            print("REASON=这个会话已经锁死（%d/%d 次都没通过），改判据或带理由解锁才能继续"
                  % (link["attempts"], link["max_attempts"]))
            print("LINK_FILE=%s" % linkf)
        return {"state": LOCKED, "attempt": link["attempts"], "fingerprint": "",
                "link": linkf, "ticket": "", "reasons": ["已锁死"]}

    # —— 算这一次提交的指纹（不跑闸门也能算：被核对象 + 闸门脚本）
    prev_base = os.path.join(base, "pipeline")
    watch, ninp = collect_watch(prev_base if os.path.isdir(prev_base) else base, extras, root)
    fp, items = fingerprint(watch)

    led, prev_same = ledger_get(target)
    hit = [e for e in prev_same if e.get("fp") == fp and e.get("verdict") != L.PASS]

    if hit and not force_new:
        prev = hit[-1]
        record({"fp": fp, "state": DUP, "verdict": "REJECTED",
                "reasons": ["与 %s 那次提交的实质内容指纹完全相同（%s）"
                            % (prev.get("at"), fp[:12]),
                            "被核的 %d 个对象一个字没变，闸门结果被算死了，重推不可能变绿"
                            % len(items)],
                "watch": len(items)})
        link["state"] = DUP
        save(linkf, link)
        save(CURRENT, {"session": sid, "state": DUP, "at": L.now_str(), "base": base})
        if not quiet:
            print("FIXLOOP_STATE=%s" % DUP)
            print("FINGERPRINT=%s" % fp)
            print("REASON=同指纹二次提交，拒绝。与 %s 那次一样，改一个字都会变。" % prev.get("at"))
            print("LINK_FILE=%s" % linkf)
        return {"state": DUP, "attempt": link["attempts"], "fingerprint": fp,
                "link": linkf, "ticket": "", "reasons": ["同指纹"]}

    # —— 真跑一遍
    results, err, pdir = run_pipeline(root, phase, base, runner_cmd)
    if err:
        record({"fp": fp, "state": NEEDS, "verdict": "FAIL", "reasons": [err]})
        link["state"] = NEEDS
        save(linkf, link)
        save(CURRENT, {"session": sid, "state": NEEDS, "at": L.now_str(), "base": base})
        if not quiet:
            print("FIXLOOP_STATE=%s" % NEEDS)
            print("REASON=%s" % err)
        return {"state": NEEDS, "attempt": link["attempts"], "fingerprint": fp,
                "link": linkf, "ticket": "", "reasons": [err]}

    bad = [r for r in results if r.get("verdict") != L.PASS]
    watch, _ = collect_watch(pdir, extras, root)
    fp, items = fingerprint(watch)

    if not bad:
        record({"fp": fp, "state": CLOSED, "verdict": "PASS", "watch": len(items)})
        link["state"] = CLOSED
        link["closed"] = L.now_str()
        save(linkf, link)
        save(CURRENT, {"session": sid, "state": CLOSED, "at": L.now_str(), "base": base})
        ledger_add(fp, target, sid, L.PASS, note)
        tk, tkp = build_ticket(base, results, root, note)
        if not quiet:
            print("FIXLOOP_STATE=%s" % CLOSED)
            print("FINGERPRINT=%s" % fp)
            print("GATES=%d 全绿" % len(results))
            print("LINK_FILE=%s" % linkf)
        return {"state": CLOSED, "attempt": link["attempts"], "fingerprint": fp,
                "link": linkf, "ticket": tkp, "reasons": []}

    # —— 不过：第二轮起才算一次修复尝试
    link["attempts"] = link.get("attempts", 0) + 1
    ledger_add(fp, target, sid, bad[0].get("verdict", L.FAIL), note)
    ticket, tkp = build_ticket(base, results, root, note)
    record({"fp": fp, "state": NEEDS, "verdict": bad[0].get("verdict"),
            "failed": [r.get("gate") for r in bad],
            "reasons": [r for r in (bad[0].get("reasons") or [])][:3],
            "watch": len(items)})

    if link["attempts"] >= link["max_attempts"]:
        link["state"] = LOCKED
        state = LOCKED
    else:
        link["state"] = NEEDS
        state = NEEDS
    save(linkf, link)
    save(CURRENT, {"session": sid, "state": state, "at": L.now_str(), "base": base})

    if not quiet:
        print("FIXLOOP_STATE=%s" % state)
        print("FIXLOOP_ATTEMPT=%d/%d" % (link["attempts"], link["max_attempts"]))
        print("FINGERPRINT=%s" % fp)
        print("GATES_FAILED=%s" % "、".join(r.get("gate") for r in bad))
        print("TICKET_FILE=%s" % tkp)
        print("REASON=这 %d 项不过，下一轮必须让至少一个被核对象变样，否则同指纹直接拒"
              % len(bad))
        print("LINK_FILE=%s" % linkf)
        print("EXIT=%d" % EXIT[state])
    return {"state": state, "attempt": link["attempts"], "fingerprint": fp,
            "link": linkf, "ticket": tkp,
            "reasons": [r for r in bad[0].get("reasons") or []]}


def do_unlock(sid=None, why=""):
    cur = load(CURRENT, {})
    sid = sid or cur.get("session")
    if not sid:
        print("没有会话可解")
        return 3
    base = os.path.join(SESSIONS, sid)
    linkf = os.path.join(base, "fixloop_link.json")
    link = load(linkf, None)
    if not link:
        print("找不到会话 %s 的 link 文件" % sid)
        return 3
    if not (why or "").strip():
        print("解锁必须写理由：--why \"为什么这次能放进去\"")
        return 3
    link.setdefault("unlocks", []).append({"at": L.now_str(), "why": why,
                                           "from": link.get("state"),
                                           "attempts": link.get("attempts")})
    link["state"] = NEEDS
    link["attempts"] = 0
    save(linkf, link)
    save(CURRENT, {"session": sid, "state": NEEDS, "at": L.now_str(), "base": base})
    print("FIXLOOP_STATE=%s（已解锁，尝试次数归零，理由已留痕）" % NEEDS)
    print("LINK_FILE=%s" % linkf)
    return 0


def do_status(sid=None):
    cur = load(CURRENT, {})
    sid = sid or cur.get("session")
    if not sid:
        print("还没有任何修复会话")
        return 3
    linkf = os.path.join(SESSIONS, sid, "fixloop_link.json")
    link = load(linkf, None)
    if not link:
        print("找不到会话 %s" % sid)
        return 3
    print("会话=%s  状态=%s  尝试=%s/%s" % (sid, link.get("state"),
                                          link.get("attempts"), link.get("max_attempts")))
    for c in link.get("chain", []):
        print("  #%-2d %-18s %-8s fp=%-14s prev=%-14s %s"
              % (c.get("n"), c.get("state"), c.get("verdict", ""),
                 (c.get("fp") or "")[:12], (c.get("prev") or "")[:12],
                 "、".join(c.get("failed") or [])))
    for u in link.get("unlocks", []):
        print("  解锁 %s 理由=%s" % (u.get("at"), u.get("why")))
    print("LINK_FILE=%s" % linkf)
    return 0


# ---------------------------------------------------------------- 自测
FAKE_RUNNER = r'''# -*- coding: utf-8 -*-
import json, os, sys
a = sys.argv[1:]
root = a[a.index("--root") + 1] if "--root" in a else "."
out = a[a.index("--out") + 1] if "--out" in a else "."
sub = os.path.join(root, "subject.txt")
good = os.path.exists(sub) and open(sub, encoding="utf-8").read().strip() == "good"
os.makedirs(out, exist_ok=True)
d = os.path.join(out, "01_fake")
os.makedirs(d, exist_ok=True)
res = {"gate": "fake", "verdict": "PASS" if good else "FAIL",
       "exit_code": 0 if good else 1,
       "reasons": [] if good else ["subject.txt 里不是 good，不过"],
       "inputs": {"subject": sub}}
with open(os.path.join(d, "fake_result.json"), "w", encoding="utf-8") as _fr:
    json.dump(res, _fr, ensure_ascii=False)
with open(os.path.join(out, "pipeline_result.json"), "w", encoding="utf-8") as _fp:
    json.dump({"results": [{"gate": "fake", "verdict": res["verdict"],
                            "reasons": res["reasons"]}]}, _fp, ensure_ascii=False)
sys.exit(0 if good else 1)
'''


def selftest():
    # 自测不许污染真实会话指针、全局台账和 _results：
    # 先把真实路径与当时的指纹拍下来，再把三个全局常量全部指向临时目录，跑完复原。
    global CURRENT, LEDGER, SESSIONS
    _keep_globals = (CURRENT, LEDGER, SESSIONS)
    _real_probe = [CURRENT, LEDGER]
    if os.path.isdir(SESSIONS):
        _real_probe += [os.path.join(SESSIONS, n) for n in sorted(os.listdir(SESSIONS))]
    _real_before = dict((p, (os.path.getmtime(p), os.path.getsize(p)))
                        for p in _real_probe if os.path.exists(p))
    d = tempfile.mkdtemp(prefix="fixloop_")
    CURRENT = os.path.join(d, "CURRENT_FIXSESSION.json")
    SESSIONS = os.path.join(d, "fixsessions")
    LEDGER = os.path.join(d, "fixledger.json")
    root = os.path.join(d, "proj")
    os.makedirs(root)
    sub = os.path.join(root, "subject.txt")
    runner = os.path.join(d, "fake_runner.py")
    with open(runner, "w", encoding="utf-8") as f:
        f.write(FAKE_RUNNER)
    cmd = [sys.executable, runner]
    cases, ok = [], 0

    def put(v):
        with open(sub, "w", encoding="utf-8") as f:
            f.write(v)

    # 1 首次提交不过 → 待修
    put("bad")
    r1 = do_run(root, "start", 3, base=os.path.join(d, "s1"), runner_cmd=cmd, quiet=True)
    cases.append(("首次提交不过 → 待修，且出了待修单",
                  r1["state"] == NEEDS and os.path.exists(r1["ticket"]), r1["state"]))

    # 2 一个字不改再推 → 拒
    r2 = do_run(root, "start", 3, base=os.path.join(d, "s1"), runner_cmd=cmd, quiet=True)
    cases.append(("一个字不改再推 → 同指纹拒掉", r2["state"] == DUP, r2["state"]))

    # 3 改了但改错方向 → 放行去跑，仍不过，尝试次数 +1
    put("bad2")
    r3 = do_run(root, "start", 3, base=os.path.join(d, "s1"), runner_cmd=cmd, quiet=True)
    cases.append(("改了一个字 → 放行重跑，仍不过则第 2 次",
                  r3["state"] == NEEDS and r3["attempt"] == 2,
                  "%s/%s" % (r3["state"], r3["attempt"])))

    # 4 改成 good → 通过
    put("good")
    r4 = do_run(root, "start", 3, base=os.path.join(d, "s1"), runner_cmd=cmd, quiet=True)
    cases.append(("改到真通过 → 收工", r4["state"] == CLOSED, r4["state"]))

    # 5 到上限锁死
    put("x1")
    do_run(root, "start", 2, base=os.path.join(d, "s2"), runner_cmd=cmd, quiet=True, force_new=True)
    put("x2")
    r5 = do_run(root, "start", 2, base=os.path.join(d, "s2"), runner_cmd=cmd, quiet=True)
    cases.append(("两次都没过 → 锁死", r5["state"] == LOCKED, "%s/%s" % (r5["state"], r5["attempt"])))

    # 6 锁死后再推一律拒
    put("x3")
    r6 = do_run(root, "start", 2, base=os.path.join(d, "s2"), runner_cmd=cmd, quiet=True)
    cases.append(("锁死后连改过的也不放行", r6["state"] == LOCKED, r6["state"]))

    # 7 换一个阶段推同一份答案 → 仍然拒（去重键不含阶段）
    put("bad")
    r7 = do_run(root, "close", 3, base=os.path.join(d, "s3"), runner_cmd=cmd, quiet=True)
    cases.append(("换阶段推同一份答案 → 同指纹仍拒", r7["state"] == DUP, r7["state"]))

    # 8 盘上被核的东西真改了 → 指纹变、放行重跑（证明拦的是「没改」不是「全拦」）
    put("good2")
    r8 = do_run(root, "close", 3, base=os.path.join(d, "s3"), runner_cmd=cmd, quiet=True)
    cases.append(("盘上改了一个字 → 指纹变、放行", r8["state"] != DUP, r8["state"]))

    changed = [p for p in _real_probe
               if (os.path.exists(p) != (p in _real_before))
               or (p in _real_before and
                   (os.path.getmtime(p), os.path.getsize(p)) != _real_before[p])]
    iso_ok = not changed
    print("=" * 66)
    print("fixloop 自测：跟进修复闭环 + 同指纹拦截")
    print("=" * 66)
    for name, good_case, got in cases:
        ok += 1 if good_case else 0
        print("[%s] %s  （实得 %s）" % ("OK  " if good_case else "不过!", name, got))
    print("-" * 66)
    print("隔离自证：%s" % ("PASS（真实会话指针、全局台账、_results 一个字没动）"
                          if iso_ok else "FAIL（动过 %s）" % changed))
    print("ISOLATION=%s" % ("PASS" if iso_ok else "FAIL"))
    print("SELFTEST=%d/%d" % (ok, len(cases)))
    print("SELFTEST_RESULT=%s" % (L.PASS if (ok == len(cases) and iso_ok) else L.FAIL))
    CURRENT, LEDGER, SESSIONS = _keep_globals
    shutil.rmtree(d, ignore_errors=True)
    return 0 if (ok == len(cases) and iso_ok) else 1


# ---------------------------------------------------------------- 入口
def main():
    ap = argparse.ArgumentParser(description="闸门失败之后的跟进修复闭环 + 同指纹拦截")
    ap.add_argument("cmd", choices=["run", "status", "unlock", "selftest"])
    ap.add_argument("--root", default=None)
    ap.add_argument("--phase", default="start",
                    choices=["start", "handoff", "submit", "close", "all"])
    ap.add_argument("--max-attempts", type=int, default=3)
    ap.add_argument("--watch", action="append", default=[],
                    help="额外纳入指纹的文件/目录，可多次给")
    ap.add_argument("--note", default="", help="这一轮改了什么，写给人看")
    ap.add_argument("--session", default=None)
    ap.add_argument("--why", default="")
    ap.add_argument("--new", action="store_true", help="强制开新会话（旧的留着不动）")
    a = ap.parse_args()

    if a.cmd == "selftest":
        return selftest()
    print("[仅兼容] fixloop.py 是旧实现，返工闭环主流程见 repair_loop.py；新流程不要调本文件。")
    if a.cmd == "status":
        return do_status(a.session)
    if a.cmd == "unlock":
        return do_unlock(a.session, a.why)

    if not a.root:
        print("缺 --root")
        return 3
    r = do_run(a.root, a.phase, a.max_attempts, a.watch, note=a.note, force_new=a.new)
    return EXIT.get(r["state"], 1)


if __name__ == "__main__":
    import _lib as L
    sys.exit(L.main_guard(main, "fixloop"))
