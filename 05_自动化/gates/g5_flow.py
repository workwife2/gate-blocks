# -*- coding: utf-8 -*-
"""g5_flow.py —— 闸5 · 唯一现行流程

为什么留：存档版本可以同时存在，运行入口必须只解析一个现行流程。
原来的证据要降级：手册 118-124 行先写“全部转存档”，随后又列出 2.0/3.0/4.0/4.1，
只能证明手册保存了四套历史版本，不能证明“四套同时在跑”。

判据（只认盘上事实）：
  1. 项目里恰好一份 active_flow.json（出现多份 = 有人又开了一套，FAIL）
  2. 字段齐全：flow_id / version / file / file_sha256 / effective_at
  3. file 存在（相对 root 解析）
  4. 重算 file 的 sha256 必须等于登记的 file_sha256
     —— 这一条防的是“登记的是 A 版，实际跑的是 B 版”
  5. file 不许落在存档目录（存档/archive/_history/old/备份）

v1.1.0 起，上面这 5 条不再写死在 if 里，而是展开成 5 条编号条件放进条件卡：
  00_流程状态/AUDIT-A-20261213/G5_FLOW.cond.json  →  cond_engine.py 读卡、按区间比
改卡上 range 里的值就是改判据，这个文件一行不用动。
旧写死路径原样留在 _legacy_check；设 G5_SHADOW=1 让两条路各跑一遍、打印是否一致。

用法：
  python g5_flow.py check --root D:\\...\\自组织_skills_4.0
  python g5_flow.py selftest
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib as L
import cond_engine as CE

GATE_ID = "G5_FLOW"
VERSION = "1.1.1"
NAME = "active_flow.json"
REQUIRED = ["flow_id", "version", "file", "file_sha256", "effective_at"]
ARCHIVE_MARK = ("存档", "archive", "_history", "old", "备份", "历史")


def find_registries(root):
    """在 root 下找所有 active_flow.json（深度 3 层以内，够用且快）。"""
    hits = []
    root = os.path.abspath(root)
    for dirpath, dirnames, filenames in os.walk(root):
        depth = dirpath[len(root):].count(os.sep)
        if depth >= 3:
            dirnames[:] = []
        dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__", "node_modules", "_results")]
        if NAME in filenames:
            hits.append(os.path.join(dirpath, NAME))
    return hits


def _legacy_check(a):
    """v1.0 的判据，原样保留。

    两个用途：条件卡不在时兜底；开了 G5_SHADOW 时拿它跟条件卡的结果对照。
    两条路给出不同结论，就是卡里某一条写错了 —— 必须当场看见。
    """
    root = a.root
    if not root or not os.path.isdir(root):
        return L.FAIL, ["--root 不存在或不是目录：%s" % root], {}, {}

    regs = find_registries(root)
    measured = {"registries": len(regs), "found": [os.path.relpath(p, root) for p in regs]}
    if not regs:
        return L.NOT_SETUP, [
            "项目里还没有 %s：现行流程没有做过程序登记，谁在跑哪一版全靠自觉" % NAME,
            "接入办法：写一份 %s，登记 flow_id / version / file / file_sha256 / effective_at" % NAME,
        ], {}, measured
    if len(regs) > 1:
        return L.FAIL, ["%s 有 %d 份，同时登记了多套现行流程：%s"
                        % (NAME, len(regs), "; ".join(measured["found"][:4]))], {}, measured

    reg_path = regs[0]
    data, err = L.read_json(reg_path)
    if data is None:
        return L.FAIL, ["登记文件读不了：%s" % err], {}, measured

    reasons = []
    miss = [k for k in REQUIRED if not data.get(k)]
    if miss:
        reasons.append("登记缺字段：%s" % "、".join(miss))

    flow_file = data.get("file") or ""
    full = flow_file if os.path.isabs(flow_file) else os.path.join(root, flow_file)
    inputs = {NAME: L.sha256_file(reg_path)}
    measured["flow_file"] = flow_file

    if not flow_file:
        reasons.append("登记里没写 file，不知道现行流程是哪一份")
    elif not os.path.exists(full):
        reasons.append("登记的现行流程文件不存在：%s" % flow_file)
    else:
        actual = L.sha256_file(full)
        inputs[flow_file] = actual
        measured["sha256_actual"] = actual[:16]
        measured["sha256_registered"] = (data.get("file_sha256") or "")[:16]
        if actual != data.get("file_sha256"):
            reasons.append("登记的和盘上的不是同一份：登记 %s…，实测 %s…（文件被改过没重新登记）"
                           % ((data.get("file_sha256") or "")[:12], actual[:12]))

    low = flow_file.replace("/", "\\").lower()
    hit = [m for m in ARCHIVE_MARK if m in low]
    if hit:
        reasons.append("现行流程指向存档目录（命中「%s」）：%s —— 存档只能追溯，不能当现行跑"
                       % (hit[0], flow_file))

    measured["flow_id"] = data.get("flow_id")
    measured["version"] = data.get("version")

    if reasons:
        return L.FAIL, reasons, inputs, measured
    return L.PASS, ["现行流程唯一且哈希对得上：%s v%s → %s"
                    % (data.get("flow_id"), data.get("version"), flow_file)], inputs, measured


# ---------------------------------------------------------------- 按条件卡判
CARD_ENV = "G5_COND_CARD"
CARD_NAME = "g5_flow.cond.json"
CARD_AUDIT_REL = os.path.join("00_流程状态", "AUDIT-A-20261213", "G5_FLOW.cond.json")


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


def check(a):
    """v1.1.0 起按条件卡判：5 条全在卡里，这里只负责把盘上的值交给引擎去比。

    卡不在才退回 _legacy_check，并在 reasons 里明说退回了 —— 不许悄悄退回。
    """
    root = a.root
    if not root or not os.path.isdir(root):
        return L.FAIL, ["--root 不存在或不是目录：%s" % root], {}, {}

    regs = find_registries(root)
    measured = {"registries": len(regs),
                "found": [os.path.relpath(p, root) for p in regs]}
    if not regs:
        return L.NOT_SETUP, [
            "项目里还没有 %s：现行流程没有做过程序登记，谁在跑哪一版全靠自觉" % NAME,
            "接入办法：写一份 %s，登记 flow_id / version / file / file_sha256 / effective_at" % NAME,
        ], {}, measured

    card, card_file = load_cond_card()
    if card is None:
        verdict, reasons, inputs, m = _legacy_check(a)
        return verdict, list(reasons) + [
            "条件卡没找到（找过：%s），这一轮退回写死的判据" % "；".join(card_paths())], inputs, m

    # 恰好一份登记时才挑它来读；多了不挑任何一份（由 C1 拦），少了上面已返回未接入
    reg_path = regs[0] if len(regs) == 1 else ""
    data = {}
    if reg_path:
        data, err = L.read_json(reg_path)
        if data is None:
            return L.FAIL, ["登记文件读不了：%s" % err], {}, measured

    flow_rel = data.get("file") or ""
    if flow_rel and os.path.isabs(flow_rel):
        flow_abs = flow_rel
    elif flow_rel:
        flow_abs = os.path.join(root, flow_rel)
    else:
        flow_abs = ""

    ctx = CE.Ctx({}, root, extra={
        "登记文件路径": reg_path,
        "现行文件相对路径": flow_rel,
        "现行文件绝对路径": flow_abs,
        "登记哈希": data.get("file_sha256") or "",
    })
    rows = CE.evaluate(card, ctx)
    passed, bad = CE.judge(card, rows)

    reasons = [CE.row_reason(r) for r in bad] + CE.warn_reasons(rows)

    if reg_path:
        try:
            ctx.inputs[NAME] = L.sha256_file(reg_path)
        except L.LibError:
            pass        # 登记文件在、但读不了：上面 read_json 已拦，这里不重复报

    by_id = dict((r["id"], r) for r in rows)
    measured.update(L.cond_card_meta(card, card_file))
    measured["conds"] = CE.summary(rows)
    measured["failed"] = [r["id"] for r in bad]
    measured["flow_id"] = data.get("flow_id")
    measured["version"] = data.get("version")
    measured["flow_file"] = flow_rel
    if by_id.get("C4"):
        act = by_id["C4"].get("actual")
        measured["sha256_actual"] = (str(act) if act else "")[:16]
        measured["sha256_registered"] = (data.get("file_sha256") or "")[:16]

    # 影子对比：开了就新旧两条路各跑一遍，不一样当场喊出来
    if os.environ.get("G5_SHADOW"):
        lv, lr, _li, _lm = _legacy_check(a)
        now = L.PASS if passed else L.FAIL
        print("SHADOW_LEGACY=%s" % lv)
        print("SHADOW_CARD=%s" % now)
        print("SHADOW_SAME=%s" % ("YES" if lv == now else "NO"))
        if lv != now:
            print("SHADOW_LEGACY_REASONS=%s" % " | ".join(lr))

    if passed:
        return L.PASS, ["现行流程唯一且哈希对得上：%s v%s → %s"
                        % (data.get("flow_id"), data.get("version"), flow_rel)], \
               ctx.inputs, measured
    return L.FAIL, reasons, ctx.inputs, measured


# ---------------------------------------------------------------- 自测
def selftest():
    import json
    import tempfile

    def mk(**kw):
        d = tempfile.mkdtemp(prefix="g5_")
        flow = os.path.join(d, "流程.md")
        open(flow, "w", encoding="utf-8").write("# 现行流程 v4.0 四步\n")
        reg = {
            "flow_id": "FLOW-4.0",
            "version": "4.0",
            "file": "流程.md",
            "file_sha256": L.sha256_file(flow),
            "effective_at": "2026-12-05 20:00:00",
        }
        reg.update(kw)
        return d, reg

    def save(d, reg, name=NAME):
        p = os.path.join(d, name)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(reg, f, ensure_ascii=False, indent=2)
        return p

    def A(root):
        return type("A", (), {"root": root})

    def case_none():
        d = tempfile.mkdtemp(prefix="g5_")
        return check(A(d))[0]

    def case_good():
        d, reg = mk()
        save(d, reg)
        return check(A(d))[0]

    def case_hash_mismatch():
        d, reg = mk()
        reg["file_sha256"] = "0" * 64
        save(d, reg)
        return check(A(d))[0]

    def case_two_regs():
        d, reg = mk()
        save(d, reg)
        os.makedirs(os.path.join(d, "sub"))
        save(os.path.join(d, "sub"), reg)
        return check(A(d))[0]

    def case_missing_field():
        d, reg = mk()
        reg.pop("effective_at")
        save(d, reg)
        return check(A(d))[0]

    def case_archive():
        d = tempfile.mkdtemp(prefix="g5_")
        os.makedirs(os.path.join(d, "存档"))
        flow = os.path.join(d, "存档", "旧流程.md")
        open(flow, "w", encoding="utf-8").write("# 旧\n")
        save(d, {"flow_id": "FLOW-3.0", "version": "3.0", "file": "存档\\旧流程.md",
                 "file_sha256": L.sha256_file(flow), "effective_at": "2026-01-01 00:00:00"})
        return check(A(d))[0]

    def case_file_gone():
        d, reg = mk()
        os.remove(os.path.join(d, "流程.md"))
        save(d, reg)
        return check(A(d))[0]

    def _with_card(mutate, root):
        """拿现成的条件卡改一处，存成临时卡指给 check 用，跑完还原环境变量。"""
        card, _ = load_cond_card()
        if card is None:
            return "NO_COND_CARD"
        c = json.loads(json.dumps(card, ensure_ascii=False))
        if mutate(c) is False:
            return "MUTATE_MISS"
        tmp = os.path.join(root, "_override.cond.json")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False)
        old = os.environ.get(CARD_ENV)
        os.environ[CARD_ENV] = tmp
        try:
            return check(A(root))[0]
        finally:
            if old is None:
                os.environ.pop(CARD_ENV, None)
            else:
                os.environ[CARD_ENV] = old

    def case_card_moves_threshold():
        """把 C1 的区间改成「要 2 份才算过」，原本合法的盘必须变成拦住 —— 证明判据真的读卡。"""
        d, reg = mk()
        save(d, reg)

        def mut(c):
            for row in c.get("conds") or []:
                if row.get("id") == "C1":
                    row.setdefault("range", {})["value"] = 2
                    return True
            return False

        return _with_card(mut, d)

    def case_card_off():
        """把 C5 从 block 改成 off，指向存档目录的登记就不再被拦 —— 证明 on_fail 真在起作用。"""
        d = tempfile.mkdtemp(prefix="g5_")
        os.makedirs(os.path.join(d, "存档"))
        flow = os.path.join(d, "存档", "旧流程.md")
        open(flow, "w", encoding="utf-8").write("# 旧\n")
        save(d, {"flow_id": "FLOW-3.0", "version": "3.0", "file": "存档\\旧流程.md",
                 "file_sha256": L.sha256_file(flow), "effective_at": "2026-01-01 00:00:00"})

        def mut(c):
            for row in c.get("conds") or []:
                if row.get("id") == "C5":
                    row["on_fail"] = "off"
                    return True
            return False

        return _with_card(mut, d)

    cases = [
        ("没有任何登记（现状）", L.NOT_SETUP, case_none),
        ("唯一登记、哈希对得上", L.PASS, case_good),
        ("登记哈希和盘上文件不符", L.FAIL, case_hash_mismatch),
        ("同时登记了两套现行流程", L.FAIL, case_two_regs),
        ("登记缺 effective_at", L.FAIL, case_missing_field),
        ("现行流程指向存档目录", L.FAIL, case_archive),
        ("登记的文件被删了", L.FAIL, case_file_gone),
        ("改卡里 C1 的区间，判定跟着变（证明判据读卡）", L.FAIL, case_card_moves_threshold),
        ("把 C5 改成 off，它就不拦了", L.PASS, case_card_off),
    ]
    return L.selftest_suite(GATE_ID, VERSION, cases)


if __name__ == "__main__":
    sys.exit(L.main_guard(
        lambda: L.main_gate(GATE_ID, VERSION, "唯一现行流程", check, selftest),
        "g5_flow"))
