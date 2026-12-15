# -*- coding: utf-8 -*-
"""red_p3 —— P3 三处收尾改动反证。

测的都是盘上真实代码：
  A. _lib.emit 结果没落盘时，PASS 必须降级、不能给 0 退出码（真跑 emit）
  B. workflow.run 里 finalize 那段的兜底：用 AST 取【盘上真实源码段】，
     换桩函数 exec 一遍，看异常分类和退出码
  C. run_worker 启动前必须打出 seclogon 状态（真跑子进程）

不做的事：不碰真实交付区、不签名、不写历史账本、不改任何业务逻辑。
用法：python -B red_p3.py
退出码：0 全过；1 有红
"""
import ast
import contextlib
import io
import os
import subprocess
import sys
import tempfile
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import _lib as L  # noqa: E402
import workflow as W  # noqa: E402

CASES = []


def case(name, ok, detail=""):
    CASES.append((name, bool(ok), detail))
    print("[%s] %s%s" % ("OK  " if ok else "RED ", name,
                        ("  —— " + detail) if detail else ""))


def _grab(fn):
    """跑一遍并抓回控制台输出。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        r = fn()
    return r, buf.getvalue()


# ---------------------------------------------------------------- A. emit 结果没落盘要降级
def a_emit():
    bad = os.path.join(tempfile.gettempdir(), "p3_no_such_dir_%d" % os.getpid())
    # 用一个文件当目录，makedirs 必失败
    blocker = bad + "_blocker"
    with open(blocker, "w", encoding="utf-8") as f:
        f.write("x")
    try:
        code, out = _grab(lambda: L.emit("G_TEST_P3", "1.0.0", L.PASS, ["本来是过的"],
                                         out=blocker))
        case("A1 PASS 结果写不进 → 降级 RESULT_UNWRITTEN", "RESULT_UNWRITTEN" in out,
             "输出：%s" % out.strip().splitlines()[-2:])
        case("A2 降级后退出码是 5（不是 0）", code == 5, "exit=%r" % code)
        case("A3 降级后 blocks_next=True", "VERDICT=RESULT_UNWRITTEN" in out, "")

        code2, out2 = _grab(lambda: L.emit("G_TEST_P3", "1.0.0", L.FAIL, ["本来就没过"],
                                           out=blocker))
        case("A4 本来就 FAIL 时不被改判成别的", "VERDICT=FAIL" in out2 and code2 != 0,
             "exit=%r" % code2)

        ok_dir = os.path.join(tempfile.gettempdir(), "p3_emit_ok_%d" % os.getpid())
        code3, out3 = _grab(lambda: L.emit("G_TEST_P3", "1.0.0", L.PASS, ["正常的"],
                                           out=ok_dir))
        case("A5 写得进去时照常 PASS、退出码 0", code3 == 0 and "VERDICT=PASS" in out3,
             "exit=%r" % code3)
        case("A6 结果文件真的落在盘上",
             os.path.isfile(os.path.join(ok_dir, "G_TEST_P3_result.json")), ok_dir)
    finally:
        for p in (blocker,):
            try:
                os.remove(p)
            except OSError:  # 仅测试清理
                pass


# ---------------------------------------------------------------- B. finalize 兜底（取盘上真源码）
def _finalize_try_node():
    src_path = os.path.join(HERE, "workflow.py")
    with open(src_path, "r", encoding="utf-8") as f:
        src = f.read()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        b0 = node.body[0] if node.body else None
        if not isinstance(b0, ast.Assign):
            continue
        v = b0.value
        if not isinstance(v, ast.Call):
            continue
        fn = v.func
        if isinstance(fn, ast.Name) and fn.id == "finalize":
            return src, node
    return src, None


def b_finalize():
    src, node = _finalize_try_node()
    if node is None:
        case("B0 盘上 run() 里 finalize 调用被 try 包住", False, "没找到")
        return
    seg = ast.get_source_segment(src, node)
    n_handlers = len(node.handlers)
    htypes = []
    for h in node.handlers:
        try:
            htypes.append(ast.unparse(h.type) if h.type else "bare")
        except Exception:
            htypes.append("?")
    case("B1 finalize 调用被 try 包住", bool(seg), "行 %d，%d 个 except：%s"
         % (node.lineno, n_handlers, ",".join(htypes)))
    case("B2 兜住了 OSError 与 Exception 两类",
         any("OSError" in t for t in htypes) and any("Exception" in t or "BaseException" in t
                                                     for t in htypes),
         ",".join(htypes))

    # 不能靠 textwrap.dedent：段里有注释行，公共前缀会被算成 0。
    # 按节点的 col_offset 精确剥离每行前缀。
    _ind = node.col_offset
    _lines = []
    for _ln in seg.splitlines():
        if not _ln.strip():
            _lines.append("")
        elif _ln[:_ind].strip() == "":
            _lines.append(_ln[_ind:])
        else:
            _lines.append(_ln.lstrip())
    body = "\n".join(_lines)

    def run_seg(stub_finalize, stub_dump):
        ns = dict(vars(W))
        ns["finalize"] = stub_finalize
        ns["_dump"] = stub_dump
        ns["base"] = "BASEDIR"
        ns["a"] = SimpleNamespace(root="ROOTDIR", task_type="document",
                                  _trunc_ack=False, touches_db=False)
        ns["rid"] = "RUN_P3"
        ns["results"] = {}
        ns["force"] = False
        ns["staging"] = "STAGINGDIR"
        ns["DELIVERY_ROOT"] = getattr(W, "DELIVERY_ROOT", "DLV")
        _body_ind = chr(10).join(('    ' + _x) if _x.strip() else _x
                                  for _x in body.splitlines())
        code = "def _probe():\n" + _body_ind + "\n    return 'NO_RETURN'\n"
        exec(compile(code, "<p3 segment>", "exec"), ns)
        return _grab(ns["_probe"])

    # B3：OSError → ENV_BLOCKED / ACL_DENIED / 3
    def boom_os(*_a, **_k):
        raise PermissionError(13, "拒绝访问")

    r3, out3 = run_seg(boom_os, lambda *a, **k: ("/tmp/x", None))
    case("B3 finalize 撞 ACL → 退出码 3", r3 == 3, "exit=%r" % r3)
    case("B4 输出 RUN_STATE=ENV_BLOCKED", "RUN_STATE=ENV_BLOCKED" in out3, "")
    case("B5 输出 PATH_STATE=ACL_DENIED", "PATH_STATE=ACL_DENIED" in out3, "")

    # B6：其他异常 → FINALIZE_CRASH / 5（不能跟闸门 FAIL 的 1 混）
    def boom_rt(*_a, **_k):
        raise RuntimeError("复制到一半炸了")

    dump_calls = {}

    def fake_dump(*a, **k):
        dump_calls["verdict"] = k.get("verdict")
        dump_calls["exit_code"] = k.get("exit_code")

    r6, out6 = run_seg(boom_rt, fake_dump)
    case("B6 其他异常 → 退出码 5（不是 1）", r6 == 5, "exit=%r" % r6)
    case("B7 输出 FINALIZE_CRASH=1", "FINALIZE_CRASH=1" in out6, "")
    case("B8 崩溃时仍然落一份结果（verdict=FAIL exit_code=5）",
         dump_calls.get("exit_code") == 5, str(dump_calls))

    # B9：连结果都落不下去时，内层要兜住，不许再冒出去
    def boom_dump(*_a, **_k):
        raise OSError(28, "磁盘满了")

    r9, out9 = run_seg(boom_rt, boom_dump)
    case("B9 结果也落不下去时内层兜住、仍返回 5",
         r9 == 5 and "RESULT_DUMP_FAILED" in out9, "exit=%r" % r9)


# ---------------------------------------------------------------- C. seclogon 前置检查
def c_seclogon():
    p = os.path.join(os.path.dirname(HERE), "worker_cred", "run_worker.py")
    if not os.path.isfile(p):
        case("C1 run_worker 存在", False, p)
        return
    pr = subprocess.run([sys.executable, "-B", p], cwd=os.path.dirname(p),
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
    txt = (pr.stdout or b"").decode("utf-8", "replace")
    case("C1 启动前打出 SECLOGON= 状态", "SECLOGON=" in txt,
         " | ".join(x for x in txt.splitlines() if x.startswith("SECLOGON=")))
    case("C2 参数不对时仍先报 seclogon 再报用法",
         "SECLOGON=" in txt and "用法" in txt, "exit=%d" % pr.returncode)


def main():
    a_emit()
    b_finalize()
    c_seclogon()
    total = len(CASES)
    ok = sum(1 for _, k, _ in CASES if k)
    print("-" * 66)
    if ok == total:
        print("P3_CASES=%d/%d" % (ok, total))
        print("P3_RESULT=PASS")
        return 0
    print("P3_CASES=%d/%d" % (ok, total))
    for n, k, d in CASES:
        if not k:
            print("RED_CASE=%s  依据=%s" % (n, d))
    print("P3_RESULT=FAIL")
    return 1


if __name__ == "__main__":
    sys.exit(main())
