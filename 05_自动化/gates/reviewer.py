# -*- coding: utf-8 -*-
"""reviewer.py —— 问题审查零件。它只判"这个错是什么、该谁处理"，不动手。

为什么它必须独立于"改错的人"：
  如果同一个东西又判错又改错，它会倾向判成"能改的"，
  因为那样它就能继续干活。这在人多的时候叫既当裁判又当运动员。

三条它守死的规矩：
  1 它不重试、不改文件、不发凭证。只输出判定和一句人话。
  2 它不认识就写 UNKNOWN，交给来人。绝不猜一个意思去改——
    历史上最贵的一次事故就是"猜了一个意思"，然后一整张卡作废。
  3 同一个签名，它只会说一次 SELF_FIX。第二次还报同一个错，一律转 HUMAN。
    这条是防死循环的最后一道：改过的错还犯，说明改错了，再改就是转圈。

输出：VERDICT=<归类> / OWNER=<HUMAN|SELF> / RETRY=<YES|NO> / WHY=<一句人话>
"""
import argparse
import hashlib
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "_results", "reviewer")

# 归类 → (谁处理, 允许再试一次吗, 一句人话)
RULES = [
    # 缺手续：重试一万次也不会自己长出来
    ("MISSING_CREDENTIAL", "HUMAN", False,
     ("start_permission", "放行凭证", "缺凭证", "CURRENT.json", "当前指针",
      "active_flow", "没有放行", "未接入"),
     "闸门缺前置手续（凭证或指针），这类东西重试不会自己长出来，得有人补。"),
    # 环境不对：核的根本不是那块盘
    ("ENV_BROKEN", "HUMAN", False,
     ("不是 git 仓库", "not a git", "路径不存在", "no such file", "越界",
      "不在项目根", "找不到目录"),
     "核的那个位置根本不对，先修路径再看结论，否则后面核出来的东西都不可信。"),
    # 真的造假：这是闸门最该拦的一类
    ("REAL_VIOLATION", "HUMAN", False,
     ("哈希", "sha256", "对不上", "不含", "没有这个文件", "祖先",
      "尚未提交", "引用行", "must_contain", "不存在于"),
     "盘上的事实跟声明对不上——这是真的违规，不是手续问题。"),
    # 闸门自己写错了：这一类可以再试一次，但只准一次
    ("SCRIPT_BUG", "SELF", True,
     ("Traceback", "SyntaxError", "NameError", "TypeError", "KeyError",
      "ModuleNotFoundError", "AttributeError", "IndexError", "UnicodeDecodeError"),
     "闸门脚本自己崩了，不是被核的对象有问题。可以修一次；修完还崩就交人。"),
]


def fingerprint(gate, reasons):
    norm = "|".join(sorted(set(r for r in (reasons or []) if r)))
    return hashlib.sha1(("%s##%s" % (gate, norm)).encode("utf-8")).hexdigest()[:12]


def classify(gate, verdict, reasons):
    """返回 (归类, 谁处理, 能不能再试, 一句人话)。不认识一律 UNKNOWN + HUMAN。"""
    blob = " ".join(reasons or [])

    # NOT_SETUP 优先：这一条由闸门明说了"手续没办"，比任何关键词都准
    if verdict == "NOT_SETUP":
        return ("MISSING_CREDENTIAL", "HUMAN", False,
                "闸门自己说这是「未接入」——手续没办，不是程序坏了。")

    for name, owner, retry, keys, why in RULES:
        for k in keys:
            if k in blob:
                return (name, owner, retry, why)

    return ("UNKNOWN", "HUMAN", False,
            "这个错我不认识。不认识就不猜——猜错一次，整张卡的活都要重做。")


def review_one(gate, verdict, reasons, seen_counts):
    """审一条失败。seen_counts 是这个签名见过几次（含本次）。"""
    sig = fingerprint(gate, reasons)
    name, owner, retry, why = classify(gate, verdict, reasons)

    # 铁律：同一个签名只准自动修一次，第二次一律转人
    n = seen_counts.get(sig, 1)
    if owner == "SELF" and n > 1:
        owner, retry = "HUMAN", False
        why = "同一个错第 %d 次出现，改过一次还犯说明改错了，再改就是转圈。" % n

    return {"gate": gate, "sig": sig, "verdict": verdict, "class": name,
            "owner": owner, "retry": bool(retry), "seen": n,
            "why": why, "reasons": list(reasons or [])}


# ---------------------------------------------------------------- 自测
def selftest():
    def mk(gate, verdict, reasons, seen=None):
        return review_one(gate, verdict, reasons, seen or {})

    def case_credential():
        r = mk("G1_START", "NOT_SETUP", ["没有 start_permission.json"])
        return "PASS" if (r["class"] == "MISSING_CREDENTIAL" and r["owner"] == "HUMAN"
                          and not r["retry"]) else "FAIL(%s/%s)" % (r["class"], r["owner"])

    def case_env():
        r = mk("G2_REPO", "FAIL", ["目标路径不是 git 仓库"])
        return "PASS" if r["class"] == "ENV_BROKEN" and r["owner"] == "HUMAN" else "FAIL(%s)" % r["class"]

    def case_violation():
        r = mk("G3B_REF", "FAIL", ["引用行的 sha256 对不上"])
        return "PASS" if r["class"] == "REAL_VIOLATION" and r["owner"] == "HUMAN" else "FAIL(%s)" % r["class"]

    def case_bug_retry_once():
        r = mk("G3A_COMMIT", "FAIL", ["Traceback (most recent call last): NameError"])
        return "PASS" if (r["class"] == "SCRIPT_BUG" and r["owner"] == "SELF"
                          and r["retry"]) else "FAIL(%s/%s/%s)" % (r["class"], r["owner"], r["retry"])

    def case_bug_second_time_human():
        """同一个脚本 bug 第二次出现，必须转人——这条是防死循环的关键。"""
        g, rs = "G3A_COMMIT", ["Traceback (most recent call last): NameError"]
        sig = fingerprint(g, rs)
        r = mk(g, "FAIL", rs, {sig: 2})
        return "PASS" if (r["owner"] == "HUMAN" and not r["retry"]) else "FAIL(%s/%s)" % (r["owner"], r["retry"])

    def case_unknown_not_guess():
        r = mk("G9_X", "FAIL", ["某种谁也没见过的错"])
        return "PASS" if (r["class"] == "UNKNOWN" and r["owner"] == "HUMAN"
                          and not r["retry"]) else "FAIL(%s)" % r["class"]

    def case_sig_stable():
        a = fingerprint("G2_REPO", ["甲", "乙"])
        b = fingerprint("G2_REPO", ["乙", "甲"])
        c = fingerprint("G2_REPO", ["甲"])
        return "PASS" if (a == b and a != c) else "FAIL"

    cases = [
        ("缺凭证 → 交人，不许重试", "PASS", case_credential),
        ("路径不是仓库 → 环境问题，交人", "PASS", case_env),
        ("哈希对不上 → 真违规，交人", "PASS", case_violation),
        ("脚本崩了 → 许自己修一次", "PASS", case_bug_retry_once),
        ("同一个脚本错第二次 → 立刻转人", "PASS", case_bug_second_time_human),
        ("不认识的错 → UNKNOWN 交人，绝不猜", "PASS", case_unknown_not_guess),
        ("理由顺序不同算同一签名", "PASS", case_sig_stable),
    ]
    print("=" * 64)
    print("REVIEWER 自测：它只判不改，且必须学会说「我不认识」")
    print("=" * 64)
    ok = total = 0
    for name, want, fn in cases:
        total += 1
        try:
            got = fn()
        except Exception as e:
            got = "EXCEPTION:%s" % e
        good = got == want
        ok += 1 if good else 0
        print("[%s] %s" % ("OK  " if good else "判错!", name))
        if not good:
            print("        实得 %s" % got)
    print("-" * 64)
    print("SELFTEST=%d/%d" % (ok, total))
    print("REVIEWER_SELFTEST=%s" % ("PASS" if ok == total else "FAIL"))
    return 0 if ok == total else 1


def main():
    ap = argparse.ArgumentParser(description="问题审查零件：判原因，不动手")
    ap.add_argument("cmd", choices=["selftest", "one", "json"])
    ap.add_argument("--gate", default="?")
    ap.add_argument("--verdict", default="FAIL")
    ap.add_argument("--reason", action="append", default=[])
    ap.add_argument("--seen", type=int, default=1, help="这个签名之前见过几次")
    ap.add_argument("--payload", default=None, help="json 文件：{failures:[{gate,verdict,reasons}]}")
    a = ap.parse_args()

    if a.cmd == "selftest":
        return selftest()

    if a.cmd == "one":
        r = review_one(a.gate, a.verdict, a.reason, {})
        print("VERDICT=%s" % r["class"])
        print("OWNER=%s" % r["owner"])
        print("RETRY=%s" % ("YES" if r["retry"] else "NO"))
        print("WHY=%s" % r["why"])
        print("SIG=%s" % r["sig"])
        return 0 if r["owner"] == "SELF" else 2

    # json 模式：一次审一批
    with open(a.payload, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    counts = {}
    out = []
    for x in data.get("failures") or []:
        gate = x.get("gate")
        sig = fingerprint(gate, x.get("reasons"))
        counts[sig] = counts.get(sig, 0) + a.seen
        out.append(review_one(gate, x.get("verdict"), x.get("reasons"), counts))

    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, "review.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"items": out}, f, ensure_ascii=False, indent=2)

    for r in out:
        print("%-12s %-18s 该谁：%-6s 再试：%-3s %s" % (
            r["gate"], r["class"], r["owner"], "YES" if r["retry"] else "NO", r["why"]))
    human = [r for r in out if r["owner"] == "HUMAN"]
    print("-" * 64)
    print("REVIEW_TOTAL=%d" % len(out))
    print("REVIEW_HUMAN=%d" % len(human))
    print("REVIEW_JSON=%s" % path)
    return 0 if not human else 2


if __name__ == "__main__":
    import _lib as L
    sys.exit(L.main_guard(main, "reviewer"))
