# -*- coding: utf-8 -*-
"""g3b_ref.py —— 闸3B · 引用真实性（每条结论都得能在盘上指出具体那一行，并证明这行是什么）

和 3A 拆开的原因：提交真实性、引用真实性是两件不同的物理事实，
混在一个闸里，出了事分不清是哪一件假的。

专治：W-03 写下没有原文支撑的结论。

v1.1.0 为什么加 must_contain：
  只指向“一条非空行”不算证据 —— 空不空那行都算，随便指一行也能过。
  要能证明“我引的就是这段字”，就必须把那段原文写出来，或者登记文件哈希。
  这是 codex 指出的边界：引用必须附 must_contain 或原文哈希。

判据（只认盘上文件）：
  1. 交卷文件必须存在（没有 = NOT_SETUP）
  2. 文档里至少要有 1 处「路径:行号」引用（一条都没有 = FAIL）
  3. 每处引用：文件必须在盘上、行号不许超出总行数、那一行不许是空的
  4. 每处引用必须附以下之一，两样都没有 = FAIL：
       must_contain=<原文片段>   那一行必须真的含这个片段
       sha256=<64位>             必须和盘上文件实际哈希一致
  5. must_contain 写的片段不在那一行 = FAIL

做不到的，我不装能：这段程序核不了「这一行在语义上是否真的支持那个结论」，
那最后一层只有读全文的人判得了。

用法：
  python g3b_ref.py check --root D:\\... --doc 03_发送区\\执行回执.md
  python g3b_ref.py selftest
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib as L
import cond_engine as CE

GATE_ID = "G3B_REF"
VERSION = "1.2.1"

# 路径:行号。前缀必须长得像路径（含 . / \），这样 20:30 这种时间不会被误抓
REF = re.compile(r"([^\s\u3000，。；、（）()【】\[\]\"'<>|`]{2,}?):(\d{1,6})(?!\d)")
SHA64 = re.compile(r"([0-9a-fA-F]{64})")
MUST = re.compile(r"must_contain\s*[=:]\s*(.+?)(?:\s+sha256\s*[=:]|$)")


def _looks_like_path(s):
    if "://" in s:
        return False
    return any(ch in s for ch in (".", "/", "\\"))


def _resolve(root, ref):
    """引用可能是绝对路径、相对项目根。两个都试。"""
    if os.path.isabs(ref):
        return [ref]
    return [os.path.join(root, ref)]


def collect_refs(body):
    """返回 [(引用原文, 路径, 行号, 该行剩下的话)]，去重保序。"""
    out, seen = [], set()
    for line in body.splitlines():
        for m in REF.finditer(line):
            ref, ln = m.group(1), int(m.group(2))
            key = (ref, ln)
            if key in seen or not _looks_like_path(ref):
                continue
            seen.add(key)
            tail = line[m.end():]
            out.append((line[m.start():m.end()], ref, ln, tail))
    return out


def _must_of(tail):
    """这一行附的 must_contain 片段，没有返回空串。"""
    m = MUST.search(tail or "")
    if not m:
        return ""
    v = m.group(1).strip()
    return v.strip("`\"'「」“” ").strip()


def _legacy_check(a):
    root = a.root or ""
    doc = a.doc
    if not doc:
        if a.run_dir:
            for name in ("执行回执.md", "exec.md"):
                p = os.path.join(a.run_dir, name)
                if os.path.exists(p):
                    doc = p
                    break
    if not doc:
        return L.NOT_SETUP, ["没给要核的交卷文件（--doc 或 --run-dir）"], {}, {}
    if not os.path.isabs(doc):
        doc = os.path.join(root, doc)
    if not os.path.exists(doc):
        return L.NOT_SETUP, ["交卷文件不存在：%s" % doc], {}, {}

    body = L.read_text(doc)
    inputs = {os.path.basename(doc): L.sha256_file(doc)}
    measured = {"doc": os.path.basename(doc), "chars": len(body)}

    refs = collect_refs(body)
    measured["refs"] = len(refs)

    if not refs:
        return L.FAIL, ["一条「文件:行号」引用都没有：这份交卷里的结论全部不可核"], inputs, measured

    reasons = []
    checked = 0
    bound_must = 0
    bound_sha = 0

    for raw, ref, ln, tail in refs:
        hit = ""
        for c in _resolve(root, ref):
            if os.path.exists(c) and os.path.isfile(c):
                hit = c
                break
        if not hit:
            reasons.append("引的文件盘上没有：%s" % ref)
            continue
        lines = L.read_text(hit).splitlines()
        inputs[ref] = L.sha256_file(hit)
        if ln < 1 or ln > len(lines):
            reasons.append("行号超范围：%s:%d（文件只有 %d 行）" % (ref, ln, len(lines)))
            continue
        row = lines[ln - 1]
        if not row.strip():
            reasons.append("引的那一行是空的：%s:%d" % (ref, ln))
            continue

        want = _must_of(tail)
        shas = SHA64.findall(tail or "")
        if not want and not shas:
            reasons.append("引用没带证据：%s —— 只指到一行字，证明不了这行就是你说的那段。"
                           "请写 must_contain=<原文片段> 或 sha256=<64位>" % raw)
            continue

        if want:
            if want not in row:
                reasons.append("must_contain 写的那段不在 %s:%d 那一行里（写的是「%s」）"
                               % (ref, ln, want[:30]))
                continue
            bound_must += 1

        if shas:
            actual = L.sha256_file(hit)
            bad = [s for s in shas if s.lower() != actual]
            if bad:
                reasons.append("%s:%d 登记的 sha256 和盘上文件不符（登记 %s… 实际 %s…）"
                               % (ref, ln, bad[0][:12], actual[:12]))
                continue
            bound_sha += 1

        checked += 1

    measured["refs_ok"] = checked
    measured["bound_by_must_contain"] = bound_must
    measured["bound_by_sha256"] = bound_sha
    if reasons:
        return L.FAIL, reasons[:6], inputs, measured
    return L.PASS, ["%d 处引用都能在盘上核到具体那一行，且都带了证据（原文片段 %d、文件哈希 %d）"
                    % (checked, bound_must, bound_sha)], inputs, measured


# ---------------------------------------------------------------- 按条件卡判
CARD_ENV = "G3B_COND_CARD"
CARD_AUDIT_REL = os.path.join("00_流程状态", "AUDIT-A-20261213", "G3B_REF.cond.json")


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


def _gather_refs(root, body):
    """只取事实，不判。

    返回 (facts, tagged, inputs, measured)：
      facts  —— 交给条件卡比的值，键名跟卡里 {{extra.名字}} 对齐；
      tagged —— [(条件 id, 原因文本)]；
    逐处引用的检查顺序是物理依赖（文件不在，谈不上行号），不是判据；
    过不过由卡上的 range 说了算。
    """
    facts = {}
    tagged = []
    inputs = {}
    measured = {}

    refs = collect_refs(body)
    measured["refs"] = len(refs)
    if not refs:
        tagged.append(("C1", "一条「文件:行号」引用都没有：这份交卷里的结论全部不可核"))

    gone, oob, blank, noev, must_bad, sha_bad = [], [], [], [], [], []
    checked = bound_must = bound_sha = 0

    for raw, ref, ln, tail in refs:
        hit = ""
        for c in _resolve(root, ref):
            if os.path.exists(c) and os.path.isfile(c):
                hit = c
                break
        if not hit:
            t = "引的文件盘上没有：%s" % ref
            gone.append(t)
            tagged.append(("C2", t))
            continue
        lines = L.read_text(hit).splitlines()
        inputs[ref] = L.sha256_file(hit)
        if ln < 1 or ln > len(lines):
            t = "行号超范围：%s:%d（文件只有 %d 行）" % (ref, ln, len(lines))
            oob.append(t)
            tagged.append(("C3", t))
            continue
        row = lines[ln - 1]
        if not row.strip():
            t = "引的那一行是空的：%s:%d" % (ref, ln)
            blank.append(t)
            tagged.append(("C4", t))
            continue

        want = _must_of(tail)
        shas = SHA64.findall(tail or "")
        if not want and not shas:
            t = ("引用没带证据：%s —— 只指到一行字，证明不了这行就是你说的那段。"
                 "请写 must_contain=<原文片段> 或 sha256=<64位>" % raw)
            noev.append(t)
            tagged.append(("C5", t))
            continue

        if want:
            if want not in row:
                t = ("must_contain 写的那段不在 %s:%d 那一行里（写的是「%s」）"
                     % (ref, ln, want[:30]))
                must_bad.append(t)
                tagged.append(("C6", t))
                continue
            bound_must += 1

        if shas:
            actual = L.sha256_file(hit)
            bad = [s for s in shas if s.lower() != actual]
            if bad:
                t = ("%s:%d 登记的 sha256 和盘上文件不符（登记 %s… 实际 %s…）"
                     % (ref, ln, bad[0][:12], actual[:12]))
                sha_bad.append(t)
                tagged.append(("C7", t))
                continue
            bound_sha += 1

        checked += 1

    measured["refs_ok"] = checked
    measured["bound_by_must_contain"] = bound_must
    measured["bound_by_sha256"] = bound_sha

    facts["引用条数"] = len(refs)
    facts["引用文件不在盘上"] = " | ".join(gone)
    facts["行号超范围"] = " | ".join(oob)
    facts["引的是空行"] = " | ".join(blank)
    facts["引用没带证据"] = " | ".join(noev)
    facts["must片段不符"] = " | ".join(must_bad)
    facts["哈希不符"] = " | ".join(sha_bad)
    return facts, tagged, inputs, measured


def check(a):
    """v1.2.0 起按条件卡判：7 条判据全在卡里，这里只负责把盘上的事实交给引擎去比。

    卡不在才退回 _legacy_check，并在 reasons 里明说退回了 —— 不许悄悄退回。
    """
    root = a.root or ""
    doc = a.doc
    if not doc:
        if a.run_dir:
            for name in ("执行回执.md", "exec.md"):
                p = os.path.join(a.run_dir, name)
                if os.path.exists(p):
                    doc = p
                    break
    if not doc:
        return L.NOT_SETUP, ["没给要核的交卷文件（--doc 或 --run-dir）"], {}, {}
    if not os.path.isabs(doc):
        doc = os.path.join(root, doc)
    if not os.path.exists(doc):
        return L.NOT_SETUP, ["交卷文件不存在：%s" % doc], {}, {}

    body = L.read_text(doc)
    base_inputs = {os.path.basename(doc): L.sha256_file(doc)}
    base_measured = {"doc": os.path.basename(doc), "chars": len(body)}

    card, card_file = load_cond_card()
    if card is None:
        verdict, reasons, inputs, m = _legacy_check(a)
        return verdict, list(reasons) + [
            "条件卡没找到（找过：%s），这一轮退回写死的判据" % "；".join(card_paths())], inputs, m

    facts, tagged, inputs, measured = _gather_refs(root, body)
    measured.update(base_measured)

    ctx = CE.Ctx({}, root, extra=facts)
    rows = CE.evaluate(card, ctx)
    passed, bad = CE.judge(card, rows)
    bad_ids = set(r["id"] for r in bad)

    reasons = [t for cid, t in tagged if cid in bad_ids] + CE.warn_reasons(rows)
    ctx.inputs.update(base_inputs)
    ctx.inputs.update(inputs)

    measured.update(L.cond_card_meta(card, card_file))
    measured["conds"] = CE.summary(rows)
    measured["failed"] = [r["id"] for r in bad]

    if os.environ.get("G3B_SHADOW"):
        lv, lr, _li, _lm = _legacy_check(a)
        now = L.PASS if passed else L.FAIL
        print("SHADOW_LEGACY=%s" % lv)
        print("SHADOW_CARD=%s" % now)
        print("SHADOW_SAME=%s" % ("YES" if lv == now else "NO"))
        if lv != now:
            print("SHADOW_LEGACY_REASONS=%s" % " | ".join(lr))

    if passed:
        msg = ("%d 处引用都能在盘上核到具体那一行，且都带了证据（原文片段 %d、文件哈希 %d）"
               % (measured.get("refs_ok", 0), measured.get("bound_by_must_contain", 0),
                  measured.get("bound_by_sha256", 0)))
        return L.PASS, [msg], ctx.inputs, measured
    return L.FAIL, reasons, ctx.inputs, measured


# ---------------------------------------------------------------- 自测
def selftest():
    import tempfile

    def mk():
        d = tempfile.mkdtemp(prefix="g3b_")
        t = os.path.join(d, "源文件.txt")
        open(t, "w", encoding="utf-8").write("第一行\n这一行有关键词\n第三行\n")
        return d, t

    def A(root, doc):
        return type("A", (), {"root": root, "doc": doc, "run_dir": None})

    def case_none():
        return check(A(tempfile.mkdtemp(prefix="g3b_"), None))[0]

    def case_good_must():
        d, _ = mk()
        doc = os.path.join(d, "回执.md")
        open(doc, "w", encoding="utf-8").write(
            "# 回执\n改动见 源文件.txt:2 must_contain=关键\n")
        return check(A(d, doc))[0]

    def case_good_sha():
        d, t = mk()
        doc = os.path.join(d, "回执.md")
        open(doc, "w", encoding="utf-8").write(
            "# 回执\n改动见 源文件.txt:2 sha256=%s\n" % L.sha256_file(t))
        return check(A(d, doc))[0]

    def case_no_ref():
        d, _ = mk()
        doc = os.path.join(d, "回执.md")
        open(doc, "w", encoding="utf-8").write("# 回执\n我都做完了，全部通过。\n")
        return check(A(d, doc))[0]

    def case_file_missing():
        d, _ = mk()
        doc = os.path.join(d, "回执.md")
        open(doc, "w", encoding="utf-8").write(
            "# 回执\n改动见 根本不存在的.py:3 must_contain=x\n")
        return check(A(d, doc))[0]

    def case_line_oob():
        d, _ = mk()
        doc = os.path.join(d, "回执.md")
        open(doc, "w", encoding="utf-8").write(
            "# 回执\n改动见 源文件.txt:99 must_contain=关键\n")
        return check(A(d, doc))[0]

    def case_blank_line():
        d = tempfile.mkdtemp(prefix="g3b_")
        t = os.path.join(d, "空行.txt")
        open(t, "w", encoding="utf-8").write("第一行\n\n第三行\n")
        doc = os.path.join(d, "回执.md")
        open(doc, "w", encoding="utf-8").write(
            "# 回执\n改动见 空行.txt:2 must_contain=第三行\n")
        return check(A(d, doc))[0]

    def case_sha_bad():
        d, _ = mk()
        doc = os.path.join(d, "回执.md")
        open(doc, "w", encoding="utf-8").write(
            "# 回执\n改动见 源文件.txt:2 sha256=%s\n" % ("0" * 64))
        return check(A(d, doc))[0]

    def case_bare_ref():
        # v1.1.0 新增：只指行号、不带任何证据，必须拦住
        d, _ = mk()
        doc = os.path.join(d, "回执.md")
        open(doc, "w", encoding="utf-8").write("# 回执\n改动见 源文件.txt:2 这一行。\n")
        return check(A(d, doc))[0]

    def case_must_mismatch():
        # v1.1.0 新增：片段不在那一行，必须拦住
        d, _ = mk()
        doc = os.path.join(d, "回执.md")
        open(doc, "w", encoding="utf-8").write(
            "# 回执\n改动见 源文件.txt:1 must_contain=这一行有关键词\n")
        return check(A(d, doc))[0]

    cases = [
        ("没有交卷文件（现状）", L.NOT_SETUP, case_none),
        ("引用带 must_contain，片段真在那一行", L.PASS, case_good_must),
        ("引用带 sha256，哈希对得上", L.PASS, case_good_sha),
        ("一条引用都没有", L.FAIL, case_no_ref),
        ("引用的文件不存在", L.FAIL, case_file_missing),
        ("行号超出总行数", L.FAIL, case_line_oob),
        ("引的那一行是空的", L.FAIL, case_blank_line),
        ("同行 sha256 对不上", L.FAIL, case_sha_bad),
        ("只指行号、不带任何证据", L.FAIL, case_bare_ref),
        ("must_contain 的片段不在那一行", L.FAIL, case_must_mismatch),
    ]
    return L.selftest_suite(GATE_ID, VERSION, cases)


if __name__ == "__main__":
    sys.exit(L.main_guard(
        lambda: L.main_gate(GATE_ID, VERSION, "引用真实性", check, selftest),
        "g3b_ref"))
