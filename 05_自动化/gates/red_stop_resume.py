# -*- coding: utf-8 -*-
"""停牌与断点红测：按停要停得干净，接着跑要真接着跑，按停不许算失败。"""
import hashlib
import io
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import workflow as W
import _lib as L
import integrity as I
import ledger_chain as LC
import anchor_store as AS

D = tempfile.mkdtemp(prefix="wf_stop_")
CASES = []

# ---- 沙箱：一律不碰真交付、真台账、真外锚
W.DELIVERY_ROOT = os.path.join(D, "delivery")
W.STAGING_ROOT = os.path.join(D, "staging")
W.RUNS_ROOT = os.path.join(D, "runs")
W.VERIFY_ROOT = os.path.join(D, "verify")
W.LEDGER = os.path.join(D, "workflow_ledger.json")
W.SUBLEDGER = os.path.join(D, "workflow_submissions.json")
W.LINK_ROOT = os.path.join(D, "workflow_link")
W.LEDGER_ANCHOR = os.path.join(D, "anchor", "ledger_anchor.json")
I.ANCHOR = os.path.join(D, "anchor", "integrity_anchor.json")
I.ANCHOR_DIR = os.path.dirname(I.ANCHOR)
LC.MERGED_ANCHOR = I.ANCHOR
os.makedirs(I.ANCHOR_DIR, exist_ok=True)
AS.set_manifest(I.manifest_sha(), len(I.compute()[0]), path=I.ANCHOR)

# ---- 版本仓隔离：本文件的 W.run() 会触发 _snapshot_code，落版只进本次临时仓
_ORIG_CODE_STORE = W._CODE_STORE
_REAL_INDEX = os.path.join(_ORIG_CODE_STORE, "gates", "index.json")
_TMP_CODE_STORE = os.path.join(D, "_code_versions")
W._CODE_STORE = _TMP_CODE_STORE


STOP = os.path.join(D, "STOP")
CALLS = []
DROP = {"gate": None, "done": False}


def _gate(gate, a, outdir):
    """真闸换成假的；跑到指定那块闸结束时把停牌落盘，模拟人中途按停。"""
    CALLS.append(gate)
    r = W._fake_gate(gate, a, outdir)
    if DROP["gate"] == gate and not DROP["done"]:
        DROP["done"] = True
        with io.open(STOP, "w", encoding="utf-8") as f:
            f.write("停机演练：第二块闸之前按的停")
    return r


def _permit(a):
    tt = getattr(a, "task_type", None) or "code"
    tdb = bool(getattr(a, "touches_db", False))
    return True, tt, tdb, "红测：凭证声明 %s / touches_db=%s" % (tt, tdb), "<红测凭证>"


W.RUN_GATE = _gate
W.LOAD_PERMIT = _permit
W.CHECK_INTEGRITY = lambda: (True, ["红测：签名校验放行"])
W.CHECK_PREFLIGHT = lambda root, outfile: (True, "PREFLIGHT=PASS（红测假预检）")


def mkenv(tag, subject="good"):
    root = os.path.join(D, tag, "root")
    os.makedirs(root, exist_ok=True)
    with io.open(os.path.join(root, "subject.txt"), "w", encoding="utf-8") as f:
        f.write(subject)
    rid = "R_" + tag
    st = os.path.join(W.STAGING_ROOT, rid)
    os.makedirs(st, exist_ok=True)
    with io.open(os.path.join(st, "成品.md"), "w", encoding="utf-8") as f:
        f.write("# 成品\n真的内容\n")
    tgt = os.path.join(D, tag, "target")
    os.makedirs(tgt, exist_ok=True)
    return root, st, tgt


def mkargs(root, st, tgt, **kw):
    base = {"root": root, "run_dir": os.path.join(root, "run"), "task": "任务卡",
            "target": [tgt], "receipt": "回执.md", "doc": "引用.md",
            "repo": root, "cards_manifest": "cards.json", "card_root": None,
            "db": [], "staging": st, "force": False, "require_target": True,
            "task_type": "code", "touches_db": False, "force_reason": "",
            "max_attempts": 3, "resume": False}
    base.update(kw)
    return type("A", (), base)()


def load_state(rid):
    p = os.path.join(W.RUNS_ROOT, rid, "state.json")
    if not os.path.isfile(p):
        return None
    with io.open(p, "r", encoding="utf-8") as f:
        return json.load(f)


def drop_stop():
    if os.path.isfile(STOP):
        os.remove(STOP)


def case(name):
    def wrap(fn):
        CASES.append((name, fn))
        return fn
    return wrap


@case("开跑前就有停牌 → 一块闸都不跑，退出 6，状态 STOPPED")
def _():
    CALLS.clear()
    drop_stop()
    with io.open(STOP, "w", encoding="utf-8") as f:
        f.write("还没开跑就按了停")
    root, st, tgt = mkenv("a1")
    code = W.run(mkargs(root, st, tgt), run_id="R_a1")
    doc = load_state("R_a1")
    ddir = os.path.join(W.DELIVERY_ROOT, "R_a1")
    ok = (code == 6 and doc and doc.get("status") == "STOPPED"
          and not doc.get("entries") and CALLS == [] and not os.path.exists(ddir))
    drop_stop()
    return "PASS" if ok else "FAIL(code=%s calls=%s state=%s)" % (
        code, CALLS, doc and doc.get("status"))


@case("跑到第二块闸前按停 → 退出 6，断点里留住第一块闸，还没交付")
def _():
    CALLS.clear()
    drop_stop()
    DROP.update(gate="g2_repo", done=False)
    root, st, tgt = mkenv("a2")
    code = W.run(mkargs(root, st, tgt), run_id="R_a2")
    doc = load_state("R_a2")
    entries = (doc or {}).get("entries") or []
    ddir = os.path.join(W.DELIVERY_ROOT, "R_a2")
    res = os.path.join(W.RUNS_ROOT, "R_a2", "workflow_result.json")
    ok = (code == 6 and doc and doc.get("status") == "STOPPED"
          and len(entries) == 1 and entries[0].get("key") == "start::g2_repo"
          and entries[0].get("result", {}).get("verdict") == L.PASS
          and CALLS == ["g2_repo"]
          and not os.path.exists(ddir) and not os.path.isfile(res))
    return "PASS" if ok else "FAIL(code=%s calls=%s entries=%s 目录=%s 结果=%s)" % (
        code, CALLS, [e.get("key") for e in entries], os.path.exists(ddir),
        os.path.isfile(res))


@case("按停不算失败：link 里没有被记一次失败尝试，也没有结果文件冒充跑完")
def _():
    doc = load_state("R_a2")
    base = os.path.join(W.RUNS_ROOT, "R_a2")
    link = os.path.join(W.LINK_ROOT, "R_a2", "workflow_link.json")
    attempts = None
    if os.path.isfile(link):
        with io.open(link, "r", encoding="utf-8") as f:
            attempts = json.load(f).get("attempts")
    ok = (doc and doc.get("status") == "STOPPED"
          and not os.path.isfile(os.path.join(base, "workflow_result.json"))
          and (attempts in (None, 0)))
    return "PASS" if ok else "FAIL(attempts=%s 结果文件=%s)" % (
        attempts, os.path.isfile(os.path.join(base, "workflow_result.json")))


@case("删掉停牌加 --resume → 已完成那块闸不再跑，整条链跑完退出 0")
def _():
    CALLS.clear()
    drop_stop()
    DROP.update(gate=None, done=False)
    root = os.path.join(D, "a2", "root")
    st = os.path.join(W.STAGING_ROOT, "R_a2")
    tgt = os.path.join(D, "a2", "target")
    code = W.run(mkargs(root, st, tgt, resume=True), run_id="R_a2")
    doc = load_state("R_a2")
    ddir = os.path.join(W.DELIVERY_ROOT, "R_a2")
    ok = (code == 0 and doc and doc.get("status") == "DONE"
          and "g2_repo" not in CALLS
          and os.path.isfile(os.path.join(ddir, "delivery_manifest.json")))
    return "PASS" if ok else "FAIL(code=%s calls=%s state=%s)" % (
        code, CALLS, doc and doc.get("status"))


@case("没有断点却加 --resume → 拒，退出 3")
def _():
    CALLS.clear()
    drop_stop()
    root, st, tgt = mkenv("a4")
    code = W.run(mkargs(root, st, tgt, resume=True), run_id="R_a4")
    return "PASS" if code == 3 else "FAIL(code=%s)" % code


@case("断点属于别的 run → 不认，退出 3")
def _():
    CALLS.clear()
    drop_stop()
    root, st, tgt = mkenv("a5")
    base = os.path.join(W.RUNS_ROOT, "R_a5")
    os.makedirs(base, exist_ok=True)
    with io.open(os.path.join(base, "state.json"), "w", encoding="utf-8") as f:
        json.dump({"spec": "workflow_state/1", "run_id": "R_别人", "root": root,
                   "status": "STOPPED", "entries": []}, f, ensure_ascii=False)
    code = W.run(mkargs(root, st, tgt, resume=True), run_id="R_a5")
    return "PASS" if code == 3 else "FAIL(code=%s)" % code


@case("停牌不认得的理由也照停：内容为空照样停")
def _():
    CALLS.clear()
    drop_stop()
    with io.open(STOP, "w", encoding="utf-8") as f:
        f.write("")
    root, st, tgt = mkenv("a6")
    code = W.run(mkargs(root, st, tgt), run_id="R_a6")
    drop_stop()
    return "PASS" if code == 6 else "FAIL(code=%s)" % code


# ------------------------------------------------ 断点可核性红测（BP-01 ~ BP-04）


def _stop_at(tag, gate="g2_repo", subject="good", **kw):
    """跑到这块闸之前按停，得到一个带断点的 run：返回 (rid, root, st, tgt, code)。"""
    CALLS.clear()
    drop_stop()
    DROP["gate"], DROP["done"] = gate, False
    root, st, tgt = mkenv(tag, subject)
    rid = "R_" + tag
    code = W.run(mkargs(root, st, tgt, **kw), run_id=rid)
    drop_stop()
    return rid, root, st, tgt, code


def _state_file(rid):
    return os.path.join(W.RUNS_ROOT, rid, "state.json")


def _save_state(rid, doc):
    """按篡改者的手法把自查哈希重算掉：这条测试专测证据核账，不测自查哈希。"""
    doc.pop("state_sha256", None)
    doc["state_sha256"] = W._state_sha(doc)
    with io.open(_state_file(rid), "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)


def _entry(doc, key):
    for e in (doc.get("entries") or []):
        if e.get("key") == key:
            return e
    return None


def _evpath(rid, e):
    rel = ((e.get("evidence") or {}).get("relpath") or "").replace("/", os.sep)
    return os.path.join(W.RUNS_ROOT, rid, rel)


@case("BP-01 断点把 FAIL 改成 PASS（连证据哈希一起重算）→ 仍判不可信，退出 7，不出交付")
def _():
    rid, root, st, tgt, code = _stop_at("a7")
    if code != 6:
        return "FAIL(第一次没停下，code=%s)" % code
    doc = load_state(rid)
    e = _entry(doc, "start::g2_repo")
    if not e or not e.get("evidence"):
        return "FAIL(断点里没有 g2_repo 的证据)"
    p = _evpath(rid, e)
    with io.open(p, "w", encoding="utf-8") as f:
        f.write('{"verdict": "FAIL", "exit_code": 1}')
    # 证据文件改成 FAIL，登记里的哈希同步更新、结论仍写 PASS：只剩「结论对不上」能被抓
    e["evidence"]["sha256"] = L.sha256_file(p)
    e["evidence"]["verdict"] = "PASS"
    e["result"]["verdict"] = "PASS"
    e["result"]["file_verdict"] = "PASS"
    e["result"]["rc"] = 0
    e["result"]["exit_code"] = 0
    _save_state(rid, doc)
    code2 = W.run(mkargs(root, st, tgt, resume=True), run_id=rid)
    ddir = os.path.join(W.DELIVERY_ROOT, rid)
    ok = code2 == 7 and not os.path.exists(ddir)
    return "PASS" if ok else "FAIL(code=%s delivery=%s)" % (code2, os.path.exists(ddir))


@case("BP-02 已完成闸的结果文件被删 → 断点不可信，退出 7，不出交付")
def _():
    rid, root, st, tgt, code = _stop_at("a8")
    if code != 6:
        return "FAIL(第一次没停下，code=%s)" % code
    doc = load_state(rid)
    e = _entry(doc, "start::g2_repo")
    p = _evpath(rid, e)
    if not os.path.isfile(p):
        return "FAIL(断点里登记的证据本来就不在：%s)" % p
    os.remove(p)
    code2 = W.run(mkargs(root, st, tgt, resume=True), run_id=rid)
    ddir = os.path.join(W.DELIVERY_ROOT, rid)
    ok = code2 == 7 and not os.path.exists(ddir)
    return "PASS" if ok else "FAIL(code=%s delivery=%s)" % (code2, os.path.exists(ddir))


@case("BP-03 断点之后闸门代码被改过 → 断点不可信，退出 7")
def _():
    rid, root, st, tgt, code = _stop_at("a9")
    if code != 6:
        return "FAIL(第一次没停下，code=%s)" % code
    fp = os.path.join(HERE, "g2_repo.py")
    with io.open(fp, "rb") as f:
        orig = f.read()
    try:
        with io.open(fp, "ab") as f:
            f.write(b"\n# BP-03 red test: touched after checkpoint\n")
        code2 = W.run(mkargs(root, st, tgt, resume=True), run_id=rid)
    finally:
        with io.open(fp, "wb") as f:
            f.write(orig)
    ddir = os.path.join(W.DELIVERY_ROOT, rid)
    ok = code2 == 7 and not os.path.exists(ddir)
    return "PASS" if ok else "FAIL(code=%s delivery=%s)" % (code2, os.path.exists(ddir))


@case("BP-04 断点之后任务卡被改过 → 断点不可信，退出 7")
def _():
    rid, root, st, tgt, code = _stop_at("a10")
    if code != 6:
        return "FAIL(第一次没停下，code=%s)" % code
    card = os.path.join(root, "cards.json")
    with io.open(card, "w", encoding="utf-8") as f:
        f.write('{"v": 2, "改过": true}')
    code2 = W.run(mkargs(root, st, tgt, resume=True), run_id=rid)
    ddir = os.path.join(W.DELIVERY_ROOT, rid)
    ok = code2 == 7 and not os.path.exists(ddir)
    return "PASS" if ok else "FAIL(code=%s delivery=%s)" % (code2, os.path.exists(ddir))


@case("旧版 workflow_state/1 断点 → 不做缺字段放行，退出 7")
def _():
    rid, root, st, tgt, code = _stop_at("a11")
    if code != 6:
        return "FAIL(第一次没停下，code=%s)" % code
    doc = load_state(rid)
    doc["spec"] = "workflow_state/1"
    doc.pop("binding", None)
    for e in (doc.get("entries") or []):
        e.pop("evidence", None)
    _save_state(rid, doc)
    code2 = W.run(mkargs(root, st, tgt, resume=True), run_id=rid)
    ddir = os.path.join(W.DELIVERY_ROOT, rid)
    ok = code2 == 7 and not os.path.exists(ddir)
    return "PASS" if ok else "FAIL(code=%s delivery=%s)" % (code2, os.path.exists(ddir))


def _gate_dup(gate, a, outdir):
    """在闸自己那份结果之外再塞一份结果文件：一份闸出两份结论，不能算 PASS。"""
    r = _gate(gate, a, outdir)
    if gate == "g2_repo":
        with io.open(os.path.join(outdir, "EXTRA_result.json"), "w", encoding="utf-8") as f:
            f.write('{"verdict": "PASS", "exit_code": 0}')
    return r


@case("同一闸落了两份结果文件 → 不登记 PASS，恢复被拒")
def _():
    W.RUN_GATE = _gate_dup
    try:
        rid, root, st, tgt, code = _stop_at("a12")
        doc = load_state(rid)
        e = _entry(doc, "start::g2_repo")
        problem = ((e or {}).get("evidence") or {}).get("problem") or ""
        code2 = W.run(mkargs(root, st, tgt, resume=True), run_id=rid)
    finally:
        W.RUN_GATE = _gate
    ddir = os.path.join(W.DELIVERY_ROOT, "R_a12")
    ok = bool(problem) and code2 == 7 and not os.path.exists(ddir)
    return "PASS" if ok else "FAIL(problem=%r code=%s delivery=%s)" % (
        problem, code2, os.path.exists(ddir))


def _file_sha(p):
    if not os.path.isfile(p):
        return None
    h = hashlib.sha256()
    with io.open(p, "rb") as f:
        h.update(f.read())
    return h.hexdigest()


_REAL_SHA0 = _file_sha(_REAL_INDEX)
RESULTS = []
tmp_versions = 0
real_sha1 = None
try:
    for _name, _fn in CASES:
        try:
            _r = _fn()
        except Exception as e:
            _r = "FAIL(异常 %s: %s)" % (type(e).__name__, e)
        RESULTS.append((_name, _r))
    _tmp_index = os.path.join(_TMP_CODE_STORE, "gates", "index.json")
    if os.path.isfile(_tmp_index):
        with io.open(_tmp_index, "r", encoding="utf-8") as f:
            tmp_versions = len(json.load(f).get("versions") or [])
    real_sha1 = _file_sha(_REAL_INDEX)
finally:
    W._CODE_STORE = _ORIG_CODE_STORE

restored = (W._CODE_STORE == _ORIG_CODE_STORE)
real_same = (real_sha1 == _REAL_SHA0)
ok = sum(1 for _, r in RESULTS if r == "PASS")
for name, r in RESULTS:
    print("[%s] %s" % (r.split("(")[0], name))
    if r != "PASS":
        print("       " + r)
print("CODE_STORE_TMP=%s" % _TMP_CODE_STORE)
print("CODE_STORE_TMP_VERSIONS=%d" % tmp_versions)
print("CODE_STORE_RESTORED=%s" % ("YES" if restored else "NO"))
print("REAL_INDEX_SHA256=%s" % (real_sha1 or "(无)"))
print("REAL_INDEX_UNCHANGED=%s" % ("YES" if real_same else "NO"))
allok = (ok == len(RESULTS) and tmp_versions > 0 and real_same and restored)
print("STOP_CASES=%d/%d" % (ok, len(RESULTS)))
print("STOP_RESULT=%s" % ("PASS" if allok else "FAIL"))
sys.exit(0 if allok else 1)
