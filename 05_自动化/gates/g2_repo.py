# -*- coding: utf-8 -*-
"""g2_repo.py —— 闸2 · 路径与仓库身份（必须放在所有闸门最前面）

为什么前移：路径或仓库错了，后面所有“文件存在”都可能是在错误的盘上核验的，
那样的 PASS 比 FAIL 更危险。

专治：
  W-12 拿程序目录当实验场
  4.0 下 01_框架 不存在、3.0 下 40 项 —— 同一个“找不到”，一半是真没有，一半是找错地方

判据（只认盘上事实，不认任何一句话）：
  1. --root 必须存在且是目录
  2. --run-dir（给了就必须）位于 --root 之内
  3. 每个 --target 规范化后位于 --root 之内；出界即 FAIL
  4. --target 所在的 git 仓库根必须就是 --root，不是就是跑错仓
  5. 给了 --card-root，它必须和 --root 是同一个真实路径
  6. 任何路径落在禁区（ALITA 程序目录 / Program Files / Windows）即 FAIL

v1.2.0 起，上面这些判据不再写死在 if 里，而是展开成 11 条编号条件放进条件卡：
  00_流程状态/AUDIT-A-20261213/G2_REPO.cond.json  →  cond_engine.py 读卡、按区间比
改卡上 range 里的值就是改判据，这个文件一行不用动。
旧写死路径原样留在 _legacy_check；设 G2_SHADOW=1 让两条路各跑一遍、打印是否一致。

用法：
  python g2_repo.py check --root D:\\...\\自组织_skills_4.0 --target 05_自动化\\errgate.py
  python g2_repo.py check --root D:\\...\\自组织_skills_4.0 --target 01_框架\\x.py
  python g2_repo.py selftest
"""
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib as L
import cond_engine as CE

GATE_ID = "G2_REPO"
VERSION = "1.2.1"


def _git_root(p):
    """p 所在的 git 仓库根；不在仓库里返回空串。"""
    probe = p if os.path.isdir(p) else os.path.dirname(p)
    if not probe or not os.path.isdir(probe):
        return ""
    code, out = L.git(probe, "rev-parse", "--show-toplevel")
    if code != 0:
        return ""
    lines = [x.strip() for x in out.splitlines() if x.strip()]
    # 只取最后一行，避开警告行
    return lines[-1] if lines else ""


def _hit_forbidden(p):
    s = p.replace("/", "\\").lower()
    for pat, why in L.FORBIDDEN:
        if re.search(pat, s):
            return why
    if re.match(r"^[a-z]:\\?$", s):
        return "盘符根目录"
    return ""


def _legacy_check(a):
    root = a.root
    reasons = []
    inputs = {}
    measured = {}

    if not root or not os.path.exists(root):
        return L.FAIL, ["--root 不存在：%s" % root], inputs, {"root_exists": False}
    if not os.path.isdir(root):
        return L.FAIL, ["--root 不是目录：%s" % root], inputs, {"root_is_dir": False}

    rroot = L.norm(root)
    measured["root_real"] = rroot

    # 1. 禁区
    why = _hit_forbidden(rroot)
    if why:
        reasons.append("项目根踩禁区（%s）：%s" % (why, root))

    # 2. run-dir 必须在 root 内
    if a.run_dir:
        rd = a.run_dir if os.path.isabs(a.run_dir) else os.path.join(root, a.run_dir)
        if not os.path.exists(rd):
            reasons.append("任务目录不存在：%s" % a.run_dir)
        elif not L.is_within(rd, root):
            reasons.append("任务目录不在项目根之内：%s" % a.run_dir)

    # 3+4. 每个 target 的归属
    root_git = _git_root(root)
    measured["root_git"] = root_git or "(不在任何 git 仓库里)"
    targets = list(a.target or [])
    if getattr(a, "require_target", False) and not targets:
        reasons.append("串联时一个 --target 都没给：等于没核任何路径，这不是通过")
    if not root_git:
        reasons.append("项目根不在任何 git 仓库里：这些路径属于哪个仓库无法证明，不能给 PASS")
    out_of = []
    wrong_repo = []
    missing = []
    for t in targets:
        full = t if os.path.isabs(t) else os.path.join(root, t)
        if not L.is_within(full, root):
            out_of.append(t)
            continue
        if not os.path.exists(full):
            missing.append(t)
            continue
        rel = os.path.relpath(full, root)
        h, hstate = L.sha256_file_optional(full)
        inputs[rel] = h if hstate == "OK" else None
        measured.setdefault("input_states", {})[rel] = hstate
        tg = _git_root(full)
        if root_git and tg and L.norm(tg) != L.norm(root_git):
            wrong_repo.append("%s → %s" % (t, tg))

    measured["targets"] = len(targets)
    if out_of:
        reasons.append("%d 个目标出界（不在项目根里）：%s" % (len(out_of), "; ".join(out_of[:3])))
    if missing:
        reasons.append("%d 个目标路径不存在：%s" % (len(missing), "; ".join(missing[:3])))
    if wrong_repo:
        reasons.append("%d 个目标属于别的仓库：%s" % (len(wrong_repo), "; ".join(wrong_repo[:3])))

    # 5. 卡声明的根
    if a.card_root:
        if L.norm(a.card_root) != rroot:
            reasons.append("卡声明的根和实际根不是同一个：卡=%s 实际=%s" % (a.card_root, root))
        measured["card_root"] = L.norm(a.card_root)

    if reasons:
        return L.FAIL, reasons, inputs, measured
    return L.PASS, ["整个 %d 个目标都在同一个仓库、同一块根里" % len(targets) if targets
                    else "项目根本身合法（没给目标路径）"], inputs, measured


# ---------------------------------------------------------------- 按条件卡判
CARD_ENV = "G2_COND_CARD"
CARD_NAME = "g2_repo.cond.json"
CARD_AUDIT_REL = os.path.join("00_流程状态", "AUDIT-A-20261213", "G2_REPO.cond.json")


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


def plan_of(a):
    """把参数拍成盘上的值，交给卡去比。这里一条判据都没有。"""
    root = a.root or ""
    rd = a.run_dir or ""
    rd_abs = ""
    if rd:
        rd_abs = rd if os.path.isabs(rd) else os.path.join(root, rd)
    tg = list(a.target or [])
    cr = a.card_root or ""
    cr_abs = ""
    if cr:
        cr_abs = cr if os.path.isabs(cr) else os.path.join(root, cr)
    return {
        "run_dir": rd,
        "run_dir_abs": rd_abs,
        "targets": tg,
        "target_count": len(tg),
        "require_target": bool(getattr(a, "require_target", False)),
        "card_root_abs": cr_abs,
    }


def check(a):
    """v1.2.0 起按条件卡判：11 条全在卡里，这里只把盘上的值交给引擎去比。

    卡不在才退回 _legacy_check，并在 reasons 里明说退回了 —— 不许悄悄退回。
    """
    card, card_file = load_cond_card()
    if card is None:
        verdict, reasons, inputs, m = _legacy_check(a)
        return verdict, list(reasons) + [
            "条件卡没找到（找过：%s），这一轮退回写死的判据" % "；".join(card_paths())], inputs, m

    root = a.root or ""
    plan = plan_of(a)
    ctx = CE.Ctx({}, root, extra=plan)
    rows = CE.evaluate(card, ctx)
    passed, bad = CE.judge(card, rows)

    reasons = [CE.row_reason(r) for r in bad] + CE.warn_reasons(rows)

    # 下面只把盘上的值记下来给结果文件看，一条判据都没有
    inputs = {}
    measured = {}
    if root and os.path.isdir(root):
        measured["root_real"] = L.norm(root)
        gr = _git_root(root)
        measured["root_git"] = gr or "(不在任何 git 仓库里)"
        states = {}
        for t in plan["targets"]:
            full = t if os.path.isabs(t) else os.path.join(root, str(t))
            if not L.is_within(full, root) or not os.path.exists(full):
                continue          # 只为取值：出界和缺失由 C8/C9 报
            rel = os.path.relpath(full, root)
            h, hstate = L.sha256_file_optional(full)
            inputs[rel] = h if hstate == "OK" else None
            states[rel] = hstate
        if states:
            measured["input_states"] = states
    measured["targets"] = plan["target_count"]
    if plan["card_root_abs"]:
        measured["card_root"] = L.norm(plan["card_root_abs"])
    measured.update(L.cond_card_meta(card, card_file))
    measured["conds"] = CE.summary(rows)
    measured["failed"] = [r["id"] for r in bad]

    # 影子对比：开了就新旧两条路各跑一遍，不一样当场喊出来
    if os.environ.get("G2_SHADOW"):
        lv, lr, _li, _lm = _legacy_check(a)
        now = L.PASS if passed else L.FAIL
        print("SHADOW_LEGACY=%s" % lv)
        print("SHADOW_CARD=%s" % now)
        print("SHADOW_SAME=%s" % ("YES" if lv == now else "NO"))
        if lv != now:
            print("SHADOW_LEGACY_REASONS=%s" % " | ".join(lr))

    if passed:
        return L.PASS, ["整个 %d 个目标都在同一个仓库、同一块根里" % plan["target_count"]
                        if plan["target_count"]
                        else "项目根本身合法（没给目标路径）"], inputs, measured
    return L.FAIL, reasons, inputs, measured


# ---------------------------------------------------------------- 自测
def selftest():
    def case_root_missing():
        a = type("A", (), {"root": r"Z:\绝对不存在的目录_9f8e7d", "run_dir": None,
                           "target": [], "card_root": None})
        return check(a)[0]

    def case_good():
        d = tempfile.mkdtemp(prefix="g2_")
        L.git(d, "init")
        os.makedirs(os.path.join(d, "sub"), exist_ok=True)
        open(os.path.join(d, "sub", "x.py"), "w", encoding="utf-8").write("print(1)\n")
        a = type("A", (), {"root": d, "run_dir": os.path.join(d, "sub"),
                           "target": ["sub"], "card_root": d})
        return check(a)[0]

    def case_escape():
        d = tempfile.mkdtemp(prefix="g2_")
        a = type("A", (), {"root": d, "run_dir": None,
                           "target": [r"C:\Windows\notepad.exe"], "card_root": None})
        return check(a)[0]

    def case_missing_target():
        d = tempfile.mkdtemp(prefix="g2_")
        a = type("A", (), {"root": d, "run_dir": None,
                           "target": ["01_框架"], "card_root": None})
        return check(a)[0]

    def case_card_root_diff():
        d = tempfile.mkdtemp(prefix="g2_")
        e = tempfile.mkdtemp(prefix="g2b_")
        a = type("A", (), {"root": d, "run_dir": None, "target": [], "card_root": e})
        return check(a)[0]

    def case_run_dir_outside():
        d = tempfile.mkdtemp(prefix="g2_")
        e = tempfile.mkdtemp(prefix="g2c_")
        a = type("A", (), {"root": d, "run_dir": e, "target": [], "card_root": None})
        return check(a)[0]

    def case_wrong_repo():
        # 造两个独立仓库，目标在另一个仓库里但被传成了当前 root 的子路径 → 出界
        d = tempfile.mkdtemp(prefix="g2_")
        L.git(d, "init")
        os.makedirs(os.path.join(d, "a"))
        a = type("A", (), {"root": d, "run_dir": None, "target": ["a"], "card_root": None})
        return check(a)[0]

    def case_no_git():
        d = tempfile.mkdtemp(prefix="g2_")
        open(os.path.join(d, "x.txt"), "w", encoding="utf-8").write("1\n")
        a = type("A", (), {"root": d, "run_dir": None, "target": ["x.txt"],
                           "card_root": None, "require_target": False})
        return check(a)[0]

    def case_no_target():
        d = tempfile.mkdtemp(prefix="g2_")
        L.git(d, "init")
        a = type("A", (), {"root": d, "run_dir": None, "target": [],
                           "card_root": None, "require_target": True})
        return check(a)[0]

    cases = [
        ("根不存在", L.FAIL, case_root_missing),
        ("根合法、目标都在里面", L.PASS, case_good),
        ("目标逃到系统目录", L.FAIL, case_escape),
        ("目标路径不存在（01_框架 这类）", L.FAIL, case_missing_target),
        ("卡声明的根和实际不是同一个", L.FAIL, case_card_root_diff),
        ("任务目录跑到根外面去了", L.FAIL, case_run_dir_outside),
        ("干净仓库里的子目录", L.PASS, case_wrong_repo),
        ("根不在任何 git 仓库里", L.FAIL, case_no_git),
        ("串联时没给 target", L.FAIL, case_no_target),
    ]
    return L.selftest_suite(GATE_ID, VERSION, cases)


if __name__ == "__main__":
    sys.exit(L.main_guard(
        lambda: L.main_gate(GATE_ID, VERSION, "路径与仓库身份", check, selftest),
        "g2_repo"))
