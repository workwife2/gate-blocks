# -*- coding: utf-8 -*-
"""g1_start.py —— 闸1 · 开工前凭证（把放行钉死到具体一张卡的一个版本上）

原来的写法错在：只判断“有没有一份写着通过的文件”。
真正的开工错是——放行凭证没有和具体卡、具体版本绑定。
证据：F2-03C 回执目录实有 3 个文件；全盘 7 份裁决没有一份属于 F2-03C，
照样开了工，结果是整张卡作废。

判据（只认盘上事实）：
  1. 任务目录里必须有 start_permission.json（没有 = NOT_SETUP，不许开工）
  2. 字段齐全：card_id / card_version / card_path / card_sha256 /
              decision_id / decision_path / decision_sha256 / repo_root / action / result
  3. 重算 card_path 的 sha256，必须等于 card_sha256
     —— 卡被换过一版还拿旧放行开工，这条就拦住了
  4. 重算 decision_path 的 sha256，必须等于 decision_sha256
  5. repo_root 必须就是当前项目根（放行不是在这个项目上开的 → 不认）
  6. action 必须是 START，result 必须是 PASS
  7. 给了 --task 时，凭证的 card_id 必须就是它（拿 A 卡的放行开 B 卡 → FAIL）
  8. 卡和裁决都必须位于项目根之内（跑到根外面 → FAIL）

v1.2.0 起，上面这 8 条不再写死在 if 里，而是展开成 15 条编号条件放进条件卡：
  g1_start.cond.json  →  codes/cond_engine.py 读卡、按区间比
卡里每条写四样：读哪个值（measure）、落在哪个区间（range）、不适用算不算（when）、
证据落在哪个字段（evidence）。改卡上的区间，判定就跟着变；代码一行不用动。
旧的写死路径原样保留在 _legacy_check，用环境变量 G1_SHADOW=1 可让两条路各跑一遍、
打印结果是否一致。

用法：
  python g1_start.py check --root D:\\...\\自组织_skills_4.0 --run-dir D:\\...\\03_发送区\\F2-04A
  python g1_start.py selftest
  set G1_SHADOW=1 && python g1_start.py check ...     （新旧两条路对跑，看是否一致）
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib as L
import cond_engine as CE

GATE_ID = "G1_START"
VERSION = "1.2.1"
NAME = "start_permission.json"
REQUIRED = ["card_id", "card_version", "card_path", "card_sha256",
            "decision_id", "decision_path", "decision_sha256",
            "repo_root", "action", "result"]

# 条件卡放在哪：环境变量优先，其次本目录，最后审计目录（卡先在那儿落的稿）
CARD_ENV = "G1_COND_CARD"
CARD_NAME = "g1_start.cond.json"
CARD_AUDIT_REL = os.path.join("00_流程状态", "AUDIT-A-20261213", "G1_START.cond.json")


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


def _expect_run(a):
    """这次是哪个 run：--task 优先，其次 --run-dir 的最后一段。

    两点要分清：
      · 拿不到 run_id 时不核「相等」，但仍要求凭证里写了 run_id——
        一张不写 run_id 的放行能开无限次工，那不叫放行。
      · 拿得到就必须完全相等，差一个字也算拿别的运行的放行开工。
    """
    if getattr(a, "task", None):
        return str(a.task).strip()
    rd = getattr(a, "run_dir", None)
    if rd:
        return os.path.basename(os.path.abspath(rd))
    return ""


def _resolve(root, rel):
    if not rel:
        return ""
    return rel if os.path.isabs(rel) else os.path.join(root, rel)


def _locate(a, root):
    """凭证放在哪：run-dir → 03_发送区\\<run_id> → 旧位置（只兼容，命中就打警告）。

    不递归搜 03_发送区：一张凭证被别的任务捡走，比没有凭证更糟。
    返回 (命中的凭证路径, measured, 本次 run_id)。
    """
    rid = _expect_run(a)
    cand = []
    if a.run_dir:
        rd = a.run_dir if os.path.isabs(a.run_dir) else os.path.join(root, a.run_dir)
        cand.append(os.path.join(rd, NAME))
    if rid:
        cand.append(os.path.join(root, "03_发送区", rid, NAME))
    legacy = []
    if a.task:
        legacy.append(os.path.join(root, a.task, NAME))
    legacy.append(os.path.join(root, NAME))
    reg = next((p for p in cand + legacy if os.path.exists(p)), "")
    if reg and reg in legacy:
        print("PERMIT_WARN=旧位置兼容 —— 凭证在 %s。新规矩是 03_发送区\\<run_id>\\%s，"
              "这一轮先认，下一轮移除。" % (os.path.relpath(reg, root), NAME))
    measured = {"looked": [os.path.relpath(p, root) if L.is_within(p, root) else p
                           for p in cand + legacy]}
    return reg, measured, rid


def _legacy_check(a):
    """v1.1 的判据，原样保留。

    用途有两个：条件卡不在时兜底；开了 G1_SHADOW 时拿它跟条件卡的结果对照。
    这两条路给出不同结论，就是条件卡写错了某一条 —— 必须当场看见。
    """
    root = a.root
    if not root or not os.path.isdir(root):
        return L.FAIL, ["--root 不存在或不是目录：%s" % root], {}, {}

    reg, measured, rid = _locate(a, root)

    if not reg:
        return L.NOT_SETUP, [
            "这个任务没有 %s：没有谁代表这个项目、在这一张卡上、正式放过行" % NAME,
            "接入办法：开工前由有权的人签一份 %s，字段见 g1_start.py 头部" % NAME,
        ], {}, measured

    data, err = L.read_json(reg)
    if data is None:
        return L.FAIL, ["凭证读不了：%s" % err], {}, measured

    reasons = []
    inputs = {os.path.relpath(reg, root): L.sha256_file(reg)}

    miss = [k for k in REQUIRED if data.get(k) in (None, "")]
    if miss:
        reasons.append("凭证缺字段：%s" % "、".join(miss))

    # 卡：哈希必须对得上，防止“卡换了还拿旧放行开工”
    card_full = _resolve(root, data.get("card_path"))
    if data.get("card_path"):
        if not os.path.exists(card_full):
            reasons.append("凭证里写的卡文件不存在：%s" % data.get("card_path"))
        else:
            actual = L.sha256_file(card_full)
            inputs[data["card_path"]] = actual
            measured["card_sha256_actual"] = actual[:16]
            measured["card_sha256_registered"] = (data.get("card_sha256") or "")[:16]
            if actual != data.get("card_sha256"):
                reasons.append("放行绑的那张卡已经变了：登记 %s…，盘上 %s…（拿着旧放行开新卡）"
                               % ((data.get("card_sha256") or "")[:12], actual[:12]))

    # 裁决：同理
    dec_full = _resolve(root, data.get("decision_path"))
    if data.get("decision_path"):
        if not os.path.exists(dec_full):
            reasons.append("凭证里写的裁决文件不存在：%s" % data.get("decision_path"))
        else:
            actual = L.sha256_file(dec_full)
            inputs[data["decision_path"]] = actual
            measured["decision_sha256_actual"] = actual[:16]
            if actual != data.get("decision_sha256"):
                reasons.append("裁决文件在放行之后被改过：登记 %s…，盘上 %s…"
                               % ((data.get("decision_sha256") or "")[:12], actual[:12]))

    # 放行是在这个项目上开的吗
    if data.get("repo_root") and L.norm(data["repo_root"]) != L.norm(root):
        reasons.append("放行是在另一个项目上开的：凭证写 %s，现在在 %s"
                       % (data.get("repo_root"), root))

    # 凭证绑的是哪一张卡：卡号必须就是这次要开工的任务
    # 拦的是：把 A 卡的有效凭证放进 B 卡目录，然后拿它批 B 卡
    if a.task and str(data.get("card_id") or "") != str(a.task):
        reasons.append("这张凭证属于「%s」，不是当前任务「%s」（拿别的卡的放行开工）"
                       % (data.get("card_id"), a.task))

    # 卡和裁决必须都在项目根之内：跑到根外面去核的，不是这个项目的放行
    if data.get("card_path") and card_full and not L.is_within(card_full, root):
        reasons.append("任务卡跑到项目根之外：%s" % data.get("card_path"))
    if data.get("decision_path") and dec_full and not L.is_within(dec_full, root):
        reasons.append("放行裁决跑到项目根之外：%s" % data.get("decision_path"))

    # 放行钉在哪一次运行上
    got_run = str(data.get("run_id") or "").strip()
    if not got_run:
        reasons.append("凭证里没有 run_id —— 放行得钉在具体一次运行上，"
                       "一张凭证能开无限次工就不叫放行")
    elif rid and got_run != rid:
        reasons.append("这张凭证是给 %s 开的，现在这次是 %s（拿别的运行的放行开工）"
                       % (got_run, rid))

    # 谁放的：没写、或还写着「待填」等于没签
    issuer = str(data.get("issuer") or "").strip()
    if not issuer:
        reasons.append("凭证没有 issuer —— 没写谁放的，等于没人放")
    elif issuer.startswith("待填"):
        reasons.append("凭证的 issuer 还是「%s」—— 签字人没填，按没签处理" % issuer)

    if data.get("action") not in (None, "", "START"):
        reasons.append("凭证的 action 是「%s」，不是 START" % data.get("action"))
    if data.get("result") not in (None, "", "PASS"):
        reasons.append("凭证的 result 是「%s」，不是 PASS" % data.get("result"))

    measured["run_id"] = got_run
    measured["issuer"] = issuer
    measured["card_id"] = data.get("card_id")
    measured["card_version"] = data.get("card_version")

    if reasons:
        return L.FAIL, reasons, inputs, measured
    return L.PASS, ["放行钉死在 %s v%s 上，卡和裁决的哈希都还对得上"
                    % (data.get("card_id"), data.get("card_version"))], inputs, measured


# ---------------------------------------------------------------- 按条件卡判
def check(a):
    """按条件卡判。卡不在才退回写死的旧判据，并明说退回了。"""
    root = a.root
    if not root or not os.path.isdir(root):
        return L.FAIL, ["--root 不存在或不是目录：%s" % root], {}, {}

    reg, measured, rid = _locate(a, root)
    if not reg:
        return L.NOT_SETUP, [
            "这个任务没有 %s：没有谁代表这个项目、在这一张卡上、正式放过行" % NAME,
            "接入办法：开工前由有权的人签一份 %s，字段见 g1_start.py 头部" % NAME,
        ], {}, measured

    data, err = L.read_json(reg)
    if data is None:
        return L.FAIL, ["凭证读不了：%s" % err], {}, measured

    card, card_file = load_cond_card()
    if card is None:
        verdict, reasons, inputs, m = _legacy_check(a)
        return verdict, list(reasons) + [
            "条件卡没找到（找过：%s），这一轮退回写死的判据" % "；".join(card_paths())], inputs, m

    ctx = CE.Ctx(permit=data, root=root, run_dir=a.run_dir or "",
                 task=a.task or "", permit_path=reg, run_id=rid)
    rows = CE.evaluate(card, ctx)
    passed, bad = CE.judge(card, rows)

    reasons = [CE.row_reason(r) for r in bad] + CE.warn_reasons(rows)

    # 证据：每条的实际值都落进 measured，事后拿编号就能对着盘核
    measured.update(L.cond_card_meta(card, card_file))
    measured["conds"] = CE.summary(rows)
    measured["failed"] = [r["id"] for r in bad]
    measured["run_id"] = str(data.get("run_id") or "").strip()
    measured["issuer"] = str(data.get("issuer") or "").strip()
    measured["card_id"] = data.get("card_id")
    measured["card_version"] = data.get("card_version")
    by_id = dict((r["id"], r) for r in rows)
    if by_id.get("C3") and by_id["C3"]["actual"]:
        measured["card_sha256_actual"] = str(by_id["C3"]["actual"])[:16]
        measured["card_sha256_registered"] = str(data.get("card_sha256") or "")[:16]
    if by_id.get("C5") and by_id["C5"]["actual"]:
        measured["decision_sha256_actual"] = str(by_id["C5"]["actual"])[:16]

    # 影子对比：开了就新旧两条路各跑一遍，不一样当场喊出来
    if os.environ.get("G1_SHADOW"):
        lv, lr, _li, _lm = _legacy_check(a)
        now = L.PASS if passed else L.FAIL
        print("SHADOW_LEGACY=%s" % lv)
        print("SHADOW_CARD=%s" % now)
        print("SHADOW_SAME=%s" % ("YES" if lv == now else "NO"))
        if lv != now:
            print("SHADOW_LEGACY_REASONS=%s" % " | ".join(lr))

    if passed:
        return L.PASS, ["放行钉死在 %s v%s 上，卡和裁决的哈希都还对得上"
                        % (data.get("card_id"), data.get("card_version"))], \
               ctx.inputs, measured
    return L.FAIL, reasons, ctx.inputs, measured


# ---------------------------------------------------------------- 自测
def selftest():
    import tempfile

    def mk():
        """造一个项目：卡 + 裁决 + 合法凭证。"""
        d = tempfile.mkdtemp(prefix="g1_")
        card = os.path.join(d, "任务卡_v1.md")
        dec = os.path.join(d, "裁决_v1.md")
        open(card, "w", encoding="utf-8").write("# 任务卡 v1\n做三件事\n")
        open(dec, "w", encoding="utf-8").write("裁决：可开工\n")
        reg = {
            "card_id": "F2-04A", "card_version": "v1",
            "card_path": "任务卡_v1.md", "card_sha256": L.sha256_file(card),
            "decision_id": "R2-DEC-001", "decision_path": "裁决_v1.md",
            "decision_sha256": L.sha256_file(dec),
            "repo_root": d, "action": "START", "result": "PASS",
            "run_id": "F2-04A",
            "issued_at": "2026-12-05 20:00:00", "issuer": "<签名人>",
        }
        return d, card, dec, reg

    def save(d, reg):
        with open(os.path.join(d, NAME), "w", encoding="utf-8") as f:
            json.dump(reg, f, ensure_ascii=False, indent=2)

    def A(root, run_dir=None, task=None):
        return type("A", (), {"root": root, "run_dir": run_dir, "task": task})

    def case_none():
        d = tempfile.mkdtemp(prefix="g1_")
        return check(A(d))[0]

    def case_good():
        d, _, _, reg = mk()
        save(d, reg)
        return check(A(d))[0]

    def case_card_changed():
        d, card, _, reg = mk()
        save(d, reg)
        open(card, "w", encoding="utf-8").write("# 任务卡 v2\n改过了\n")
        return check(A(d))[0]

    def case_decision_changed():
        d, _, dec, reg = mk()
        save(d, reg)
        open(dec, "w", encoding="utf-8").write("裁决：不通过\n")
        return check(A(d))[0]

    def case_missing_field():
        d, _, _, reg = mk()
        reg.pop("decision_sha256")
        save(d, reg)
        return check(A(d))[0]

    def case_wrong_repo():
        d, _, _, reg = mk()
        reg["repo_root"] = tempfile.mkdtemp(prefix="other_")
        save(d, reg)
        return check(A(d))[0]

    def case_not_pass():
        d, _, _, reg = mk()
        reg["result"] = "FAIL"
        save(d, reg)
        return check(A(d))[0]

    def case_fake_sha():
        d, _, _, reg = mk()
        reg["card_sha256"] = "f" * 64
        save(d, reg)
        return check(A(d))[0]

    def case_wrong_task():
        d, _, _, reg = mk()
        save(d, reg)
        return check(A(d, task="F2-04B"))[0]

    def case_card_outside():
        d, _, _, reg = mk()
        outside = tempfile.mkdtemp(prefix="out_")
        p2 = os.path.join(outside, "卡.md")
        open(p2, "w", encoding="utf-8").write("# 外面的卡\n")
        reg["card_path"] = p2
        reg["card_sha256"] = L.sha256_file(p2)
        save(d, reg)
        return check(A(d))[0]

    def case_no_run_id():
        d, _, _, reg = mk()
        reg.pop("run_id")
        save(d, reg)
        return check(A(d))[0]

    def case_wrong_run():
        d, _, _, reg = mk()
        reg["run_id"] = "F2-04B"
        save(d, reg)
        return check(A(d, run_dir=os.path.join(d, "F2-04A")))[0]

    def case_default_path_ok():
        d, _, _, reg = mk()
        reg["run_id"] = "F2-04A"
        p = os.path.join(d, "03_发送区", "F2-04A")
        os.makedirs(p, exist_ok=True)
        with open(os.path.join(p, NAME), "w", encoding="utf-8") as f:
            json.dump(reg, f, ensure_ascii=False, indent=2)
        return check(A(d, task="F2-04A"))[0]

    def case_issuer_empty():
        d, _, _, reg = mk()
        reg["issuer"] = ""
        save(d, reg)
        return check(A(d))[0]

    def case_issuer_pending():
        d, _, _, reg = mk()
        reg["issuer"] = "待填：<签名人>"
        save(d, reg)
        return check(A(d))[0]

    def _with_card(mutate, root):
        """拿现成的条件卡改一处，存成临时卡，指给 check 用，跑完还原环境变量。"""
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
        """改卡里的区间，判定必须跟着变 —— 证明判据真的读卡，不是读代码。"""
        d, _, _, reg = mk()
        save(d, reg)                       # 这份凭证本来是合法的、会放行

        def mut(c):
            for row in c.get("conds") or []:
                if row.get("id") == "C13":
                    row.setdefault("range", {})["value"] = "<签名人>"
                    return True
            return False

        return _with_card(mut, d)

    def case_card_off():
        """把一条从 block 改成 off，它就不拦了 —— 证明 on_fail 真的在起作用。"""
        d, _, _, reg = mk()
        reg["issuer"] = "待填：<签名人>"
        save(d, reg)                       # 本该被 C13 拦住

        def mut(c):
            for row in c.get("conds") or []:
                if row.get("id") == "C13":
                    row["on_fail"] = "off"
                    return True
            return False

        return _with_card(mut, d)

    cases = [
        ("没有开工凭证（现状）", L.NOT_SETUP, case_none),
        ("凭证齐全、哈希都对得上", L.PASS, case_good),
        ("卡被换了一版还拿旧放行", L.FAIL, case_card_changed),
        ("裁决在放行之后被改过", L.FAIL, case_decision_changed),
        ("凭证缺 decision_sha256", L.FAIL, case_missing_field),
        ("放行是在别的项目上开的", L.FAIL, case_wrong_repo),
        ("result 不是 PASS", L.FAIL, case_not_pass),
        ("卡哈希是编的", L.FAIL, case_fake_sha),
        ("拿 A 卡的放行开 B 卡", L.FAIL, case_wrong_task),
        ("任务卡放在项目根之外", L.FAIL, case_card_outside),
        ("凭证没写 run_id", L.FAIL, case_no_run_id),
        ("凭证是给别的 run 开的", L.FAIL, case_wrong_run),
        ("凭证只放在 03_发送区/<run_id>/ 下", L.PASS, case_default_path_ok),
        ("issuer 是空的", L.FAIL, case_issuer_empty),
        ("issuer 还写着「待填」", L.FAIL, case_issuer_pending),
        ("改卡里的区间，判定跟着变（证明判据读卡）", L.FAIL, case_card_moves_threshold),
        ("把一条改成 off，它就不拦了", L.PASS, case_card_off),
    ]
    return L.selftest_suite(GATE_ID, VERSION, cases)


if __name__ == "__main__":
    sys.exit(L.main_guard(
        lambda: L.main_gate(GATE_ID, VERSION, "开工凭证钉卡版本", check, selftest),
        "g1_start"))
