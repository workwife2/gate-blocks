# -*- coding: utf-8 -*-
"""g6_handoff.py —— 闸6 · 交接（每次角色切换都要留痕，而且这一步真的负责搬）

为什么升级：原来这一步只核“两份已存在的文件哈希一样”，
那不叫交接，那叫事后核对。真正的交接必须由这一步完成搬运本身：
源 → 临时文件 → 两端算哈希 → 一致才原子替换到目的端。
这样“搬丢了”在搬的那一刻就发生不了，而不是事后才发现找不到。

事件链：每一次交接是一环，写进 <run-dir>/handoffs/0001_<id>.json，互不覆盖。
每环带 sequence 和 prev_event_sha256，链上任何一环被删、被插、被改，
序号或指针就对不上。

判据（只认盘上事实）：
  1. 交接链目录里有事件（没有 = NOT_SETUP，这一步不许往下走）
  2. 每环字段齐全
  3. sequence 从 1 连续到 N —— 中间被删就断
  4. 每环 prev_event_sha256 必须等于上一环的 event_sha256（第一环为空）
  5. 每环 event_sha256 自洽 —— 凭证本身被改就对不上
  6. 每环 source_sha256 == dest_sha256，source_size == dest_size —— 搬过去必须还是同一个东西
  7. 最后一环：源与目的文件此刻还在盘上，哈希和大小都还对得上（在途状态不能变）

这次还做不到的：核不了“搬过去的那份文件在语义上是不是该搬的那份”。

用法：
  python g6_handoff.py check --root D:\\... --run-dir D:\\...\\runs\\F2-04A\\S1
  python g6_handoff.py selftest
"""
import glob
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib as L
import cond_engine as CE

GATE_ID = "G6_HANDOFF"
VERSION = "2.1.1"
CHAIN_DIR = "handoffs"
LEGACY = "handoff.json"
REQUIRED = ["handoff_id", "from_stage", "to_stage", "actor",
            "source_path", "source_sha256", "source_size",
            "dest_path", "dest_sha256", "dest_size", "at", "event_sha256"]


def event_digest(d):
    """除 event_sha256 外全部字段，按键排序后算哈希。改一个字都对不上。"""
    body = {k: v for k, v in d.items() if k != "event_sha256" and not k.startswith("_")}
    return L.sha256_text(json.dumps(body, ensure_ascii=False, sort_keys=True))


def _base_dir(a, root):
    base = a.run_dir or (os.path.join(root, a.task) if a.task else root)
    if not os.path.isabs(base):
        base = os.path.join(root, base)
    return os.path.abspath(base)


def _resolve(root, rel):
    if not rel:
        return ""
    return rel if os.path.isabs(rel) else os.path.join(root, rel)


def _load_events(base):
    """返回 (事件列表, 模式)。链目录优先，其次旧的单份 handoff.json。"""
    chain = os.path.join(base, CHAIN_DIR)
    if os.path.isdir(chain):
        files = sorted(glob.glob(os.path.join(chain, "*.json")))
        if files:
            evs = []
            for p in files:
                d, err = L.read_json(p)
                if d is None:
                    return None, "事件读不了：%s（%s）" % (os.path.basename(p), err)
                d["_file"] = p
                evs.append(d)
            return evs, "chain"
    for cand in (os.path.join(base, LEGACY), os.path.abspath(os.path.join(base, "..", LEGACY))):
        if os.path.exists(cand):
            d, err = L.read_json(cand)
            if d is None:
                return None, "交接凭证读不了：%s" % err
            d["_file"] = os.path.abspath(cand)
            return [d], "legacy"
    return [], ""


def _legacy_check(a):
    root = a.root
    if not root or not os.path.isdir(root):
        return L.FAIL, ["--root 不存在或不是目录：%s" % root], {}, {}

    base = _base_dir(a, root)
    evs, mode = _load_events(base)
    measured = {"base": base, "mode": mode or "none"}

    if evs is None:
        return L.FAIL, [mode], {}, measured
    if not evs:
        return L.NOT_SETUP, [
            "这一步没有交接留痕：源端和目的端没有各算一次哈希，丢了也查不出在哪丢的",
            "接入办法：python issue.py handoff --root ... --source 文件 --dest 目的\\文件 --from S1 --to S2",
        ], {}, measured

    evs.sort(key=lambda d: int(d.get("sequence") or 1))
    seqs = [int(d.get("sequence") or 1) for d in evs]
    measured["events"] = len(evs)
    measured["sequences"] = seqs

    reasons = []
    inputs = {}

    if seqs != list(range(1, len(evs) + 1)):
        reasons.append("交接链序号断了：实有 %s —— 有中间环节被删掉" % seqs)

    for i, d in enumerate(evs):
        tag = "第 %d 环(%s)" % (seqs[i], d.get("handoff_id"))
        miss = [k for k in REQUIRED if d.get(k) in (None, "")]
        if miss:
            reasons.append("%s 缺字段：%s" % (tag, "、".join(miss)))
        if d.get("event_sha256") and event_digest(d) != d["event_sha256"]:
            reasons.append("%s 凭证本身被改过：event_sha256 对不上（算出 %s…）"
                           % (tag, event_digest(d)[:12]))
        if d.get("source_sha256") and d.get("dest_sha256") \
                and d["source_sha256"] != d["dest_sha256"]:
            reasons.append("%s 源和目的不是同一个东西：源 %s… ≠ 目的 %s…（搬运改包）"
                           % (tag, d["source_sha256"][:12], d["dest_sha256"][:12]))
        if d.get("source_size") is not None and d.get("dest_size") is not None \
                and d["source_size"] != d["dest_size"]:
            reasons.append("%s 两端大小不一样：源 %s 字节，目的 %s 字节"
                           % (tag, d["source_size"], d["dest_size"]))
        want_prev = (evs[i - 1].get("event_sha256") or "") if i else ""
        got_prev = d.get("prev_event_sha256") or ""
        if got_prev != want_prev:
            reasons.append("%s 接不上上一环：登记的上一环是 %s…，链上实际是 %s…（中间被插或删）"
                           % (tag, got_prev[:12] or "(空)", want_prev[:12] or "(空)"))

    # 最后一环：此刻在途的东西必须还在，且还是登记的那一份
    last = evs[-1]
    tag = "最后一环(%s)" % last.get("handoff_id")
    src = _resolve(root, last.get("source_path"))
    dst = _resolve(root, last.get("dest_path"))

    if last.get("source_path"):
        if not os.path.exists(src):
            reasons.append("%s 源文件不在了：%s（交接之后被删或挪走）"
                           % (tag, last.get("source_path")))
        else:
            s_sha, s_size = L.sha256_file(src), os.path.getsize(src)
            inputs[last["source_path"]] = s_sha
            measured["source_sha_actual"] = s_sha[:16]
            if s_sha != last.get("source_sha256"):
                reasons.append("%s 源文件在交接后改过：登记 %s…，盘上 %s…"
                               % (tag, (last.get("source_sha256") or "")[:12], s_sha[:12]))
            if s_size != last.get("source_size"):
                reasons.append("%s 源文件大小不符：登记 %s，盘上 %s 字节"
                               % (tag, last.get("source_size"), s_size))

    if last.get("dest_path"):
        if not os.path.exists(dst):
            reasons.append("%s 目的端没有这份文件：%s（搬丢了）"
                           % (tag, last.get("dest_path")))
        else:
            d_sha, d_size = L.sha256_file(dst), os.path.getsize(dst)
            inputs[last["dest_path"]] = d_sha
            measured["dest_sha_actual"] = d_sha[:16]
            if d_sha != last.get("dest_sha256"):
                reasons.append("%s 目的端在交接后改过：登记 %s…，盘上 %s…"
                               % (tag, (last.get("dest_sha256") or "")[:12], d_sha[:12]))
            if d_size != last.get("dest_size"):
                reasons.append("%s 目的端大小不符：登记 %s，盘上 %s 字节"
                               % (tag, last.get("dest_size"), d_size))

    measured["from_to"] = "%s→%s" % (last.get("from_stage"), last.get("to_stage"))

    if reasons:
        return L.FAIL, reasons[:8], inputs, measured
    return L.PASS, ["交接链 %d 环完整：序号连续、指针接得上、两端哈希一致（末环 %s…）"
                    % (len(evs), (last.get("dest_sha256") or "")[:12])], inputs, measured



# ---------------------------------------------------------------- 按条件卡判
CARD_ENV = "G6_COND_CARD"
CARD_AUDIT_REL = os.path.join("00_流程状态", "AUDIT-A-20261213", "G6_HANDOFF.cond.json")


def card_paths():
    here = os.path.dirname(os.path.abspath(__file__))
    up2 = os.path.dirname(os.path.dirname(here))
    out = []
    if os.environ.get(CARD_ENV):
        out.append(os.environ[CARD_ENV])
    out.append(os.path.join(up2, CARD_AUDIT_REL))
    return out


def load_cond_card():
    """读条件卡。找不到或读坏了返回 (None, "")，由调用方退回写死的判据并明说。"""
    for cp in card_paths():
        if os.path.exists(cp):
            data, _err, sha = L.read_json_with_sha(cp)
            if data is not None and isinstance(data, dict) and data.get("conds"):
                data["_raw_sha256"] = sha
                return data, cp
    return None, ""


def _gather_handoff(root, evs, seqs):
    """只取事实，不判。

    返回 (facts, tagged, inputs, measured)：
      facts  —— 交给条件卡比的值，键名跟卡里 {{extra.名字}} 对齐；
      tagged —— [(条件 id, 原因文本)]，按旧路的发生顺序追加；
    逐环的检查顺序是物理依赖（先有环，才谈得上这一环自不自洽），不是判据；
    过不过由卡上的 range 说了算。
    """
    facts = {}
    tagged = []
    inputs = {}
    measured = {}

    seq_problem = ""
    if seqs != list(range(1, len(evs) + 1)):
        seq_problem = "交接链序号断了：实有 %s —— 有中间环节被删掉" % seqs
        tagged.append(("C1", seq_problem))

    miss_all, tamper, mismatch, size_bad, prev_bad = [], [], [], [], []

    for i, d in enumerate(evs):
        tag = "第 %d 环(%s)" % (seqs[i], d.get("handoff_id"))
        miss = [k for k in REQUIRED if d.get(k) in (None, "")]
        if miss:
            t = "%s 缺字段：%s" % (tag, "、".join(miss))
            miss_all.append(t)
            tagged.append(("C2", t))
        if d.get("event_sha256") and event_digest(d) != d["event_sha256"]:
            t = "%s 凭证本身被改过：event_sha256 对不上（算出 %s…）" % (tag, event_digest(d)[:12])
            tamper.append(t)
            tagged.append(("C3", t))
        if d.get("source_sha256") and d.get("dest_sha256") \
                and d["source_sha256"] != d["dest_sha256"]:
            t = "%s 源和目的不是同一个东西：源 %s… ≠ 目的 %s…（搬运改包）" % (
                tag, d["source_sha256"][:12], d["dest_sha256"][:12])
            mismatch.append(t)
            tagged.append(("C4", t))
        if d.get("source_size") is not None and d.get("dest_size") is not None \
                and d["source_size"] != d["dest_size"]:
            t = "%s 两端大小不一样：源 %s 字节，目的 %s 字节" % (tag, d["source_size"], d["dest_size"])
            size_bad.append(t)
            tagged.append(("C5", t))
        want_prev = (evs[i - 1].get("event_sha256") or "") if i else ""
        got_prev = d.get("prev_event_sha256") or ""
        if got_prev != want_prev:
            t = "%s 接不上上一环：登记的上一环是 %s…，链上实际是 %s…（中间被插或删）" % (
                tag, got_prev[:12] or "(空)", want_prev[:12] or "(空)")
            prev_bad.append(t)
            tagged.append(("C6", t))

    last = evs[-1]
    tag = "最后一环(%s)" % last.get("handoff_id")
    src = _resolve(root, last.get("source_path"))
    dst = _resolve(root, last.get("dest_path"))
    src_p, dst_p = [], []

    if last.get("source_path"):
        if not os.path.exists(src):
            t = "%s 源文件不在了：%s（交接之后被删或挪走）" % (tag, last.get("source_path"))
            src_p.append(t)
            tagged.append(("C7", t))
        else:
            s_sha, s_size = L.sha256_file(src), os.path.getsize(src)
            inputs[last["source_path"]] = s_sha
            measured["source_sha_actual"] = s_sha[:16]
            if s_sha != last.get("source_sha256"):
                t = "%s 源文件在交接后改过：登记 %s…，盘上 %s…" % (
                    tag, (last.get("source_sha256") or "")[:12], s_sha[:12])
                src_p.append(t)
                tagged.append(("C7", t))
            if s_size != last.get("source_size"):
                t = "%s 源文件大小不符：登记 %s，盘上 %s 字节" % (
                    tag, last.get("source_size"), s_size)
                src_p.append(t)
                tagged.append(("C7", t))

    if last.get("dest_path"):
        if not os.path.exists(dst):
            t = "%s 目的端没有这份文件：%s（搬丢了）" % (tag, last.get("dest_path"))
            dst_p.append(t)
            tagged.append(("C8", t))
        else:
            d_sha, d_size = L.sha256_file(dst), os.path.getsize(dst)
            inputs[last["dest_path"]] = d_sha
            measured["dest_sha_actual"] = d_sha[:16]
            if d_sha != last.get("dest_sha256"):
                t = "%s 目的端在交接后改过：登记 %s…，盘上 %s…" % (
                    tag, (last.get("dest_sha256") or "")[:12], d_sha[:12])
                dst_p.append(t)
                tagged.append(("C8", t))
            if d_size != last.get("dest_size"):
                t = "%s 目的端大小不符：登记 %s，盘上 %s 字节" % (
                    tag, last.get("dest_size"), d_size)
                dst_p.append(t)
                tagged.append(("C8", t))

    measured["from_to"] = "%s→%s" % (last.get("from_stage"), last.get("to_stage"))

    facts["序号断了"] = " | ".join([seq_problem] if seq_problem else [])
    facts["缺字段"] = " | ".join(miss_all)
    facts["凭证被改"] = " | ".join(tamper)
    facts["源目不同"] = " | ".join(mismatch)
    facts["大小不同"] = " | ".join(size_bad)
    facts["prev接不上"] = " | ".join(prev_bad)
    facts["末环源问题"] = " | ".join(src_p)
    facts["末环目的问题"] = " | ".join(dst_p)
    return facts, tagged, inputs, measured


def check(a):
    """v2.1.0 起按条件卡判：8 条判据全在卡里，这里只负责把盘上的事实交给引擎去比。

    卡不在才退回 _legacy_check，并在 reasons 里明说退回了 —— 不许悄悄退回。
    """
    root = a.root
    if not root or not os.path.isdir(root):
        return L.FAIL, ["--root 不存在或不是目录：%s" % root], {}, {}

    base = _base_dir(a, root)
    evs, mode = _load_events(base)
    measured = {"base": base, "mode": mode or "none"}

    if evs is None:
        return L.FAIL, [mode], {}, measured
    if not evs:
        return L.NOT_SETUP, [
            "这一步没有交接留痕：源端和目的端没有各算一次哈希，丢了也查不出在哪丢的",
            "接入办法：python issue.py handoff --root ... --source 文件 --dest 目的\\文件 --from S1 --to S2",
        ], {}, measured

    evs.sort(key=lambda d: int(d.get("sequence") or 1))
    seqs = [int(d.get("sequence") or 1) for d in evs]
    measured["events"] = len(evs)
    measured["sequences"] = seqs

    card, card_file = load_cond_card()
    if card is None:
        verdict, reasons, inputs, m = _legacy_check(a)
        return verdict, list(reasons) + [
            "条件卡没找到（找过：%s），这一轮退回写死的判据" % "；".join(card_paths())], inputs, m

    facts, tagged, inputs, m2 = _gather_handoff(root, evs, seqs)
    measured.update(m2)

    ctx = CE.Ctx({}, root, extra=facts)
    rows = CE.evaluate(card, ctx)
    passed, bad = CE.judge(card, rows)
    bad_ids = set(r["id"] for r in bad)

    reasons = [t for cid, t in tagged if cid in bad_ids] + CE.warn_reasons(rows)
    ctx.inputs.update(inputs)

    measured.update(L.cond_card_meta(card, card_file))
    measured["conds"] = CE.summary(rows)
    measured["failed"] = [r["id"] for r in bad]

    if os.environ.get("G6_SHADOW"):
        lv, lr, _li, _lm = _legacy_check(a)
        now = L.PASS if passed else L.FAIL
        print("SHADOW_LEGACY=%s" % lv)
        print("SHADOW_CARD=%s" % now)
        print("SHADOW_SAME=%s" % ("YES" if lv == now else "NO"))
        if lv != now:
            print("SHADOW_LEGACY_REASONS=%s" % " | ".join(lr))

    if passed:
        msg = ("交接链 %d 环完整：序号连续、指针接得上、两端哈希一致（末环 %s…）"
               % (len(evs), (evs[-1].get("dest_sha256") or "")[:12]))
        return L.PASS, [msg], ctx.inputs, measured
    return L.FAIL, reasons[:8], ctx.inputs, measured


# ---------------------------------------------------------------- 自测
def selftest():
    import tempfile

    def mk_chain(n=1, same=True):
        """造一条 n 环的交接链：a.txt → b.txt → c.txt …，内容一样。"""
        d = tempfile.mkdtemp(prefix="g6_")
        names = ["%s.txt" % chr(ord("a") + i) for i in range(n + 1)]
        for nm in names:
            open(os.path.join(d, nm), "w", encoding="utf-8").write("交接正文\n")
        cd = os.path.join(d, CHAIN_DIR)
        os.makedirs(cd)
        prev = ""
        for i in range(n):
            src, dst = names[i], names[i + 1]
            if not same and i == n - 1:
                open(os.path.join(d, dst), "w", encoding="utf-8").write("被改过\n")
            ev = {
                "sequence": i + 1,
                "handoff_id": "H-%04d" % (i + 1),
                "from_stage": "S%d" % (i + 1), "to_stage": "S%d" % (i + 2),
                "actor": "alita",
                "source_path": src, "source_sha256": L.sha256_file(os.path.join(d, src)),
                "source_size": os.path.getsize(os.path.join(d, src)),
                "dest_path": dst, "dest_sha256": L.sha256_file(os.path.join(d, dst)),
                "dest_size": os.path.getsize(os.path.join(d, dst)),
                "at": "2026-12-05 20:00:00",
                "prev_event_sha256": prev,
            }
            ev["event_sha256"] = event_digest(ev)
            prev = ev["event_sha256"]
            with open(os.path.join(cd, "%04d_%s.json" % (i + 1, ev["handoff_id"])),
                      "w", encoding="utf-8") as f:
                json.dump(ev, f, ensure_ascii=False, indent=2)
        return d, cd

    def A(root, run_dir=None):
        return type("A", (), {"root": root, "run_dir": run_dir, "task": None})

    def case_none():
        return check(A(tempfile.mkdtemp(prefix="g6_")))[0]

    def case_single():
        d, _ = mk_chain(1)
        return check(A(d))[0]

    def case_three():
        d, _ = mk_chain(3)
        return check(A(d))[0]

    def case_mid_deleted():
        d, cd = mk_chain(3)
        os.remove(os.path.join(cd, "0002_H-0002.json"))
        return check(A(d))[0]

    def case_event_tampered():
        d, cd = mk_chain(2)
        p = os.path.join(cd, "0002_H-0002.json")
        ev = json.load(open(p, encoding="utf-8"))
        ev["to_stage"] = "USER"          # 改了内容，哈希还是旧的
        json.dump(ev, open(p, "w", encoding="utf-8"), ensure_ascii=False)
        return check(A(d))[0]

    def case_dest_changed():
        d, _ = mk_chain(1)
        open(os.path.join(d, "b.txt"), "w", encoding="utf-8").write("改成别的了\n")
        return check(A(d))[0]

    def case_source_gone():
        d, _ = mk_chain(1)
        os.remove(os.path.join(d, "a.txt"))
        return check(A(d))[0]

    def case_not_same():
        d, _ = mk_chain(1, same=False)
        return check(A(d))[0]

    def case_prev_broken():
        d, cd = mk_chain(2)
        p = os.path.join(cd, "0002_H-0002.json")
        ev = json.load(open(p, encoding="utf-8"))
        ev["prev_event_sha256"] = "0" * 64
        ev["event_sha256"] = event_digest(ev)   # 哈希自洽，但指针接不上
        json.dump(ev, open(p, "w", encoding="utf-8"), ensure_ascii=False)
        return check(A(d))[0]

    cases = [
        ("这一步没有交接留痕（现状）", L.NOT_SETUP, case_none),
        ("单环交接完整", L.PASS, case_single),
        ("三环链完整", L.PASS, case_three),
        ("链中间一环被删", L.FAIL, case_mid_deleted),
        ("某一环凭证被篡改", L.FAIL, case_event_tampered),
        ("目的端在交接后被改", L.FAIL, case_dest_changed),
        ("源文件交接后被删", L.FAIL, case_source_gone),
        ("源和目的内容不一样", L.FAIL, case_not_same),
        ("上一环指针被换成假的（哈希自洽）", L.FAIL, case_prev_broken),
    ]
    return L.selftest_suite(GATE_ID, VERSION, cases)


if __name__ == "__main__":
    sys.exit(L.main_guard(
        lambda: L.main_gate(GATE_ID, VERSION, "交接搬运与事件链", check, selftest),
        "g6_handoff"))
