# -*- coding: utf-8 -*-
"""red_p1.py —— P1 六项反证测试。

规矩：修复前必须失败、修复后必须通过；不许为了让这里变绿去改断言。
每条只测一件具体的事，不是"看起来对"。
"""
import io
import json
import os
import sqlite3
import sys
import tempfile

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

CASES = []


def case(name, fn):
    try:
        good, note = fn()
    except Exception as e:
        good, note = False, "%s: %s" % (type(e).__name__, str(e)[:140])
    CASES.append((name, bool(good), note))


def _tmp(p="p1_"):
    return tempfile.mkdtemp(prefix=p)


# ---------------------------------------------------------------- 1 run_close
def t_rc_no_source():
    import run_close as RC
    fn = getattr(RC, "resolve_targets", None)
    if fn is None:
        return False, "run_close 里没有 resolve_targets"
    got, err = fn([], None)
    return (not got and err and "缺少目标库来源" in err), "got=%r err=%r" % (got, err)


def t_rc_explicit_ok():
    import run_close as RC
    fn = getattr(RC, "resolve_targets", None)
    if fn is None:
        return False, "run_close 里没有 resolve_targets"
    got, err = fn(["a.db", "b.db"], None)
    return (err is None and len(got) == 2), "got=%r err=%r" % (got, err)


def t_rc_manifest():
    import run_close as RC
    fn = getattr(RC, "resolve_targets", None)
    if fn is None:
        return False, "run_close 里没有 resolve_targets"
    d = _tmp()
    m = os.path.join(d, "t.json")
    io.open(m, "w", encoding="utf-8").write(json.dumps({"targets": ["x.db"]}))
    got, err = fn([], m)
    return (err is None and got == ["x.db"]), "got=%r err=%r" % (got, err)


def t_rc_manifest_bad():
    import run_close as RC
    fn = getattr(RC, "resolve_targets", None)
    if fn is None:
        return False, "run_close 里没有 resolve_targets"
    d = _tmp()
    m = os.path.join(d, "bad.json")
    io.open(m, "w", encoding="utf-8").write("{坏")
    got, err = fn([], m)
    return (not got and err), "坏清单竟然放行了：got=%r err=%r" % (got, err)


def t_rc_no_320():
    src = io.open(os.path.join(HERE, "run_close.py"), encoding="utf-8").read()
    hard = ("自组织_skills_3.20" in src) or ("TARGETS = [" in src and "workspace.db" in src)
    return (not hard), "run_close.py 里还写着写死的旧版本库路径"


# --------------------------------------------------------------- 2 human_sign
def t_hs_default():
    import human_sign as HS
    fn = getattr(HS, "resolve_anchor", None)
    if fn is None:
        return False, "human_sign 里没有 resolve_anchor"
    p, err = fn(None)
    return (err is None and p and os.path.isabs(p)), "p=%r err=%r" % (p, err)


def t_hs_relative():
    import human_sign as HS
    fn = getattr(HS, "resolve_anchor", None)
    if fn is None:
        return False, "human_sign 里没有 resolve_anchor"
    p, err = fn("anchor.json")
    return (p is None and err and "绝对路径" in err), "p=%r err=%r" % (p, err)


def t_hs_mismatch():
    import human_sign as HS
    fn = getattr(HS, "resolve_anchor", None)
    if fn is None:
        return False, "human_sign 里没有 resolve_anchor"
    other = os.path.join(_tmp(), "other_anchor.json")
    p, err = fn(other)
    return (p is None and err and "不一致" in err), "p=%r err=%r" % (p, err)


def t_hs_same():
    import human_sign as HS
    fn = getattr(HS, "resolve_anchor", None)
    if fn is None:
        return False, "human_sign 里没有 resolve_anchor"
    spec = getattr(HS, "SPEC_ANCHOR", None)
    if not spec:
        return False, "human_sign 里没有 SPEC_ANCHOR"
    p, err = fn(spec)
    return (err is None and os.path.normcase(p) == os.path.normcase(spec)), \
        "p=%r err=%r" % (p, err)


# -------------------------------------------------------------------- 3 issue
def _chain(events):
    d = _tmp("p1_chain_")
    ch = os.path.join(d, "handoffs")
    os.makedirs(ch)
    for i, e in enumerate(events):
        p = os.path.join(ch, "%04d_ev.json" % (i + 1))
        if isinstance(e, str):
            io.open(p, "w", encoding="utf-8").write(e)
        else:
            io.open(p, "w", encoding="utf-8").write(json.dumps(e, ensure_ascii=False))
    return ch


def _ev(seq, prev, **kw):
    from g6_handoff import event_digest
    d = {"sequence": seq, "handoff_id": "H-%04d" % seq, "from_stage": "a",
         "to_stage": "b", "actor": "t", "source_path": "s", "source_sha256": "x" * 64,
         "source_size": 1, "dest_path": "d", "dest_sha256": "y" * 64,
         "dest_size": 1, "at": "2026-12-12 00:00:00"}
    d.update(kw)
    d["prev_event_sha256"] = prev
    d["event_sha256"] = event_digest(d)
    return d


def t_is_good():
    import issue as IS
    fn = getattr(IS, "scan_chain", None)
    if fn is None:
        return False, "issue 里没有 scan_chain"
    e1 = _ev(1, "")
    e2 = _ev(2, e1["event_sha256"])
    seq, prev = fn(_chain([e1, e2]))
    return (seq == 3 and prev == e2["event_sha256"]), "seq=%r prev=%r" % (seq, prev[:12])


def t_is_badjson():
    import issue as IS
    fn = getattr(IS, "scan_chain", None)
    if fn is None:
        return False, "issue 里没有 scan_chain"
    try:
        fn(_chain(["{这不是 json"]))
    except Exception as e:
        return ("0001_ev.json" in str(e)), "抛了但没提文件名：%s" % str(e)[:100]
    return False, "坏 JSON 被当成好链跳过去了"


def t_is_dup():
    import issue as IS
    fn = getattr(IS, "scan_chain", None)
    if fn is None:
        return False, "issue 里没有 scan_chain"
    try:
        fn(_chain([_ev(1, ""), _ev(1, "")]))
    except Exception as e:
        return True, str(e)[:100]
    return False, "序号重复竟然放行"


def t_is_prev_broken():
    import issue as IS
    fn = getattr(IS, "scan_chain", None)
    if fn is None:
        return False, "issue 里没有 scan_chain"
    try:
        fn(_chain([_ev(1, ""), _ev(2, "0" * 64)]))
    except Exception as e:
        return True, str(e)[:100]
    return False, "prev 断开竟然放行"


def t_is_sha_wrong():
    import issue as IS
    fn = getattr(IS, "scan_chain", None)
    if fn is None:
        return False, "issue 里没有 scan_chain"
    e1 = _ev(1, "")
    e1["actor"] = "被改过的人"
    try:
        fn(_chain([e1]))
    except Exception as e:
        return True, str(e)[:100]
    return False, "event_sha256 对不上竟然放行"


# ------------------------------------------------------------------- 4 g7_data
def _g7_db(with_events_no_node, with_events_ok=False):
    d = _tmp("p1_g7_")
    p = os.path.join(d, "t.db")
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, outcome TEXT, fed INTEGER)")
    con.execute("INSERT INTO runs (id, outcome, fed) VALUES (1,'success',1)")
    if with_events_no_node:
        con.execute("CREATE TABLE events (run_id TEXT, weight REAL)")
        con.execute("INSERT INTO events VALUES ('1', 0.5)")
        con.execute("CREATE TABLE nodes (id INTEGER PRIMARY KEY, pheromone REAL)")
        con.execute("INSERT INTO nodes VALUES (1, 1.5)")
    if with_events_ok:
        con.execute("CREATE TABLE events (run_id TEXT, node_id INTEGER, weight REAL)")
        con.execute("INSERT INTO events VALUES ('1', 1, 0.5)")
        con.execute("CREATE TABLE nodes (id INTEGER PRIMARY KEY, pheromone REAL)")
        con.execute("INSERT INTO nodes VALUES (1, 1.5)")
    con.commit()
    con.close()
    return p


def t_g7_query_error():
    import g7_data as G7
    st, det = G7.inspect_db(_g7_db(True))
    has = "sqlite_error" in det
    return (has and st != "PASS"), "st=%s 有 sqlite_error=%s" % (st, has)


def t_g7_no_table_quiet():
    import g7_data as G7
    st, det = G7.inspect_db(_g7_db(False))
    return ("sqlite_error" not in det), "缺表被当成查错：det=%r" % (sorted(det),)


# -------------------------------------------------------------- 5 repair_loop
def _rl_args(root):
    return type("A", (), {
        "root": root, "run_dir": os.path.join(root, "run"), "task": None,
        "target": [], "receipt": None, "doc": None, "repo": None,
        "cards_manifest": None, "card_root": None, "task_type": "code",
        "touches_db": False, "db": [],
    })()


def _rl_root():
    d = _tmp("p1_rl_")
    os.makedirs(os.path.join(d, "src"))
    io.open(os.path.join(d, "src", "a.py"), "w", encoding="utf-8").write("x\n")
    os.makedirs(os.path.join(d, "run"))
    return d


def t_rl_fp_ok():
    import repair_loop as RL
    fp = RL._fp(_rl_args(_rl_root()))
    return bool(fp), "fp=%r" % (fp,)


def t_rl_fp_fail():
    import repair_loop as RL
    old = RL.W.submission_fingerprint

    def boom(a):
        raise RuntimeError("指纹算不出来")

    RL.W.submission_fingerprint = boom
    try:
        try:
            RL._fp(_rl_args(_rl_root()))
        except Exception as e:
            nm = type(e).__name__
            return (nm == "EnvFailure"), "%s: %s" % (nm, str(e)[:80])
        return False, "算不出来时还在靠空串糊过去"
    finally:
        RL.W.submission_fingerprint = old


def t_rl_run_exit5():
    import repair_loop as RL
    root = _rl_root()
    d = root
    a = _rl_args(root)
    a.run_id = "R_P1"
    a.max_attempts = 3
    a.max_rounds = 2
    a.timeout = 60
    a.allow = ""
    a.agent_cmd = ""
    a.dry = False
    a.runs_root = os.path.join(d, "runs")
    a.wf = ""
    a.anchor = os.path.join(d, "anc.json")
    a.staging = os.path.join(d, "stage")
    old_call, old_fp = RL._call, RL.W.submission_fingerprint
    RL._call = lambda cmd, t: (1, "假的：闸门说不过")

    def boom(x):
        raise RuntimeError("指纹炸")

    RL.W.submission_fingerprint = boom
    try:
        rc = RL.repair_run(a)
        doc = json.load(io.open(os.path.join(a.runs_root, "R_P1", "loop_result.json"),
                                encoding="utf-8"))
        return (rc == 5 and doc.get("result") == "ENV_FAILED"), \
            "rc=%r result=%r reason=%r" % (rc, doc.get("result"), doc.get("reason"))
    finally:
        RL._call, RL.W.submission_fingerprint = old_call, old_fp


# ---------------------------------------------------------------- 6 preflight
def t_pf_reset():
    import preflight as PF
    old = sys.argv[:]
    try:
        sys.argv = ["preflight.py", "--no-git"]
        try:
            PF.main()
        except SystemExit:
            # 仅测试夹具：preflight 正常结束会 sys.exit，不是失败
            pass
        n1 = len(PF.results)
        try:
            PF.main()
        except SystemExit:
            # 仅测试夹具：同上
            pass
        n2 = len(PF.results)
    finally:
        sys.argv = old
    return (n1 > 0 and n2 == n1), "第一次 %d 条、第二次 %d 条" % (n1, n2)


def t_pf_e1_unreadable():
    import preflight as PF
    fn = getattr(PF, "scan_secrets", None)
    if fn is None:
        return False, "preflight 里没有 scan_secrets"
    d = _tmp("p1_e1_")
    os.makedirs(os.path.join(d, "evil.py"))
    io.open(os.path.join(d, "good.py"), "w", encoding="utf-8").write("print(1)\n")
    hits, skipped, unreadable = fn(d, ["good.py", "evil.py"])
    return (unreadable and "evil.py" in unreadable), "unreadable=%r" % (unreadable,)


def t_pf_e1_level():
    import preflight as PF
    fn = getattr(PF, "e1_level", None)
    if fn is None:
        return False, "preflight 里没有 e1_level"
    return fn([], [], ["evil.py"]) == "BLOCK", "不可读文件没判 BLOCK"


def main():
    case("run_close 缺目标来源必须拒", t_rc_no_source)
    case("run_close 给了 --target 才放行", t_rc_explicit_ok)
    case("run_close 可从 --manifest 取目标", t_rc_manifest)
    case("run_close 坏清单必须拒", t_rc_manifest_bad)
    case("run_close 不再硬编码 3.20", t_rc_no_320)

    case("human_sign 不给 --anchor 用规范锚", t_hs_default)
    case("human_sign 相对路径必须拒", t_hs_relative)
    case("human_sign 路径不一致必须拒", t_hs_mismatch)
    case("human_sign 规范锚原样放行", t_hs_same)

    case("issue 好链算对序号与链头", t_is_good)
    case("issue 坏 JSON 必须拒且报文件名", t_is_badjson)
    case("issue 序号重复必须拒", t_is_dup)
    case("issue prev 断开必须拒", t_is_prev_broken)
    case("issue event_sha256 不符必须拒", t_is_sha_wrong)

    case("g7 SQL 查询失败记 sqlite_error", t_g7_query_error)
    case("g7 缺表不当成查错（对照）", t_g7_no_table_quiet)

    case("repair_loop 指纹正常算得出", t_rl_fp_ok)
    case("repair_loop 指纹失败抛 EnvFailure", t_rl_fp_fail)
    case("repair_loop 指纹失败整轮退出 5", t_rl_run_exit5)

    case("preflight 连调两次不累积", t_pf_reset)
    case("preflight 扫到不可读文件要报出", t_pf_e1_unreadable)
    case("preflight 不可读文件判 BLOCK", t_pf_e1_level)

    ok = 0
    print("=" * 72)
    print("P1 反证测试（修复前应当大面积判错）")
    print("=" * 72)
    for name, good, note in CASES:
        ok += 1 if good else 0
        print("[%s] %s" % ("PASS" if good else "FAIL", name))
        if not good:
            print("       %s" % note)
    print("-" * 72)
    print("P1_CASES=%d/%d" % (ok, len(CASES)))
    print("P1_RESULT=%s" % ("PASS" if ok == len(CASES) else "FAIL"))
    return 0 if ok == len(CASES) else 1


if __name__ == "__main__":
    sys.exit(main())
