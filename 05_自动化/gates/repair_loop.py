# -*- coding: utf-8 -*-
"""repair_loop.py —— 无人值守返工闭环

一句话：跑闸 → 不过就把待修单交给执行体 → 它改完再跑 → 一直到过、锁死或超限。

与 workflow.py 的分工：
  workflow.py 管"一次提交怎么判、几次不过锁死"；
  这里管"判不过之后谁去改、改完什么时候再跑"。
  闸门的结论仍然只有 workflow 出，这个文件不判通过、不放行。

退出码：
  0 通过
  2 锁死（workflow 判的，改过也不放）
  4 同一份答案又推了一遍 / 执行体两轮都没动盘
  5 环境失败（没配执行体、超时、跑不起来）
  6 执行体动了禁区（闸门 / 交付区 / 台账 / 外锚）
  7 轮数用完还没过
  1 其它没料可修的中止

默认最多 3 轮、总超时 1800 秒。任何异常都记 env_failed，不伪装成功。
"""
import argparse
import datetime as dt
import io
import json
import os
import subprocess
import sys
sys.dont_write_bytecode = True
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import agent_adapter as AA      # noqa: E402
import integrity as I          # noqa: E402
import workflow as W            # noqa: E402

LOOP_VERSION = "1.0.0"
NO_CHANGE_NOTE = (
    "上一轮你一个字节都没改就把东西推回去了。这一轮必须动盘上的东西："
    "按上面的清单真改，改完自己看清改了哪几个文件。一个字不改再推，会被直接拒收。"
)


def _now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ns(a):
    """指纹要的那个参数壳，只带她要看的那几项。"""
    return type("NS", (), {
        "root": a.root, "run_dir": a.run_dir, "task": a.task,
        "target": a.target or [], "receipt": a.receipt, "doc": a.doc,
        "repo": a.repo, "cards_manifest": a.cards_manifest, "card_root": a.card_root,
        "task_type": a.task_type, "touches_db": a.touches_db, "db": a.db or [],
    })()


class EnvFailure(Exception):
    """环境算不出来：不是"没有变化"，是不能判断。"""


def _fp(a):
    """重算提交指纹。算不出来必须抛。

    原来算不出来返回空串，而空串在下游被当成"没变"：
    「算不出来」和「确实没变」走同一个分支，重推就检不出来了。
    """
    try:
        fp, _items = W.submission_fingerprint(_ns(a))
    except Exception as e:
        raise EnvFailure("算不出提交指纹（%s: %s）。算不出不等于没变："
                         "这一轮没法判重推，停。" % (type(e).__name__, e))
    if not fp:
        raise EnvFailure("提交指纹算出来是空的。空指纹没法比对，停。")
    return fp


def wf_cmd(a, rid):
    wf = a.wf or os.path.join(HERE, "workflow.py")
    cmd = [sys.executable, wf, "run", "--root", a.root, "--run-id", rid,
           "--max-attempts", str(a.max_attempts)]
    if a.task:
        cmd += ["--task", a.task]
    if a.run_dir:
        cmd += ["--run-dir", a.run_dir]
    for t in (a.target or []):
        cmd += ["--target", t]
    for k, v in (("--receipt", a.receipt), ("--doc", a.doc), ("--repo", a.repo),
                 ("--cards-manifest", a.cards_manifest), ("--card-root", a.card_root)):
        if v:
            cmd += [k, v]
    for d in (a.db or []):
        cmd += ["--db", d]
    if a.task_type:
        cmd += ["--task-type", a.task_type]
    if a.touches_db:
        cmd += ["--touches-db"]
    if a.anchor:
        cmd += ["--anchor", a.anchor]
    return cmd


def _call(cmd, timeout, extra_env=None):
    # 2026-12-13 阶段02：子进程环境按次显式传入，不再靠进程级 os.environ 中转。
    # extra_env 为 None 时继承父进程（生产路径行为不变）。
    env = None
    if extra_env:
        env = dict(os.environ)
        env.update(extra_env)
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=max(30, int(timeout)),
                           env=env)
        out = (r.stdout or b"").decode("utf-8", "replace") + \
              (r.stderr or b"").decode("utf-8", "replace")
        return r.returncode, out
    except subprocess.TimeoutExpired:
        return 5, "跑 workflow 超时"
    except Exception as e:
        return 5, "workflow 起不来：%s" % e


def repair_run(a):
    rid = a.run_id or dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    a.run_dir = a.run_dir or os.path.join(a.root, "run")
    runs_root = a.runs_root or W.RUNS_ROOT
    base = os.path.join(runs_root, rid)
    os.makedirs(base, exist_ok=True)
    ticket = os.path.join(base, "fix_ticket.json")
    # 2026-12-12：默认草稿区必须按 run_id 分开。原来默认是 STAGING_ROOT 本身，
    # 于是每一轮每一单的草稿全堆在同一个目录里：上一次的残留能被当成这一次的产出，
    # 执行体也能顺手改上一单的现场。
    _stage = getattr(a, "staging", "") or os.path.join(W.STAGING_ROOT, rid)
    allow = [p for p in (a.allow or "").split(";") if p.strip()] or [a.root, _stage]

    log = {"loop_version": LOOP_VERSION, "run_id": rid, "root": a.root,
           "max_rounds": a.max_rounds, "max_attempts": a.max_attempts,
           "timeout_sec": a.timeout, "started": _now(), "rounds": [],
           "final_rc": None, "result": "", "reason": "",
           "anchor": getattr(a, "anchor", "") or I.ANCHOR,
           "staging": _stage,
           "sandbox": "程序层隔离：执行体只能改 allow 列出的目录，碰禁区一律拒；"
                      "物理隔离（独立账号 + ACL）未做"}
    deadline = time.time() + a.timeout
    rc, reason = 1, "没有开始"

    for rnd in range(1, a.max_rounds + 1):
        left = deadline - time.time()
        if left <= 0:
            rc, reason = 5, "总超时（%d 秒）" % a.timeout
            break
        # 2026-12-13 阶段02 收口：第三参只在真有按次环境时传，
        # 否则照旧两参调用——red_p1 用两参假函数顶替 _call，不能被多塞一个参数。
        _env = getattr(a, "_wf_env", None)
        if _env:
            wrc, out = _call(wf_cmd(a, rid), left, _env)
        else:
            wrc, out = _call(wf_cmd(a, rid), left)
        rec = {"round": rnd, "wf_rc": wrc, "at": _now()}
        log["rounds"].append(rec)
        with io.open(os.path.join(base, "%s_round%02d.log" % (rid, rnd)), "w",
                     encoding="utf-8") as f:
            f.write(out)
        if wrc == 0:
            rc, reason = 0, "通过"
            break
        if wrc == 2:
            rc, reason = 2, "锁死（workflow 判的，改过也不放行）"
            break
        if wrc == 4:
            rc, reason = 4, "同一份答案又推了一遍，被拒"
            break
        if wrc not in (1, 3):
            rc, reason = 5, "workflow 返回 %d，不是能修的状态" % wrc
            break

        # 不过 → 交给执行体改
        try:
            fp0 = _fp(a)
        except EnvFailure as e:
            rc, reason = 5, "环境失败：%s" % e
            break
        stage = _stage
        rep = AA.repair(ticket, rnd, a.run_dir, a.root, allow,
                        cmd_override=a.agent_cmd, dry=a.dry, note="",
                        staging=stage, staging_root=W.STAGING_ROOT)
        rec.update({"adapter": rep["status"], "changed": len(rep["changed_files"]),
                    "adapter_reason": rep["reason"]})
        if rep["status"] == "env_failed":
            rc, reason = 5, rep["reason"]
            break
        if rep["status"] == "forbidden_change":
            rc, reason = 6, rep["reason"]
            break
        try:
            fp1 = _fp(a)
        except EnvFailure as e:
            rc, reason = 5, "环境失败：%s" % e
            break
        rec["fp_changed"] = (fp0 != fp1)
        if rep["status"] == "no_change":
            # 执行体一个字节都没改：这才是「同一份答案再推」，直接拒
            rc, reason = 4, "执行体没动盘上的东西 —— 同一份答案再推，拒"
            break
        if fp0 == fp1:
            # 盘上确实改了、提交指纹没变：改动落在指纹覆盖范围之外，不是重推。
            # 重推只由上面的 no_change 判；这一轮交给下一轮 workflow 重判。
            rec["fp_out_of_scope"] = True
            rec["fp_out_of_scope_note"] = (
                "盘上有改动、提交指纹没变：改动在指纹覆盖范围外，不算重推，"
                "交给下一轮 workflow 重判")
    else:
        rc, reason = 7, "轮数用完（%d 轮）还没过" % a.max_rounds

    log.update({"finished": _now(), "final_rc": rc, "reason": reason})
    log["result"] = {0: "PASS", 2: "LOCKED", 4: "REJECT_DUPLICATE",
                     5: "ENV_FAILED", 6: "FORBIDDEN_CHANGE", 7: "ROUNDS_EXHAUSTED"}.get(
        rc, "ABORTED")
    os.makedirs(base, exist_ok=True)
    with io.open(os.path.join(base, "loop_result.json"), "w", encoding="utf-8") as f:
        json.dump(log, f, ensure_ascii=False, indent=2)
    print("LOOP_RESULT=%s" % log["result"])
    print("REASON=%s" % reason)
    print("ROUNDS=%d" % len(log["rounds"]))
    print("LOOP_EXIT=%d" % rc)
    return rc


# ---------------------------------------------------------------- 自测
def selftest():
    d = tempfile.mkdtemp(prefix="alita_loop_st_")
    checks = []

    fake = os.path.join(d, "fake_wf.py")
    with io.open(fake, "w", encoding="utf-8") as f:
        f.write(
            "# -*- coding: utf-8 -*-\n"
            "import json, os, sys\n"
            "seq = os.environ.get('WF_SEQ', '0').split(',')\n"
            "st = os.environ.get('WF_STATE')\n"
            "n = 0\n"
            "if st and os.path.isfile(st):\n"
            "    n = int(open(st).read().strip() or 0)\n"
            "rc = int(seq[min(n, len(seq) - 1)])\n"
            "if st:\n"
            "    open(st, 'w').write(str(n + 1))\n"
            "tk = os.environ.get('WF_TICKET')\n"
            "if rc in (1, 3) and tk:\n"
            "    os.makedirs(os.path.dirname(tk), exist_ok=True)\n"
            "    json.dump({'ticket_id': 'ST', 'items': [\n"
            "        {'gate': 'g2_repo', 'why': '自测假闸说不过', 'fix': '改 src/a.py'}]},\n"
            "        open(tk, 'w', encoding='utf-8'), ensure_ascii=False)\n"
            "print('FAKE_WF rc=%d' % rc)\n"
            "sys.exit(rc)\n")

    def agent(script, tag):
        p = os.path.join(d, "ag_%s.py" % tag)
        with io.open(p, "w", encoding="utf-8") as f:
            f.write(script)
        # 执行体命令只认数组：拼成一整条字符串会被 shell 按 & | > 切开
        return [sys.executable, p, "{prompt}", "{root}"]

    STILL = "# -*- coding: utf-8 -*-\nimport sys\nprint('依然什么都没改')\n"
    EDIT = ("# -*- coding: utf-8 -*-\n"
            "import io, os, sys\n"
            "root = sys.argv[2]\n"
            "io.open(os.path.join(root, 'src', 'a.py'), 'w', encoding='utf-8').write('ok\\n')\n"
            "print('改完了')\n")

    def mk(tag):
        root = os.path.join(d, tag, "root")
        os.makedirs(os.path.join(root, "src"), exist_ok=True)
        with io.open(os.path.join(root, "src", "a.py"), "w", encoding="utf-8") as f:
            f.write("bad\n")
        os.makedirs(os.path.join(root, "run"), exist_ok=True)
        return root

    def args(root, tag, **kw):
        base = {"root": root, "run_id": "R_" + tag, "task": None,
                "run_dir": os.path.join(root, "run"), "target": [],
                "receipt": None, "doc": None, "repo": None, "cards_manifest": None,
                "card_root": None, "db": [], "task_type": "code", "touches_db": False,
                "max_attempts": 3, "max_rounds": 3, "timeout": 120, "allow": "",
                "agent_cmd": "", "dry": False, "runs_root": os.path.join(d, tag, "runs"),
                "wf": fake, "anchor": os.path.join(d, tag, "anchor.json"),
                "staging": os.path.join(d, tag, "stage")}
        base.update(kw)
        return type("A", (), base)()

    # 假 workflow 把收到的参数写进一个文件，用来核 --anchor 有没有真传
    echo = os.path.join(d, "argv_seen.txt")
    with io.open(fake, "w", encoding="utf-8") as f:
        f.write(
            "# -*- coding: utf-8 -*-\n"
            "import json, os, sys\n"
            "open(os.environ['WF_ARGV'], 'w', encoding='utf-8').write(' '.join(sys.argv))\n"
            "open(os.environ['WF_ARGV'] + '.env.json', 'w', encoding='utf-8').write(\n"
            "    json.dumps({k: os.environ.get(k) for k in\n"
            "                ('WF_SEQ', 'WF_STATE', 'WF_TICKET')}, ensure_ascii=False))\n"
            "seq = os.environ.get('WF_SEQ', '0').split(',')\n"
            "st = os.environ.get('WF_STATE')\n"
            "n = 0\n"
            "if st and os.path.isfile(st):\n"
            "    n = int(open(st).read().strip() or 0)\n"
            "rc = int(seq[min(n, len(seq) - 1)])\n"
            "if st:\n"
            "    open(st, 'w').write(str(n + 1))\n"
            "tk = os.environ.get('WF_TICKET')\n"
            "if rc in (1, 3) and tk:\n"
            "    os.makedirs(os.path.dirname(tk), exist_ok=True)\n"
            "    json.dump({'ticket_id': 'ST', 'items': [\n"
            "        {'gate': 'g2_repo', 'why': '自测假闸说不过', 'fix': '改 src/a.py'}]},\n"
            "        open(tk, 'w', encoding='utf-8'), ensure_ascii=False)\n"
            "print('FAKE_WF rc=%d' % rc)\n"
            "sys.exit(rc)\n")
    def mk_env(seq, ticket, state):
        """每轮子进程要看到的环境：显式字典，不经过 os.environ。"""
        return {"WF_ARGV": echo, "WF_SEQ": seq, "WF_TICKET": ticket, "WF_STATE": state}

    _last = {}

    def run1(tag, seq, acmd, **kw):
        root = mk(tag)
        rr = os.path.join(d, tag, "runs")
        st = os.path.join(d, tag, "cnt.txt")
        for p in (st,):
            if os.path.isfile(p):
                os.remove(p)
        a = args(root, tag, agent_cmd=acmd, **kw)
        a._wf_env = mk_env(seq, os.path.join(rr, "R_" + tag, "fix_ticket.json"), st)
        rc = repair_run(a)
        try:
            _last[tag] = json.load(io.open(os.path.join(rr, "R_" + tag, "loop_result.json"),
                                           encoding="utf-8"))
        except Exception as e:
            _last[tag] = {"_read_error": "%s: %s" % (type(e).__name__, e)}
        return rc

    def chk(name, tag, got, want):
        """判一次并记下实际值。失败时打出期望/实际/reason/每轮 wf_rc 与时间，
        让 _run_all_selftest.py 的 [判错!] 收集逻辑能看见现场（阶段02 第 2、3 条）。"""
        good = (got == want)
        checks.append((name, good))
        if good:
            return
        info = _last.get(tag) or {}
        rounds = info.get("rounds") or []
        brief = " | ".join(
            "r%s wf_rc=%s at=%s adapter=%s changed=%s"
            % (x.get("round"), x.get("wf_rc"), x.get("at"),
               x.get("adapter"), x.get("changed")) for x in rounds) or "-"
        print("[判错!] %s：期望=%r 实际=%r" % (name, want, got))
        print("[判错!]   reason=%r final_rc=%r rounds=%s"
              % (info.get("reason"), info.get("final_rc"), brief))
        print("[判错!]   现场目录=%s"
              % os.path.join(d, tag, "runs", "R_" + tag))

    chk("第一次就通过 → 0", "pass1", run1("pass1", "0", ""), 0)
    _seen = ""
    try:
        _seen = io.open(echo, encoding="utf-8").read()
    except Exception:
        _seen = ""
    checks.append(("workflow 真收到了 --anchor", "--anchor" in _seen))
    chk("不改盘 → 4（重推被拒）", "still",
        run1("still", "1", agent(STILL, "still")), 4)
    chk("真改了再跑 → 0", "fix", run1("fix", "1,0", agent(EDIT, "fix")), 0)
    chk("锁死 → 2", "lock", run1("lock", "1,2", agent(EDIT, "lock")), 2)
    chk("没配执行体 → 5", "noagent", run1("noagent", "1", "", dry=True), 5)
    chk("workflow 返回怪码 → 5", "weird", run1("weird", "9", agent(EDIT, "weird")), 5)

    # 不传 --staging：必须落到 STAGING_ROOT/<run_id>，不是整块 STAGING_ROOT
    try:
        _r = mk("dstg")
        _rr = os.path.join(d, "dstg", "runs")
        _a = args(_r, "dstg", agent_cmd="")
        _a.staging = ""
        _a._wf_env = mk_env("0", os.path.join(_rr, "R_dstg", "fix_ticket.json"),
                            os.path.join(d, "dstg", "cnt2.txt"))
        _rc_d = repair_run(_a)
        _got = ""
        try:
            _doc = json.load(io.open(os.path.join(_rr, "R_dstg", "loop_result.json"),
                                     encoding="utf-8"))
            _got = (_doc.get("staging") or "").replace("\\", "/")
        except Exception:
            _got = ""
        checks.append(("不传 staging 时落到 STAGING_ROOT/<run_id>",
                       _rc_d == 0 and _got.endswith("/R_dstg")))
    except Exception as e:
        checks.append(("不传 staging 时落到 STAGING_ROOT/<run_id>", False))
        print("  （默认 staging 这条自己炸了：%s）" % e)

    # allow 越界：没声明过的外部目录不许进 allow
    _out = os.path.join(d, "outside_ws")
    os.makedirs(_out, exist_ok=True)
    chk("allow 含未声明外部目录 → 6", "outside",
        run1("outside", "1", agent(EDIT, "outside"), allow=_out), 6)

    # 他组 stage：另一个 run 的草稿目录不在 allow 里，碰了必须拒
    import workflow as _W
    _old_sr = _W.STAGING_ROOT
    _sr = os.path.join(d, "stage_root")
    _oth = os.path.join(_sr, "R_OTHER")
    os.makedirs(_oth, exist_ok=True)
    OTHER = ("# -*- coding: utf-8 -*-\n"
             "import io, os, sys\n"
             "io.open(os.path.join(r'%s', 'x.txt'), 'w', encoding='utf-8').write('x\\n')\n"
             % _oth.replace("\\", "\\\\"))
    try:
        _W.STAGING_ROOT = _sr
        chk("改他组 stage → 6", "other",
            run1("other", "1", agent(OTHER, "other"),
                 staging=os.path.join(_sr, "R_other")), 6)
    except Exception as e:
        checks.append(("改他组 stage → 6", False))
        print("  （他组 stage 这条自己炸了：%s）" % e)
    finally:
        _W.STAGING_ROOT = _old_sr

    # 执行体碰禁区 → 6（用自测自己的禁区，不去碰真闸门）
    forbid = os.path.join(d, "forbid")
    os.makedirs(forbid, exist_ok=True)
    with io.open(os.path.join(forbid, "a.txt"), "w", encoding="utf-8") as f:
        f.write("x\n")
    BAD = ("# -*- coding: utf-8 -*-\n"
           "import io, os, sys\n"
           "io.open(os.path.join(r'%s', 'a.txt'), 'w', encoding='utf-8').write('hacked\\n')\n"
           % forbid.replace("\\", "\\\\"))
    old_fs = AA.forbidden_spots
    try:
        AA.forbidden_spots = lambda: [("自测禁区", forbid)]
        chk("执行体改禁区 → 6", "bad", run1("bad", "1", agent(BAD, "bad")), 6)
    finally:
        AA.forbidden_spots = old_fs

    # 结果文件真的落盘
    lp = os.path.join(d, "pass1", "runs", "R_pass1", "loop_result.json")
    ok_file = os.path.isfile(lp)
    if ok_file:
        with io.open(lp, "r", encoding="utf-8") as f:
            doc = json.load(f)
        ok_file = doc.get("result") == "PASS" and doc.get("final_rc") == 0
    checks.append(("loop_result.json 落盘且 result=PASS", ok_file))

    # ---- 父环境隔离：每轮子进程只看到本轮参数（2026-12-13 阶段02 新增）
    _keys = ("WF_SEQ", "WF_STATE", "WF_TICKET", "WF_ARGV")
    _parent_before = {k: os.environ.get(k) for k in _keys}
    run1("envA", "0", "")
    try:
        _seenA = json.load(io.open(echo + ".env.json", encoding="utf-8"))
    except Exception as e:
        _seenA = {"_err": "%s: %s" % (type(e).__name__, e)}
    run1("envB", "9", agent(EDIT, "envB"))
    try:
        _seenB = json.load(io.open(echo + ".env.json", encoding="utf-8"))
    except Exception as e:
        _seenB = {"_err": "%s: %s" % (type(e).__name__, e)}
    chk("子进程只看本轮参数（A 轮 seq=0）", "envA",
        (_seenA.get("WF_SEQ"), _seenA.get("WF_STATE")),
        ("0", os.path.join(d, "envA", "cnt.txt")))
    chk("子进程只看本轮参数（B 轮 seq=9）", "envB",
        (_seenB.get("WF_SEQ"), _seenB.get("WF_STATE")),
        ("9", os.path.join(d, "envB", "cnt.txt")))
    chk("父进程环境未被子进程参数污染", "-",
        {k: os.environ.get(k) for k in _keys}, _parent_before)

    print("=" * 70)
    print("REPAIR_LOOP %s 自测" % LOOP_VERSION)
    print("=" * 70)
    ok = 0
    for name, good in checks:
        ok += 1 if good else 0
        print("[%s] %s" % ("OK  " if good else "判错!", name))
    print("-" * 70)
    print("LOOP_SELFTEST=%d/%d" % (ok, len(checks)))
    print("SELFTEST_RESULT=%s" % ("PASS" if ok == len(checks) else "FAIL"))
    return 0 if ok == len(checks) else 1


def main():
    ap = argparse.ArgumentParser(description="无人值守返工闭环：跑闸 → 叫人改 → 改完再跑")
    ap.add_argument("cmd", nargs="?", default="run", choices=["run", "selftest"])
    ap.add_argument("--root", default="")
    ap.add_argument("--run-id", default="")
    ap.add_argument("--run-dir", default=None)
    ap.add_argument("--task", default=None)
    ap.add_argument("--target", action="append", default=[])
    ap.add_argument("--receipt", default=None)
    ap.add_argument("--doc", default=None)
    ap.add_argument("--repo", default=None)
    ap.add_argument("--cards-manifest", default=None)
    ap.add_argument("--card-root", default=None)
    ap.add_argument("--db", action="append", default=[])
    ap.add_argument("--task-type", default=None)
    ap.add_argument("--touches-db", action="store_true")
    ap.add_argument("--max-attempts", type=int, default=3)
    ap.add_argument("--max-rounds", type=int, default=3)
    ap.add_argument("--timeout", type=int, default=1800, help="总超时秒数，默认 1800")
    ap.add_argument("--allow", default="", help="执行体允许改的目录，分号分隔")
    ap.add_argument("--agent-cmd", default="", help="临时覆盖执行体命令")
    ap.add_argument("--dry", action="store_true", help="只出待修单和提示词，不真调执行体")
    ap.add_argument("--runs-root", default="")
    ap.add_argument("--wf", default="", help="workflow.py 路径（自测用）")
    ap.add_argument("--anchor", default="")
    ap.add_argument("--staging", default="", help="草稿区（执行方可写）")
    a = ap.parse_args()
    if a.cmd == "selftest":
        return selftest()
    if not a.root:
        print("缺 --root：不知道在哪个项目上跑")
        return 3
    if not a.anchor:
        a.anchor = I.ANCHOR
    # 2026-12-12：这里原来把默认草稿区设成 STAGING_ROOT 本身，
    # 于是 repair_run 里"按 run_id 分开"那段永远走不到 —— 每一单的草稿
    # 全堆在同一个目录：上一单的残留能被当成这一单的产出，执行体也能顺手改上一单的现场。
    # 留空，由 repair_run 按 W.STAGING_ROOT/<run_id> 拼。
    return repair_run(a)


if __name__ == "__main__":
    import _lib as L
    sys.exit(L.main_guard(main, "repair_loop"))
