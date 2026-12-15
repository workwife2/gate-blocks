# -*- coding: utf-8 -*-
"""g4_current.py —— 闸4 · 收口前：每个卡号只能有一个“当前有效版本”指针

为什么要改口径：原来的意思是“一条线最多两份文件”，那个阈值没有盘面数据支持，
而且多版本本身是合法的（谁不改几版）。真正的问题是——
程序不知道哪一份是当前有效版本，人也不知道。
证据：FLOW-01 编号 12–16 实有 9 份文件；按 FLOW-01 前缀检查能命中 16 份。

v1.1.0 为什么加 --cards-manifest：
  只看“已经存在的指针”，等于只查主动登记过的那几个卡号。
  某个卡目录压根没登记 CURRENT.json，它就被漏掉了 —— 那正是最该拦的情况。
  给了清单，清单上每个卡目录都必须有指针，缺一个就是 FAIL。

判据（只认盘上事实）：
  1. 一个指针都没有 = NOT_SETUP
  2. 给了 --cards-manifest：清单上每个卡目录都必须有 CURRENT.json，缺即 FAIL
  3. 同一卡号只能有一份 CURRENT.json（多份 = 两个“当前”，等于没有当前）
  4. 字段齐全：card_id / current_file / file_sha256 / updated_at
  5. current_file 必须存在，且 sha256 必须等于登记的 file_sha256

用法：
  python g4_current.py check --root D:\\...\\03_发送区
  python g4_current.py check --root D:\\... --cards-manifest 卡目录清单.txt
  python g4_current.py selftest
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib as L
import cond_engine as CE

GATE_ID = "G4_CURRENT"
VERSION = "1.2.1"
NAME = "CURRENT.json"
REQUIRED = ["card_id", "current_file", "file_sha256", "updated_at"]


def find_pointers(root):
    hits = []
    root = os.path.abspath(root)
    for dirpath, dirnames, filenames in os.walk(root):
        depth = dirpath[len(root):].count(os.sep)
        if depth >= 4:
            dirnames[:] = []
        dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__", "node_modules", "_results")]
        if NAME in filenames:
            hits.append(os.path.join(dirpath, NAME))
    return hits


def read_manifest(root, path):
    """清单：每行一个卡目录（相对项目根），支持逗号/分号分隔，忽略 # 注释和空行。"""
    full = path if os.path.isabs(path) else os.path.join(root, path)
    if not os.path.exists(full):
        return [], "清单文件不存在：%s" % path
    out, seen = [], set()
    body = L.read_text(full)
    for line in body.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        for part in line.replace("；", ";").replace(",", ";").replace("，", ";").split(";"):
            part = part.strip().strip("`\"'")
            if not part or part in seen:
                continue
            seen.add(part)
            out.append(part)
    return out, ""


def _legacy_check(a):
    """v1.0 判据，原样保留。

    两个用途：条件卡不在时兜底；开了 G4_SHADOW 时拿它跟卡的结果对照。
    """
    root = a.root
    if not root or not os.path.isdir(root):
        return L.FAIL, ["--root 不存在或不是目录：%s" % root], {}, {}

    ptrs = find_pointers(root)
    measured = {"pointers": len(ptrs),
                "found": [os.path.relpath(p, root) for p in ptrs][:8]}

    reasons = []
    inputs = {}

    # 0. 清单上每个卡目录都必须有指针（v1.1.0）
    manifest = getattr(a, "cards_manifest", None)
    listed = []
    if manifest:
        listed, err = read_manifest(root, manifest)
        if err:
            return L.FAIL, [err], {}, measured
        missing = []
        for name in listed:
            d = name if os.path.isabs(name) else os.path.join(root, name)
            if not os.path.isdir(d):
                missing.append("%s（目录本身不存在）" % name)
                continue
            if not os.path.exists(os.path.join(d, NAME)):
                missing.append(name)
        measured["cards_listed"] = len(listed)
        measured["cards_missing_pointer"] = missing[:8]
        if missing:
            reasons.append("清单上这 %d 个卡目录没有 %s：%s"
                           % (len(missing), NAME, "; ".join(missing[:6])))
    elif not ptrs:
        return L.NOT_SETUP, [
            "一个 %s 都没有：每个卡号到底哪一版算数，程序不知道，人也不知道" % NAME,
            "接入办法：每个卡号目录放一份 %s，写 card_id / current_file / file_sha256 / updated_at；"
            "或用 --cards-manifest 给出卡目录清单，清单上的目录缺指针一律拦住" % NAME,
        ], {}, measured

    if not ptrs:
        # 有清单但一个指针都没有：上面已经记了缺指针，这里直接 FAIL
        return L.FAIL, reasons, inputs, measured

    # 按 card_id 分组（读不出来就用所在目录名兜底）
    groups = {}
    parsed = {}
    for p in ptrs:
        data, err = L.read_json(p)
        key = ""
        if isinstance(data, dict) and data.get("card_id"):
            key = str(data["card_id"])
        else:
            key = os.path.basename(os.path.dirname(p))
        groups.setdefault(key, []).append(p)
        parsed[p] = (data, err)

    dup = {k: v for k, v in groups.items() if len(v) > 1}
    for k, v in dup.items():
        reasons.append("卡号 %s 有 %d 份「当前」指针，等于没有当前：%s"
                       % (k, len(v), "; ".join(os.path.relpath(x, root) for x in v[:4])))

    ok_count = 0
    for p, (data, err) in parsed.items():
        if data is None:
            reasons.append("指针读不了：%s（%s）" % (os.path.relpath(p, root), err))
            continue
        miss = [k for k in REQUIRED if data.get(k) in (None, "")]
        if miss:
            reasons.append("%s 缺字段：%s" % (os.path.relpath(p, root), "、".join(miss)))
            continue
        base = os.path.dirname(p)
        cur = data["current_file"]
        full = cur if os.path.isabs(cur) else os.path.join(base, cur)
        if not os.path.exists(full):
            alt = os.path.join(root, cur)
            full = alt if os.path.exists(alt) else full
        if not os.path.exists(full):
            reasons.append("%s 指向的文件不存在：%s" % (os.path.relpath(p, root), cur))
            continue
        actual = L.sha256_file(full)
        inputs[os.path.relpath(full, root)] = actual
        if actual != data["file_sha256"]:
            reasons.append("%s 指向的文件已经不是登记那一版：登记 %s…，盘上 %s…"
                           % (os.path.relpath(p, root),
                              str(data["file_sha256"])[:12], actual[:12]))
            continue
        ok_count += 1

    measured["cards"] = len(groups)
    measured["cards_ok"] = ok_count

    if reasons:
        return L.FAIL, reasons[:8], inputs, measured
    msg = "%d 个卡号各有且只有一个当前指针，指向的文件哈希都对得上" % len(groups)
    if listed:
        msg = "清单上 %d 个卡目录都有指针；%s" % (len(listed), msg)
    return L.PASS, [msg], inputs, measured


# ---------------------------------------------------------------- 按条件卡判
CARD_ENV = "G4_COND_CARD"
CARD_NAME = "g4_current.cond.json"
CARD_AUDIT_REL = os.path.join("00_流程状态", "AUDIT-A-20261213", "G4_CURRENT.cond.json")


def card_paths():
    here = os.path.dirname(os.path.abspath(__file__))
    up2 = os.path.dirname(os.path.dirname(here))
    out = []
    if os.environ.get(CARD_ENV):
        out.append(os.environ[CARD_ENV])
    out.append(os.path.join(here, CARD_NAME))
    out.append(os.path.join(up2, CARD_AUDIT_REL))
    return out


def load_cond_card():
    """读条件卡。找不到或读坏了返回 (None, "")，由调用方退回写死的判据并明说。"""
    for p in card_paths():
        if os.path.exists(p):
            data, _err, sha = L.read_json_with_sha(p)
            if data is not None and isinstance(data, dict) and data.get("conds"):
                data["_raw_sha256"] = sha
                return data, p
    return None, ""


def _gather(root, ptrs, listed):
    """只取事实，不判。

    返回 (facts, tagged, inputs, measured, groups)：
      facts  —— 交给条件卡比的值，键名跟卡里 {{extra.名字}} 对齐；
      tagged —— [(条件 id, 原因文本)]，顺序就是旧判据的报错顺序；
    逐项循环留在这里，是因为卡语言只有 measure/range/when 三层、不做遍历；
    循环只负责把事实取出来，过不过仍然由卡上的 range 说了算。
    """
    facts = {}
    tagged = []
    inputs = {}
    measured = {"pointers": len(ptrs),
                "found": [os.path.relpath(p, root) for p in ptrs][:8]}

    miss = []
    for name in listed:
        d = name if os.path.isabs(name) else os.path.join(root, name)
        if not os.path.isdir(d):
            miss.append("%s（目录本身不存在）" % name)
            continue
        if not os.path.exists(os.path.join(d, NAME)):
            miss.append(name)
    if listed:
        measured["cards_listed"] = len(listed)
        measured["cards_missing_pointer"] = miss[:8]
    if miss:
        tagged.append(("C2", "清单上这 %d 个卡目录没有 %s：%s"
                       % (len(miss), NAME, "; ".join(miss[:6]))))

    groups, parsed = {}, {}
    for p in ptrs:
        data, err = L.read_json(p)
        if isinstance(data, dict) and data.get("card_id"):
            key = str(data["card_id"])
        else:
            key = os.path.basename(os.path.dirname(p))
        groups.setdefault(key, []).append(p)
        parsed[p] = (data, err)

    for k, v in groups.items():
        if len(v) > 1:
            tagged.append(("C3", "卡号 %s 有 %d 份「当前」指针，等于没有当前：%s"
                           % (k, len(v), "; ".join(os.path.relpath(x, root) for x in v[:4]))))

    unread, field_miss, gone, badhash = [], [], [], []
    ok_count = 0
    for p, (data, err) in parsed.items():
        if data is None:
            t = "指针读不了：%s（%s）" % (os.path.relpath(p, root), err)
            unread.append(t)
            tagged.append(("C4", t))
            continue
        m = [k for k in REQUIRED if data.get(k) in (None, "")]
        if m:
            t = "%s 缺字段：%s" % (os.path.relpath(p, root), "、".join(m))
            field_miss.append(t)
            tagged.append(("C5", t))
            continue
        base = os.path.dirname(p)
        cur = data["current_file"]
        full = cur if os.path.isabs(cur) else os.path.join(base, cur)
        if not os.path.exists(full):
            alt = os.path.join(root, cur)
            full = alt if os.path.exists(alt) else full
        if not os.path.exists(full):
            t = "%s 指向的文件不存在：%s" % (os.path.relpath(p, root), cur)
            gone.append(t)
            tagged.append(("C6", t))
            continue
        actual = L.sha256_file(full)
        inputs[os.path.relpath(full, root)] = actual
        if actual != data["file_sha256"]:
            t = ("%s 指向的文件已经不是登记那一版：登记 %s…，盘上 %s…"
                 % (os.path.relpath(p, root), str(data["file_sha256"])[:12], actual[:12]))
            badhash.append(t)
            tagged.append(("C7", t))
            continue
        ok_count += 1

    measured["cards"] = len(groups)
    measured["cards_ok"] = ok_count

    facts["指针份数"] = len(ptrs)
    facts["清单给没给"] = "yes" if listed else ""
    facts["清单缺失指针"] = " | ".join(miss)
    facts["重复卡号"] = " | ".join(
        [k for k, v in groups.items() if len(v) > 1])
    facts["指针读不了"] = " | ".join(unread)
    facts["缺字段项"] = " | ".join(field_miss)
    facts["指向文件不存在"] = " | ".join(gone)
    facts["哈希不符项"] = " | ".join(badhash)
    return facts, tagged, inputs, measured, groups


def check(a):
    """v1.2.0 起按条件卡判：7 条判据全在卡里，这里只负责把盘上的事实交给引擎去比。

    卡不在才退回 _legacy_check，并在 reasons 里明说退回了 —— 不许悄悄退回。
    """
    root = a.root
    if not root or not os.path.isdir(root):
        return L.FAIL, ["--root 不存在或不是目录：%s" % root], {}, {}

    ptrs = find_pointers(root)
    measured = {"pointers": len(ptrs),
                "found": [os.path.relpath(p, root) for p in ptrs][:8]}

    manifest = getattr(a, "cards_manifest", None)
    listed = []
    if manifest:
        listed, err = read_manifest(root, manifest)
        if err:
            return L.FAIL, [err], {}, measured
    elif not ptrs:
        return L.NOT_SETUP, [
            "一个 %s 都没有：每个卡号到底哪一版算数，程序不知道，人也不知道" % NAME,
            "接入办法：每个卡号目录放一份 %s，写 card_id / current_file / file_sha256 / updated_at；"
            "或用 --cards-manifest 给出卡目录清单，清单上的目录缺指针一律拦住" % NAME,
        ], {}, measured

    card, card_file = load_cond_card()
    if card is None:
        verdict, reasons, inputs, m = _legacy_check(a)
        return verdict, list(reasons) + [
            "条件卡没找到（找过：%s），这一轮退回写死的判据" % "；".join(card_paths())], inputs, m

    facts, tagged, inputs, measured, groups = _gather(root, ptrs, listed)

    ctx = CE.Ctx({}, root, extra=facts)
    rows = CE.evaluate(card, ctx)
    passed, bad = CE.judge(card, rows)
    bad_ids = set(r["id"] for r in bad)

    reasons = [t for cid, t in tagged if cid in bad_ids] + CE.warn_reasons(rows)
    ctx.inputs.update(inputs)

    measured.update(L.cond_card_meta(card, card_file))
    measured["conds"] = CE.summary(rows)
    measured["failed"] = [r["id"] for r in bad]

    # 影子对比：开了就新旧两条路各跑一遍，不一样当场喊出来
    if os.environ.get("G4_SHADOW"):
        lv, lr, _li, _lm = _legacy_check(a)
        now = L.PASS if passed else L.FAIL
        print("SHADOW_LEGACY=%s" % lv)
        print("SHADOW_CARD=%s" % now)
        print("SHADOW_SAME=%s" % ("YES" if lv == now else "NO"))
        if lv != now:
            print("SHADOW_LEGACY_REASONS=%s" % " | ".join(lr))

    if passed:
        msg = "%d 个卡号各有且只有一个当前指针，指向的文件哈希都对得上" % len(groups)
        if listed:
            msg = "清单上 %d 个卡目录都有指针；%s" % (len(listed), msg)
        return L.PASS, [msg], ctx.inputs, measured
    return L.FAIL, reasons, ctx.inputs, measured


# ---------------------------------------------------------------- 自测
def selftest():
    import tempfile

    def mk():
        d = tempfile.mkdtemp(prefix="g4_")
        card_dir = os.path.join(d, "F2-04A")
        os.makedirs(card_dir)
        cur = os.path.join(card_dir, "执行回执_v3.md")
        open(cur, "w", encoding="utf-8").write("# 回执 v3\n最终版\n")
        ptr = {"card_id": "F2-04A", "current_file": "执行回执_v3.md",
               "file_sha256": L.sha256_file(cur), "updated_at": "2026-12-05 20:00:00"}
        return d, card_dir, cur, ptr

    def save(card_dir, ptr, name=NAME):
        with open(os.path.join(card_dir, name), "w", encoding="utf-8") as f:
            json.dump(ptr, f, ensure_ascii=False, indent=2)

    def A(root, cards_manifest=None):
        return type("A", (), {"root": root, "cards_manifest": cards_manifest})

    def case_none():
        return check(A(tempfile.mkdtemp(prefix="g4_")))[0]

    def case_good():
        d, cd, _, ptr = mk()
        save(cd, ptr)
        return check(A(d))[0]

    def case_target_changed():
        d, cd, cur, ptr = mk()
        save(cd, ptr)
        open(cur, "w", encoding="utf-8").write("# 回执 v3\n偷偷改了\n")
        return check(A(d))[0]

    def case_target_gone():
        d, cd, cur, ptr = mk()
        save(cd, ptr)
        os.remove(cur)
        return check(A(d))[0]

    def case_two_pointers():
        d, cd, _, ptr = mk()
        save(cd, ptr)
        sub = os.path.join(d, "F2-04A_old")
        os.makedirs(sub)
        save(sub, dict(ptr))
        return check(A(d))[0]

    def case_missing_field():
        d, cd, _, ptr = mk()
        ptr.pop("updated_at")
        save(cd, ptr)
        return check(A(d))[0]

    def case_manifest_missing_one():
        # v1.1.0 新增：清单上两个卡目录，只有一个登记了指针
        d, cd, _, ptr = mk()
        save(cd, ptr)
        other = os.path.join(d, "F2-04B")
        os.makedirs(other)
        open(os.path.join(other, "执行回执.md"), "w", encoding="utf-8").write("# 回执\n")
        man = os.path.join(d, "清单.txt")
        open(man, "w", encoding="utf-8").write("F2-04A\nF2-04B\n")
        return check(A(d, man))[0]

    def case_manifest_all_ok():
        d, cd, _, ptr = mk()
        save(cd, ptr)
        other = os.path.join(d, "F2-04B")
        os.makedirs(other)
        cur2 = os.path.join(other, "执行回执.md")
        open(cur2, "w", encoding="utf-8").write("# 回执 B\n")
        save(other, {"card_id": "F2-04B", "current_file": "执行回执.md",
                     "file_sha256": L.sha256_file(cur2),
                     "updated_at": "2026-12-05 20:10:00"})
        man = os.path.join(d, "清单.txt")
        open(man, "w", encoding="utf-8").write("F2-04A\nF2-04B\n")
        return check(A(d, man))[0]

    cases = [
        ("一个当前指针都没有（现状）", L.NOT_SETUP, case_none),
        ("每个卡号一个指针、哈希对得上", L.PASS, case_good),
        ("指针指向的文件被改过", L.FAIL, case_target_changed),
        ("指针指向的文件被删了", L.FAIL, case_target_gone),
        ("同一卡号出现两份当前指针", L.FAIL, case_two_pointers),
        ("指针缺 updated_at", L.FAIL, case_missing_field),
        ("清单上有个卡目录没登记指针", L.FAIL, case_manifest_missing_one),
        ("清单上每个卡目录都有指针", L.PASS, case_manifest_all_ok),
    ]
    return L.selftest_suite(GATE_ID, VERSION, cases)


if __name__ == "__main__":
    sys.exit(L.main_guard(
        lambda: L.main_gate(GATE_ID, VERSION, "唯一当前指针", check, selftest),
        "g4_current"))
