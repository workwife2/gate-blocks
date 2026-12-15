# -*- coding: utf-8 -*-
"""stack.py —— 积木编排器：人数变了只改编制文件，不改这里的代码

为什么要有这一层：
  七块闸门各自是独立积木（一个文件、一条命令、一个退出码）。
  但“这一轮到底要跑哪几块、哪几块能同时跑”，取决于这一轮有几个人、怎么分工。
  分工一变就改代码，是错的。所以分工写进 team.json，代码只读它。

三种用法：
  python stack.py plan --team team_1人.json --root D:\\...
      → 只打印这一轮会跑哪几块、哪几块同阶段可并行、有没有漏装的必备闸。不碰盘。
  python stack.py run  --team team_3人.json --root D:\\... [--only G2_REPO,G5_FLOW]
      → 真跑，任一块不是 PASS 就停（--keep-going 则继续只读诊断）
  python stack.py selftest
      → 验编排逻辑本身：单人要覆盖全部、三人不重不漏、漏阶段要报出来

人数怎么体现：
  team.json 里 roles 有几项，就是几个人。每项 owns 写这个角色负责哪几块。
  people=1 或 roles 为空 → 一个人全包，全部积木串起来跑。
  同一阶段内的块会被标成 can_parallel，人够了就能分头跑，人不够就按 order 串着跑。
"""
import argparse
import datetime as dt
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BLOCKS_FILE = os.path.join(HERE, "blocks.json")

VERSION = "1.1.0"
SPEC = "gate-stack/2"
SHORT_MAX = 90
FIXED_FIELDS = ("failed_conditions", "skipped_ids", "conds", "cond_card_sha256")


def load_blocks(path=BLOCKS_FILE):
    with open(path, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    order = data.get("phase_order") or ["before", "during", "handoff", "submit", "close"]
    return data.get("blocks") or [], order, data.get("phase_name") or {}


def load_team(path):
    if not path:
        return {"people": 1, "roles": []}
    with open(path, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def build_plan(blocks, phase_order, team):
    """按编制算出：这一轮跑哪些块、谁跑、哪些能并行、缺了哪些必备块。"""
    people = int(team.get("people") or len(team.get("roles") or []) or 1)
    roles = team.get("roles") or []

    by_id = {b["id"]: b for b in blocks}
    must_ids = [b["id"] for b in blocks if b.get("must")]

    # 谁负责哪块
    own = {}
    dup = []
    for r in roles:
        for gid in r.get("owns") or []:
            if gid in own:
                dup.append(gid)
            own[gid] = r.get("id") or r.get("name") or "role"
    if not roles:
        for gid in by_id:
            own[gid] = "一个人全包"

    unknown = [g for g in own if g not in by_id]
    chosen = [g for g in own if g in by_id]
    missing = [g for g in must_ids if g not in own]

    sel = [by_id[g] for g in chosen]
    sel.sort(key=lambda b: (phase_order.index(b["phase"]) if b["phase"] in phase_order else 99,
                            b.get("order", 0)))

    # 同阶段且同一个人负责的块彼此不依赖，人够就能并行
    groups = []
    for b in sel:
        phase = b["phase"]
        if groups and groups[-1]["phase"] == phase:
            groups[-1]["blocks"].append(b["id"])
        else:
            groups.append({"phase": phase, "blocks": [b["id"]]})
    for g in groups:
        owners = {own.get(b) for b in g["blocks"]}
        g["owner"] = sorted(owners)
        g["can_parallel"] = len(g["blocks"]) > 1 and len(owners) > 1

    return {
        "people": people,
        "roles": [r.get("id") or r.get("name") for r in roles] or ["一个人全包"],
        "blocks": [{"id": b["id"], "name": b["name"], "phase": b["phase"],
                    "owner": own.get(b["id"]), "file": b["file"]} for b in sel],
        "count": len(sel),
        "must_total": len(must_ids),
        "missing_must": missing,
        "unknown_blocks": unknown,
        "duplicate_claims": sorted(set(dup)),
        "groups": groups,
        "ready": not missing and not unknown and not dup,
    }


def print_plan(plan, phase_name):
    print("=" * 62)
    print("这一轮的闸门组合：%d 人，%d 块闸" % (plan["people"], plan["count"]))
    print("=" * 62)
    for g in plan["groups"]:
        label = phase_name.get(g["phase"], g["phase"])
        par = "（可并行）" if g["can_parallel"] else ""
        print("[%s] %s %s" % (g["phase"], label, par))
        for bid in g["blocks"]:
            b = next(x for x in plan["blocks"] if x["id"] == bid)
            print("    - %-12s %-14s 负责人：%s" % (bid, b["name"], b["owner"]))
    print("-" * 62)
    if plan["missing_must"]:
        print("缺必备闸：%s" % "、".join(plan["missing_must"]))
    if plan["duplicate_claims"]:
        print("同一块被两个人认领：%s" % "、".join(plan["duplicate_claims"]))
    if plan["unknown_blocks"]:
        print("编制里写了不存在的块：%s" % "、".join(plan["unknown_blocks"]))
    print("PLAN_READY=%s" % ("YES" if plan["ready"] else "NO"))
    print("BLOCKS=%d/%d" % (plan["count"], plan["must_total"]))


def _fill(args, root):
    return [a.replace("{root}", root or "") for a in (args or [])]


def _rel_result(path):
    """结果路径按 gates 目录记相对路径；跨盘（临时目录在 C:）算不出来就记绝对路径。"""
    try:
        return os.path.relpath(path, HERE).replace("\\", "/")
    except ValueError:
        return os.path.abspath(path).replace("\\", "/")


def _within(child, parent):
    """child 是否位于 parent 之内（真实路径归一，防跨 run 引用）。"""
    if not child or not parent:
        return False
    c = os.path.normcase(os.path.realpath(os.path.abspath(child)))
    p = os.path.normcase(os.path.realpath(os.path.abspath(parent)))
    return c == p or c.startswith(p.rstrip("\\/") + os.sep)


def _short(v):
    if isinstance(v, (bool, int, float)) or v is None:
        return v
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    return s if len(s) <= SHORT_MAX else s[:SHORT_MAX] + "…"


def cond_rows(measured):
    """把 measured.conds 摊平成行；逐库形式保留库名。纯搬运，不判断。"""
    conds = (measured or {}).get("conds")
    rows = []

    def add(group, r):
        if not isinstance(r, dict):
            return
        rows.append({"group": str(group or ""),
                     "id": str(r.get("id") or ""),
                     "state": str(r.get("state") or ""),
                     "ok": r.get("ok") if isinstance(r.get("ok"), bool) else None,
                     "actual": _short(r.get("actual")),
                     "expect": _short(r.get("expect"))})

    if isinstance(conds, list):
        for r in conds:
            add("", r)
    elif isinstance(conds, dict):
        for g, lst in conds.items():
            if isinstance(lst, list):
                for r in lst:
                    add(g, r)
    return rows


def empty_entry(gid, verdict, exit_code, root, run_id, gap=None, reasons=None, raw_tail=""):
    """没跑 / 没结果时的固定字段骨架：契约一律不通过，不许被算成通过。"""
    return {
        "gate": gid,
        "verdict": verdict,
        "exit": exit_code,
        "root": root or "",
        "run_id": run_id,
        "checked_at": "",
        "failed_conditions": [],
        "skipped_ids": [],
        "conds": [],
        "cond_card": "",
        "cond_card_sha256": "",
        "cond_card_version": "",
        "reasons": reasons or [],
        "result_file": "",
        "raw_tail": raw_tail or "",
        "contract_ok": False,
        "contract_gap": gap or ["NOT_RUN"],
    }


def build_entry(gid, gout, run_dir, root, run_id, exit_code, raw_tail=""):
    """读一门在本次 run 内的唯一结构化结果，组装固定字段。

    没有唯一结果文件就不猜：UNRESULTED（没产出）/ UNTRUSTED（多个或跨 run）。
    stdout 只当 raw_tail 给人看，绝不从里面截字段。
    """
    want = "%s_result.json" % gid
    path = os.path.join(gout, want)
    names = []
    if os.path.isdir(gout):
        names = [n for n in os.listdir(gout) if n.lower().endswith("_result.json")]

    problem = ""
    if not os.path.isfile(path):
        problem = "MULTIPLE" if names else "MISSING"
    elif [n for n in names if n != want]:
        problem = "MULTIPLE"
    elif not _within(path, run_dir):
        problem = "CROSS_RUN"

    if problem:
        return empty_entry(
            gid, "UNTRUSTED" if problem in ("MULTIPLE", "CROSS_RUN") else "UNRESULTED",
            exit_code, root, run_id, gap=[problem], raw_tail=raw_tail,
            reasons=["没有可用的唯一结构化结果：%s" % problem])

    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            d = json.load(f)
    except Exception as e:
        return empty_entry(gid, "UNTRUSTED", exit_code, root, run_id,
                           gap=["UNREADABLE"], raw_tail=raw_tail,
                           reasons=["结果文件读不出来：%s" % e])
    if not isinstance(d, dict):
        return empty_entry(gid, "UNTRUSTED", exit_code, root, run_id,
                           gap=["NOT_OBJECT"], raw_tail=raw_tail,
                           reasons=["结果文件不是 JSON 对象"])

    measured = d.get("measured")
    measured = measured if isinstance(measured, dict) else {}
    verdict = str(d.get("verdict") or "")
    fc = d.get("failed_conditions")
    sk = d.get("skipped_ids")
    card_sha = str(measured.get("cond_card_sha256") or "")

    gap = []
    if not isinstance(fc, list):
        gap.append("failed_conditions")
    if not isinstance(sk, list):
        gap.append("skipped_ids")
    # NOT_SETUP / SKIP 走的是「还没读卡」的早退分支，measured 里本来就没有 conds/卡哈希
    if verdict not in ("NOT_SETUP", "SKIP"):
        if not isinstance(measured.get("conds"), (list, dict)):
            gap.append("conds")
        if not card_sha:
            gap.append("cond_card_sha256")
    if verdict not in ("PASS", "FAIL", "NOT_SETUP", "SKIP", "RESULT_UNWRITTEN"):
        gap.append("verdict")

    return {
        "gate": gid,
        "verdict": verdict or "UNTRUSTED",
        "exit": exit_code,
        "root": str(d.get("root") or root or ""),
        "run_id": run_id,
        "checked_at": str(d.get("checked_at") or ""),
        "failed_conditions": [str(x) for x in fc] if isinstance(fc, list) else [],
        "skipped_ids": [str(x) for x in sk] if isinstance(sk, list) else [],
        "conds": cond_rows(measured),
        "cond_card": str(measured.get("cond_card") or ""),
        "cond_card_sha256": card_sha,
        "cond_card_version": str(measured.get("cond_card_version") or ""),
        "reasons": [str(x) for x in (d.get("reasons") or [])][:8],
        "result_file": _rel_result(path),
        "raw_tail": raw_tail or "",
        "contract_ok": not gap,
        "contract_gap": gap,
    }


def run_plan(plan, root, extra, run_id, keep_going=False):
    """逐块真跑。任一块不是 PASS 就停；--keep-going 只作只读诊断继续跑完。

    每块结果落 run 级目录：_results/runs/<run_id>/gates/<gate>/<GATE>_result.json，
    只认这份结构化文件；读不到唯一文件就标 UNRESULTED / UNTRUSTED。
    """
    outdir = os.path.join(HERE, "_results", "runs", run_id)
    gate_root = os.path.join(outdir, "gates")
    os.makedirs(gate_root, exist_ok=True)
    raw_blocks = load_blocks()[0]
    results = []
    stopped = False
    for item in plan["blocks"]:
        gid = item["id"]
        if stopped and not keep_going:
            results.append(empty_entry(gid, "SKIPPED", None, root, run_id))
            continue
        raw = next((b for b in raw_blocks if b["id"] == gid), {})
        gout = os.path.join(gate_root, gid.lower())
        argv = [sys.executable, "-B", os.path.join(HERE, item["file"]), "check"]
        argv += _fill(raw.get("args"), root)
        argv += list(extra or [])
        argv += ["--out", gout]
        r = subprocess.run(argv, capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        entry = build_entry(gid, gout, outdir, root, run_id, r.returncode,
                            raw_tail=(r.stdout or "")[-1500:])
        results.append(entry)
        print("[%-12s] %-12s 退出码 %-4s 契约=%s%s" % (
            entry["verdict"], gid,
            "-" if entry["exit"] is None else entry["exit"],
            "OK" if entry["contract_ok"] else "缺",
            "" if entry["contract_ok"] else "（%s）" % ",".join(entry["contract_gap"])))
        if entry["verdict"] != "PASS":
            stopped = True

    payload = {
        "spec": SPEC,
        "stack_version": VERSION,
        "run_id": run_id,
        "root": root or "",
        "at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "people": plan["people"],
        "results": results,
        "stopped_at_first_failure": stopped and not keep_going,
    }
    path = os.path.join(outdir, "stack_result.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    roots = sorted({r["root"] for r in results if r.get("root")})
    bad = [r["gate"] for r in results if r["verdict"] != "PASS"]
    skipped = [r["gate"] for r in results if r["verdict"] == "SKIPPED"]
    no_contract = [r["gate"] for r in results if not r["contract_ok"]]
    print("=" * 62)
    print("ROOTS=%s" % ("、".join(roots) if roots else "-"))
    print("SKIPPED=%s" % ("、".join(skipped) if skipped else "无"))
    print("CONTRACT_OK=%d/%d%s" % (
        len(results) - len(no_contract), len(results),
        "" if not no_contract else "（缺：%s）" % "、".join(no_contract)))
    print("STACK_VERDICT=%s" % ("PASS" if not bad else "FAIL"))
    print("STACK_SPEC=%s" % SPEC)
    print("STACK_RESULT=%s" % path)

    # 跑完自动重画页面。挂在这里而不是靠人记得手动跑一次——
    # “干完活自动更新”这句话如果只写在文档里，它就不会发生。
    try:
        import view_flow
        print("-" * 62)
        view_flow.main()
    except SystemExit:
        # view_flow 正常跑完会 sys.exit(0)，这不是异常，别当失败
        pass
    except Exception as e:
        print("（自动重画页面失败，不影响上面的闸门结论：%s）" % e)

    return 0 if not bad else 1


# ---------------------------------------------------------------- 自测
def selftest():
    import tempfile

    blocks, order, _ = load_blocks()

    def write_team(obj):
        p = os.path.join(tempfile.mkdtemp(prefix="team_"), "team.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        return p

    def case_solo():
        p = write_team({"people": 1, "roles": []})
        plan = build_plan(blocks, order, load_team(p))
        return "PASS" if plan["count"] == len(blocks) and plan["ready"] else "FAIL"

    def case_split():
        p = write_team({"people": 3, "roles": [
            {"id": "开工", "owns": ["G2_REPO", "G5_FLOW", "G1_START"]},
            {"id": "执行", "owns": ["G6_HANDOFF", "G3A_COMMIT", "G3B_REF"]},
            {"id": "收口", "owns": ["G4_CURRENT", "G7_DATA"]}]})
        plan = build_plan(blocks, order, load_team(p))
        return "PASS" if plan["count"] == len(blocks) and plan["ready"] else "FAIL"

    def case_missing():
        p = write_team({"people": 2, "roles": [
            {"id": "甲", "owns": ["G2_REPO", "G5_FLOW"]},
            {"id": "乙", "owns": ["G3A_COMMIT"]}]})
        plan = build_plan(blocks, order, load_team(p))
        return "PASS" if plan["missing_must"] and not plan["ready"] else "FAIL"

    def case_unknown():
        p = write_team({"people": 1, "roles": [{"id": "甲", "owns": ["G2_REPO", "G9_不存在"]}]})
        plan = build_plan(blocks, order, load_team(p))
        return "PASS" if plan["unknown_blocks"] and not plan["ready"] else "FAIL"

    def case_parallel():
        # 同一个阶段、两个人分头跑，应该标成可并行
        p = write_team({"people": 2, "roles": [
            {"id": "甲", "owns": ["G3A_COMMIT"]},
            {"id": "乙", "owns": ["G3B_REF"]}]})
        plan = build_plan(blocks, order, load_team(p))
        g = next((x for x in plan["groups"] if x["phase"] == "submit"), None)
        return "PASS" if g and g["can_parallel"] else "FAIL"

    def case_dup():
        p = write_team({"people": 2, "roles": [
            {"id": "甲", "owns": ["G2_REPO"]},
            {"id": "乙", "owns": ["G2_REPO"]}]})
        plan = build_plan(blocks, order, load_team(p))
        return "PASS" if plan["duplicate_claims"] and not plan["ready"] else "FAIL"

    def write_result(gout, gid, obj):
        os.makedirs(gout, exist_ok=True)
        p = os.path.join(gout, "%s_result.json" % gid)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        return p

    def case_struct_written():
        # 正常结构化结果：固定字段齐全 → 读回来逐项对上，契约通过
        run = tempfile.mkdtemp(prefix="run_")
        gout = os.path.join(run, "gates", "g1_start")
        write_result(gout, "G1_START", {
            "verdict": "PASS", "root": "R", "checked_at": "2026-12-14 16:00:00",
            "failed_conditions": [], "skipped_ids": ["C4"],
            "measured": {"conds": [{"id": "C1", "state": "judged", "ok": True,
                                    "actual": "a", "expect": "a"}],
                         "cond_card": "卡.md", "cond_card_sha256": "a" * 64,
                         "cond_card_version": "1"}})
        e = build_entry("G1_START", gout, run, "R", "rid", 0)
        saved = os.path.isfile(os.path.join(run, "gates", "g1_start",
                                            "G1_START_result.json"))
        good = (saved and e["contract_ok"] and e["verdict"] == "PASS"
                and e["skipped_ids"] == ["C4"] and len(e["conds"]) == 1
                and e["cond_card_sha256"] == "a" * 64
                and e["result_file"].endswith("G1_START_result.json"))
        return "PASS" if good else "FAIL"

    def case_no_result():
        # 门跑了但没产出结果文件：不许用 stdout 猜，契约必须不过
        run = tempfile.mkdtemp(prefix="run_")
        gout = os.path.join(run, "gates", "g2_repo")
        os.makedirs(gout, exist_ok=True)
        e = build_entry("G2_REPO", gout, run, "R", "rid", 0, raw_tail="VERDICT=PASS")
        good = (e["verdict"] == "UNRESULTED" and not e["contract_ok"]
                and e["contract_gap"] == ["MISSING"] and e["result_file"] == "")
        return "PASS" if good else "FAIL"

    def case_cross_run():
        # 结果文件在 A 号 run，拿 B 号 run 去读：必须拒，不能当成本次的绿
        run_a = tempfile.mkdtemp(prefix="runA_")
        run_b = tempfile.mkdtemp(prefix="runB_")
        gout = os.path.join(run_a, "gates", "g3a_commit")
        write_result(gout, "G3A_COMMIT", {
            "verdict": "PASS", "root": "R",
            "measured": {"conds": [], "cond_card_sha256": "b" * 64}})
        e = build_entry("G3A_COMMIT", gout, run_b, "R", "rid", 0)
        good = (e["verdict"] == "UNTRUSTED" and not e["contract_ok"]
                and e["contract_gap"] == ["CROSS_RUN"] and e["result_file"] == "")
        return "PASS" if good else "FAIL"

    def case_skip_not_pass():
        # 前序失败后没跑到的门：SKIPPED、契约不通过、不进通过计数
        entries = [empty_entry("G1_START", "PASS", 0, "R", "rid"),
                   empty_entry("G2_REPO", "FAIL", 1, "R", "rid"),
                   empty_entry("G3A_COMMIT", "SKIPPED", None, "R", "rid")]
        entries[0]["contract_ok"] = True
        entries[0]["contract_gap"] = []
        passed = [x["gate"] for x in entries
                  if x["verdict"] == "PASS" and x["contract_ok"]]
        skip = entries[-1]
        good = (skip["verdict"] == "SKIPPED" and skip["contract_ok"] is False
                and skip["contract_gap"] == ["NOT_RUN"]
                and passed == ["G1_START"]
                and skip["gate"] not in passed)
        return "PASS" if good else "FAIL"

    cases = [
        ("一个人全包，八块都得在", "PASS", case_solo),
        ("三个人分工，不重不漏", "PASS", case_split),
        ("编制里漏了必备闸，必须报出来", "PASS", case_missing),
        ("编制里写了不存在的块，必须报出来", "PASS", case_unknown),
        ("同阶段两人分头跑，标成可并行", "PASS", case_parallel),
        ("同一块被两人认领，必须报冲突", "PASS", case_dup),
        ("正常结构化结果落盘，固定字段齐全", "PASS", case_struct_written),
        ("没产出结果文件，契约必须不通过", "PASS", case_no_result),
        ("结果文件跨 run，必须拒绝", "PASS", case_cross_run),
        ("前序失败后的 SKIPPED 不算通过", "PASS", case_skip_not_pass),
    ]
    ok = total = 0
    print("=" * 62)
    print("STACK 编排逻辑自测")
    print("=" * 62)
    for name, want, fn in cases:
        total += 1
        try:
            got = fn()
        except Exception as e:
            got = "EXCEPTION:%s" % e
        good = got == want
        ok += 1 if good else 0
        print("[%s] %s（期望 %s，实得 %s）" % ("OK  " if good else "判错!", name, want, got))
    print("-" * 62)
    print("SELFTEST=%d/%d" % (ok, total))
    print("STACK_SELFTEST=%s" % ("PASS" if ok == total else "FAIL"))
    return 0 if ok == total else 1


def main():
    ap = argparse.ArgumentParser(description="闸门积木编排器")
    ap.add_argument("cmd", choices=["plan", "run", "selftest"])
    ap.add_argument("--team", default=None, help="编制文件：写清这一轮几个人、各自负责哪几块")
    ap.add_argument("--root", default=None, help="项目根")
    ap.add_argument("--only", default=None, help="只跑这几块，逗号分隔")
    ap.add_argument("--keep-going", action="store_true", help="有一块失败也继续跑完（只作诊断）")
    ap.add_argument("--extra", default=None, help="透传给每块闸的额外参数，逗号分隔")
    a = ap.parse_args()

    if a.cmd == "selftest":
        return selftest()

    blocks, order, phase_name = load_blocks()
    team = load_team(a.team)
    plan = build_plan(blocks, order, team)

    if a.only:
        want = {x.strip().upper() for x in a.only.split(",") if x.strip()}
        kept = [b for b in plan["blocks"] if b["id"] in want]
        ids = {b["id"] for b in kept}
        plan["blocks"] = kept
        plan["count"] = len(kept)
        plan["groups"] = [dict(g, blocks=[b for b in g["blocks"] if b in ids])
                          for g in plan["groups"]]
        plan["groups"] = [g for g in plan["groups"] if g["blocks"]]
        plan["missing_must"] = [m for m in plan["missing_must"] if m in want]
        plan["ready"] = True

    if a.cmd == "plan":
        print_plan(plan, phase_name)
        return 0 if plan["ready"] else 1

    print_plan(plan, phase_name)
    if not plan["ready"]:
        print("PLAN_READY=NO — 编制本身有问题，不往下跑")
        return 1
    rid = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    extra = [x for x in (a.extra or "").split(",") if x.strip()]
    return run_plan(plan, a.root, extra, rid, a.keep_going)


if __name__ == "__main__":
    import _lib as L
    sys.exit(L.main_guard(main, "stack"))
