# -*- coding: utf-8 -*-
"""gates/_lib.py —— 所有闸门共用的一套契约。

一个闸门只做三件事：读盘上事实、算哈希、给 PASS/FAIL。
这里把这三件事和输出格式写死，闸门自己不许另写一套，
否则各闸各说各话，串起来就没有约束力。

统一输出（每个闸都打印，并落盘 gate_result.json）：
  GATE=<编号>
  VERDICT=PASS|FAIL|NOT_SETUP
  GATE_EXITCODE=0|1|3
  REASON=...
  RESULT_FILE=<落盘路径>

三态的含义，不许混：
  PASS      = 盘上的事实支持“可以往下走”
  FAIL      = 盘上的事实不支持，硬拦
  NOT_SETUP = 这张凭证还没建立（机制没接入），同样不许往下走，
              但要和 FAIL 分开：FAIL 是有人违规，NOT_SETUP 是还没装上。
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import traceback

# 环境适配：老版本 Python 或被重定向的 stdout 没有 reconfigure。
# 这不是清理也不是交付，失败就退回默认编码，不影响任何判据。
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PASS, FAIL, NOT_SETUP = "PASS", "FAIL", "NOT_SETUP"
# SKIP：任务类型不要求这块闸（凭证里预先声明过），跳过不算失败，退出码按 0 算
SKIP = "SKIP"
EXITCODE = {PASS: 0, FAIL: 1, NOT_SETUP: 3, SKIP: 0}
SPEC = "gate-result/1"

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(HERE, "_results")

# 真正的禁区：程序自己、系统目录、盘符根。这些不是“实验场”。
FORBIDDEN = [
    (r"appdata[\\/]roaming[\\/]alita", "ALITA 自己的程序/数据目录"),
    (r"program files", "系统程序目录"),
    (r"[\\/]windows([\\/]|$)", "系统目录"),
]


class LibError(Exception):
    """读盘失败：带文件、状态、原因，不打裸栈。

    2026-12-12 修 P0：原来 sha256_file / read_text 读失败返回空串。
    两个读不到的文件算出来都是 ""，比一下就相等 —— 被判成「内容没改过」。
    现在读不出来就抛，确实允许缺席的调用点走 *_optional 拿明确状态。
    """

    def __init__(self, path, state, reason):
        self.path = path or ""
        self.state = state
        self.reason = reason
        super().__init__("状态=%s 文件=%s 原因=%s" % (state, self.path or "<未给>", reason))


# ---------------------------------------------------------------- 基础
def now_str():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def norm(p):
    """规范化真实路径。软链/相对路径/大小写全归一，后面所有比较都用它。"""
    if not p:
        return ""
    return os.path.normcase(os.path.realpath(os.path.abspath(p)))


def is_within(child, parent):
    """child 是否位于 parent 之内（含 parent 本身）。"""
    c, p = norm(child), norm(parent)
    if not c or not p:
        return False
    if c == p:
        return True
    return c.startswith(p.rstrip("\\/") + os.sep)


def sha256_file(p):
    """算文件哈希。读不了就抛 LibError —— 绝不返回空串。

    空串会跟「空文件」撞车，于是「读失败」被当成「内容没改」。
    确实允许文件缺席的调用点，用 sha256_file_optional 拿明确状态。
    """
    if not p:
        raise LibError(p, "EMPTY_PATH", "没有给路径，算不了哈希")
    if not os.path.exists(p):
        raise LibError(p, "MISSING", "文件不存在")
    if not os.path.isfile(p):
        raise LibError(p, "NOT_A_FILE", "不是普通文件（可能是目录）")
    h = hashlib.sha256()
    try:
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError as e:
        raise LibError(p, "UNREADABLE", "读取失败：%s" % e)
    return h.hexdigest()


def sha256_file_optional(p):
    """允许缺席的地方用它。返回 (哈希, 状态)：状态 OK / MISSING / NOT_A_FILE / UNREADABLE。

    「缺失」和「空文件」必须能分开 —— 前者按理不算改动，后者算了就该变。
    """
    try:
        return sha256_file(p), "OK"
    except LibError as e:
        return "", e.state


def sha256_text(s):
    return hashlib.sha256((s or "").encode("utf-8")).hexdigest()


def read_text(p):
    """读文本。读不了就抛 LibError —— 空串不冒充「文件是空的」。"""
    if not p:
        raise LibError(p, "EMPTY_PATH", "没有给路径，读不了")
    if not os.path.exists(p):
        raise LibError(p, "MISSING", "文件不存在")
    try:
        with open(p, "r", encoding="utf-8-sig", errors="replace") as f:
            return f.read()
    except OSError as e:
        raise LibError(p, "UNREADABLE", "读取失败：%s" % e)


def read_text_optional(p):
    """允许缺席的地方用它。返回 (文本, 状态)：状态 OK / MISSING / UNREADABLE。"""
    try:
        return read_text(p), "OK"
    except LibError as e:
        return "", e.state


def read_json(p):
    """读 JSON；不存在或坏了返回 (None, 原因)。"""
    if not os.path.exists(p):
        return None, "文件不存在：%s" % p
    try:
        with open(p, "r", encoding="utf-8-sig") as f:
            return json.load(f), ""
    except Exception as e:
        return None, "JSON 读不了：%s" % e


def read_json_with_sha(p):
    """同一份原始字节只读一次，同时返回 JSON、错误和 SHA-256。"""
    if not os.path.exists(p):
        return None, "文件不存在：%s" % p, ""
    try:
        with open(p, "rb") as f:
            raw = f.read()
        data = json.loads(raw.decode("utf-8-sig"))
        return data, "", hashlib.sha256(raw).hexdigest()
    except Exception as e:
        return None, "JSON 读不了：%s" % e, ""


def git(repo, *args):
    """在 repo 里跑 git，返回 (退出码, 合并输出)。跑不起来返回 (-1, 原因)。"""
    try:
        r = subprocess.run(
            ["git", "-c", "core.quotepath=false"] + list(args), cwd=repo, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except Exception as e:
        return -1, str(e)


def files_under(d, pattern=None):
    import re
    out = []
    if not os.path.isdir(d):
        return out
    for name in sorted(os.listdir(d)):
        p = os.path.join(d, name)
        if os.path.isfile(p) and (pattern is None or re.search(pattern, name)):
            out.append(p)
    return out


# ---------------------------------------------------------------- 输出
def _failed_conditions(measured):
    """统一失败条件字段；兼容单卡 failed 与逐库 *_failed。"""
    if not isinstance(measured, dict):
        return []
    direct = measured.get("failed_conditions")
    if isinstance(direct, list):
        return [str(x) for x in direct]
    direct = measured.get("failed")
    if isinstance(direct, list):
        return [str(x) for x in direct]
    out = []
    for key, value in measured.items():
        if not str(key).endswith("_failed") or not isinstance(value, list):
            continue
        for cid in value:
            cid = str(cid)
            if cid not in out:
                out.append(cid)
    return out


def _skipped_ids(measured):
    """统一 skipped 条件字段；兼容单卡、逐库和 conds 明细。"""
    if not isinstance(measured, dict):
        return []
    direct = measured.get("skipped_ids")
    if isinstance(direct, list):
        return [str(x) for x in direct]
    direct = measured.get("skipped")
    if isinstance(direct, list):
        return [str(x) for x in direct]
    out = []
    for key, value in measured.items():
        if str(key).endswith("_skipped") and isinstance(value, list):
            for cid in value:
                cid = str(cid)
                if cid not in out:
                    out.append(cid)
    conds = measured.get("conds")
    groups = conds.values() if isinstance(conds, dict) else [conds]
    for rows in groups:
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, dict) and row.get("state") == "skip":
                cid = str(row.get("id") or "")
                if cid and cid not in out:
                    out.append(cid)
    return out


def cond_card_meta(card, card_file):
    """条件卡身份：文件名、绝对路径、完整内容哈希和卡版本。"""
    p = os.path.abspath(card_file)
    return {
        "cond_card": os.path.basename(p),
        "cond_card_path": p,
        "cond_card_sha256": str((card or {}).get("_raw_sha256") or ""),
        "cond_card_version": str((card or {}).get("version") or ""),
    }


def emit(gate_id, gate_version, verdict, reasons, inputs=None, measured=None,
         root=None, run_dir=None, out=None, quiet=False):
    """把结论写成统一格式：控制台几行 + 一份 gate_result.json。"""
    reasons = [r for r in (reasons or []) if r]
    payload = {
        "spec": SPEC,
        "gate": gate_id,
        "gate_version": gate_version,
        "checked_at": now_str(),
        "root": root or "",
        "run_dir": run_dir or "",
        "verdict": verdict,
        "exit_code": EXITCODE.get(verdict, 1),
        "blocks_next": verdict != PASS,
        "inputs": inputs or {},
        "measured": measured or {},
        "failed_conditions": _failed_conditions(measured),
        "skipped_ids": _skipped_ids(measured),
        "reasons": reasons,
    }
    outdir = out or DEFAULT_OUT
    result_file = ""
    try:
        os.makedirs(outdir, exist_ok=True)
        result_file = os.path.join(outdir, "%s_result.json" % gate_id)
        with open(result_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception as e:
        # 2026-12-12 补：原来只追加一行原因，verdict 和退出码都不动 ——
        # 结果是「判 PASS、退出码 0，但盘上一个字都没写」。自动化只看退出码，
        # 会当成一切正常。写不下去必须降级。
        payload["reasons"].append("结果没落盘：%s" % e)
        payload["result_written"] = False
        if verdict == PASS:
            verdict = "RESULT_UNWRITTEN"
            payload["verdict"] = verdict
            payload["exit_code"] = 5
            payload["blocks_next"] = True
            payload["reasons"].append(
                "结论是 PASS 但结果没落盘 → 降级为 RESULT_UNWRITTEN，退出码 5，"
                "不当通过处理")
        result_file = ""
    else:
        payload["result_written"] = True

    if not quiet:
        print("GATE=%s" % gate_id)
        print("GATE_VERSION=%s" % gate_version)
        print("VERDICT=%s" % payload["verdict"])
        for r in payload["reasons"]:
            print("REASON=%s" % r)
        if measured:
            print("MEASURED=%s" % json.dumps(measured, ensure_ascii=False))
        if result_file:
            print("RESULT_FILE=%s" % result_file)
        print("GATE_EXITCODE=%d" % payload["exit_code"])
    return payload["exit_code"]


# ---------------------------------------------------------------- 统一入口
def argv_parser(gate_id, description, version):
    ap = argparse.ArgumentParser(description="%s v%s · %s" % (gate_id, version, description))
    ap.add_argument("cmd", choices=["check", "selftest"], help="check 查真实盘面；selftest 造真错验闸门")
    ap.add_argument("--root", default=None, help="项目根（必填）")
    ap.add_argument("--run-dir", default=None, help="这一轮任务的目录")
    ap.add_argument("--out", default=None, help="gate_result.json 落盘目录")
    ap.add_argument("--card-root", default=None, help="卡里声明的项目根，用来对身份")
    ap.add_argument("--target", action="append", default=[], help="要核的目标路径，可多次给")
    ap.add_argument("--card", default=None, help="任务卡原文文件")
    ap.add_argument("--decision", default=None, help="放行裁决文件")
    ap.add_argument("--task", default=None, help="卡号/任务号")
    ap.add_argument("--repo", default=None, help="仓库路径")
    ap.add_argument("--commit", default=None, help="40 位提交号")
    ap.add_argument("--receipt", default=None, help="执行回执文件")
    ap.add_argument("--doc", default=None, help="要核引用的交卷文件")
    ap.add_argument("--require-target", action="store_true", help="串联时必须给 target，没给就 FAIL")
    ap.add_argument("--cards-manifest", default=None, help="卡目录清单，清单上每个卡目录都必须有当前指针")
    ap.add_argument("--json", action="store_true", help="把完整结果 JSON 打到控制台")
    return ap


def main_gate(gate_id, version, description, check_fn, selftest_fn):
    """每个闸的 main 都走这里，保证用法和输出完全一致。"""
    a = argv_parser(gate_id, description, version).parse_args()
    if a.cmd == "selftest":
        return selftest_fn()

    if not a.root and gate_id != "G5_FLOW":
        return emit(gate_id, version, NOT_SETUP, ["缺 --root，不知道该核哪个项目"],
                    out=a.out)

    verdict, reasons, inputs, measured = check_fn(a)

    rc = emit(gate_id, version, verdict, reasons, inputs, measured,
              root=a.root, run_dir=a.run_dir, out=a.out,
              quiet=a.json)
    if a.json:
        print(json.dumps({"gate": gate_id, "verdict": verdict, "reasons": reasons,
                          "measured": measured}, ensure_ascii=False, indent=2))
    return rc


# ---------------------------------------------------------------- 入口守卫
def main_guard(main_fn, tag="", crash_code=1):
    """所有 CLI 入口都走这里，别让栈直接糊到屏幕上。

    为什么要它：二十多个模块各自 sys.exit(main())，一崩就是一屏 Traceback，
    看不出是哪个文件哪一行、为什么。自动化链路还会把「程序崩了」和
    「闸门判 FAIL」都当成退出码 1，分不清。

    约定：
      SystemExit        原码透传 —— repair_loop 的 0/2/4/5/6/7 这类约定不能被改
      KeyboardInterrupt 返回 130
      main 返回 None    当 0（没返回值就是没事）
      其它异常          打 ENTRY_CRASH / 文件 / 行 / 原因，返回 crash_code
    要完整栈排错时设环境变量 GATES_DEBUG=1。
    """
    name = tag or "<未命名入口>"
    try:
        rc = main_fn()
        return 0 if rc is None else rc
    except SystemExit as e:
        code = e.code
        if code is None:
            return 0
        if isinstance(code, int):
            return code
        print("EXIT_MESSAGE=%s" % code)
        return crash_code
    except KeyboardInterrupt:
        print("INTERRUPTED=%s 用户中断（Ctrl+C）" % name)
        print("ENTRY_EXITCODE=130")
        return 130
    except Exception as e:
        if os.environ.get("GATES_DEBUG"):
            raise
        print("ENTRY_CRASH=%s" % name)
        print("EXCEPTION_TYPE=%s" % type(e).__name__)
        print("REASON=%s" % str(e)[:800])
        tb = traceback.extract_tb(sys.exc_info()[2])
        if tb:
            last = tb[-1]
            print("AT=%s:%d" % (last.filename, last.lineno or 0))
            if last.line:
                print("LINE=%s" % last.line.strip()[:200])
        print("ENTRY_EXITCODE=%d" % crash_code)
        return crash_code


# 已穿外套的入口。red_p2.py 会核这张表：凡有 __main__ 的模块，
# 要么在这张表里，要么在下面两张表里，不许两头都不沾。
MAIN_GUARD_MODULES = (
    "workflow.py", "runner.py", "stack.py", "attack_suite.py", "integrity.py",
    "repair_loop.py", "agent_adapter.py", "preflight.py", "issue.py",
    "run_close.py", "human_sign.py", "fixloop.py", "hub.py", "reviewer.py",
    "supervise.py", "view_flow.py", "watchdog.py", "ledger_chain.py",
    "task_types.py", "g1_start.py", "g2_repo.py", "g3a_commit.py",
    "g3b_ref.py", "g4_current.py", "g5_flow.py", "g6_handoff.py", "g7_data.py",
)

# 有 __main__ 但不穿外套：测试驱动和一次性脚本。
# 它们崩了就该看见栈 —— 栈本身就是给人调试用的证据。
NO_GUARD_MODULES = (
    "red_p0_failopen.py", "red_p1.py", "red_p2.py", "red_p3.py",
    "_run_all_selftest.py", "_收尾_重签与真跑.py",
)

# 纯库：没有 CLI 入口，异常由调用方处理，不需要 main_guard。
LIB_ONLY_MODULES = ("_lib.py",)


# ---------------------------------------------------------------- 自测脚手架
def selftest_suite(gate_id, version, cases, out_default=None):
    """cases: [(名字, 期望 verdict, callable 返回 verdict)]
    期望和实际一致才算过。任何一条不过，整闸 selftest 就是 FAIL。"""
    ok = total = 0
    print("=" * 62)
    print("%s v%s 自测：造真错必须拦住，造合格必须放行" % (gate_id, version))
    print("=" * 62)
    for name, want, fn in cases:
        total += 1
        try:
            got = fn()
        except Exception as e:
            got = "EXCEPTION:%s" % e
        good = (got == want)
        ok += 1 if good else 0
        label = {"PASS": "放行", "FAIL": "拦住", "NOT_SETUP": "未接入"}.get(got, got)
        print("[%s] %s  （期望 %s，实得 %s）"
              % ("OK  " if good else "判错!", name,
                 {"PASS": "放行", "FAIL": "拦住", "NOT_SETUP": "未接入"}.get(want, want), label))
    print("-" * 62)
    print("SELFTEST=%d/%d" % (ok, total))
    print("SELFTEST_RESULT=" + (PASS if ok == total else FAIL))
    emit(gate_id, version, PASS if ok == total else FAIL,
         ["自测 %d/%d" % (ok, total)], measured={"cases": total, "passed": ok},
         out=out_default or os.path.join(DEFAULT_OUT, "_selftest"))
    return 0 if ok == total else 1
