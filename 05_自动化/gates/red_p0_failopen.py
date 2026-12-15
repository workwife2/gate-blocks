# -*- coding: utf-8 -*-
"""red_p0_failopen.py —— P0 fail-open 红灯测试。

每条只断言一件事：**出错的时候必须拒绝，不能悄悄放行**。
修 P0 之前这些用例必须失败；修完之后必须全过。
不签、不提交、不动 P1/P2。

用法：python -B red_p0_failopen.py
退出码：0 全过；1 有任一条没守住
"""
import json
import os
import sys
import tempfile

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# 环境适配：老版本 Python 或被重定向的 stdout 没有 reconfigure。
# 这不是清理也不是交付，失败就退回默认编码，不影响任何判据。
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import anchor_store as AS
import ledger_chain as LC
import _lib as L

TMP = tempfile.mkdtemp(prefix="p0red_")
RESULTS = []


def case(name, fn):
    try:
        ok, detail = fn()
    except Exception as e:
        ok, detail = False, "用例自己抛了异常：%s: %s" % (type(e).__name__, e)
    RESULTS.append((name, bool(ok), detail))
    print("[%s] %s" % ("PASS" if ok else "FAIL", name))
    print("       %s" % detail)


def _write(p, s):
    with open(p, "w", encoding="utf-8") as f:
        f.write(s)
    return p


# ---------------------------------------------------------------- 1 外锚：坏文件必须抛
def c01():
    p = _write(os.path.join(TMP, "bad_anchor.json"), '{这不是 json')
    try:
        LC.load_anchor(p)
    except Exception as e:
        return True, "坏外锚抛了 %s：%s" % (type(e).__name__, str(e)[:90])
    return False, "坏外锚被当成空锚吞掉了 —— 删一个 json 就能把外锚清零"


# ---------------------------------------------------------------- 2 外锚：不存在是正常
def c02():
    p = os.path.join(TMP, "no_such_anchor.json")
    d = LC.load_anchor(p)
    if not isinstance(d, dict) or d.get("ledgers"):
        return False, "不存在时返回的东西不对：%r" % (d,)
    return True, "不存在 → 空锚（这一条不许被误伤，否则首次建档就做不了）"


# ---------------------------------------------------------------- 3 台账：坏文件必须抛
def c03():
    p = _write(os.path.join(TMP, "bad_ledger.json"), '{"entries": [坏掉了')
    try:
        d = LC.load(p)
    except Exception as e:
        return True, "坏台账抛了 %s：%s" % (type(e).__name__, str(e)[:90])
    return False, "坏台账被当成空账放行：entries=%r —— 整份台账一次清零" % (d.get("entries"),)


# ---------------------------------------------------------------- 4 非空台账 + 外锚被删 → 必须拒
def c04():
    d = tempfile.mkdtemp(dir=TMP)
    ledger = os.path.join(d, "ledger.json")
    anchor = os.path.join(d, "ledger_anchor.json")
    keep = LC.MERGED_ANCHOR
    LC.MERGED_ANCHOR = os.path.join(d, "merged.json")
    try:
        for i in range(3):
            LC.append(ledger, {"run_id": "R%d" % i}, anchor)
        n = len(LC.load(ledger).get("entries") or [])
        if n != 3:
            return False, "前置没造好，只写进 %d 条" % n
        os.remove(anchor)
        h, st, why = LC.append(ledger, {"run_id": "X"}, anchor)
    finally:
        LC.MERGED_ANCHOR = keep
    if h or st in ("BOOTSTRAP", "OK"):
        return False, "外锚被删后当成首次建档直接写了（状态 %s）—— 链头指纹被覆盖" % st
    return True, "拒写（%s）：%s" % (st, str(why)[:90])


# ---------------------------------------------------------------- 5 空台账 + 无外锚 → 允许建档
def c05():
    d = tempfile.mkdtemp(dir=TMP)
    ledger = os.path.join(d, "ledger.json")
    anchor = os.path.join(d, "ledger_anchor.json")
    keep = LC.MERGED_ANCHOR
    LC.MERGED_ANCHOR = os.path.join(d, "merged.json")
    try:
        h, st, why = LC.append(ledger, {"run_id": "R1"}, anchor)
    finally:
        LC.MERGED_ANCHOR = keep
    if st != "BOOTSTRAP" or not h:
        return False, "空台账首次建档被误拦：状态 %s，%s" % (st, str(why)[:80])
    return True, "空台账 + 无外锚 → 建档放行（不许修成一律拒写）"


# ---------------------------------------------------------------- 6 坏 generation 不得重置
def c06():
    d = {"generation": "abc"}
    try:
        g = AS._bump(d)
    except Exception as e:
        return True, "坏 generation 抛了 %s：%s" % (type(e).__name__, str(e)[:90])
    return False, "坏 generation 被归零后当成第 %r 代 —— 整份外锚被换过也看不出来" % (g,)


# ---------------------------------------------------------------- 7 set_ledger 必须核旧 head/length
def c07():
    d = tempfile.mkdtemp(dir=TMP)
    ap = os.path.join(d, "integrity_anchor.json")
    lg = os.path.join(d, "workflow_ledger.json")
    # 对照：1→2 是正常推进，不许拦（修过头会让每一次正常追加都拒写）
    AS.set_ledger(lg, "a" * 64, 1, path=ap)
    AS.set_ledger(lg, "b" * 64, 2, path=ap)
    rec2 = (AS.load(ap).get("ledgers") or {}).get(AS.key_of(lg)) or {}
    if rec2.get("head") != "b" * 64 or int(rec2.get("length") or 0) != 2:
        return False, "正常推进 1→2 被误伤：%r" % (rec2,)
    # 反证：条数倒退 2→1，必须拒，而且外锚一个字都不许变
    try:
        AS.set_ledger(lg, "c" * 64, 1, path=ap)
    except Exception as e:
        rec3 = (AS.load(ap).get("ledgers") or {}).get(AS.key_of(lg)) or {}
        if rec3.get("head") == "c" * 64:
            return False, "虽然抛了，但外锚已经被改了（%r）" % (rec3,)
        return True, "条数倒退被拒：%s，外锚原样" % type(e).__name__
    return False, "条数从 2 倒退到 1 却照写 —— 台账整份换掉再顺手改锚，谁都看不出来"


# ---------------------------------------------------------------- 8/9/10 读不到不许返回空串
def c08():
    p = os.path.join(TMP, "no_such_file.bin")
    try:
        got = L.sha256_file(p)
    except Exception as e:
        return True, "读不到的文件抛了 %s：%s" % (type(e).__name__, str(e)[:80])
    return False, "读不到的文件返回 %r —— 两个空串相等，被判成「内容没改过」" % (got,)


def c09():
    try:
        got = L.sha256_file(TMP)
    except Exception as e:
        return True, "目录当文件读抛了 %s：%s" % (type(e).__name__, str(e)[:80])
    return False, "目录也返回 %r —— 类型不对同样是空串冒充内容" % (got,)


def c10():
    p = os.path.join(TMP, "no_such_text.md")
    try:
        got = L.read_text(p)
    except Exception as e:
        return True, "读不到的文本抛了 %s：%s" % (type(e).__name__, str(e)[:80])
    return False, "读不到的文本返回 %r —— 空内容冒充「文件是空的」" % (got,)


# ---------------------------------------------------------------- 11 允许缺席的调用要有明确状态
def c11():
    fn = getattr(L, "sha256_file_optional", None)
    if fn is None:
        return False, "没有 sha256_file_optional —— 确实允许缺席的调用点无从区分「缺失」和「空」"
    h, st = fn(os.path.join(TMP, "no_such_opt.bin"))
    if (h, st) != ("", "MISSING"):
        return False, "缺失时应返回 ('','MISSING')，实得 (%r, %r)" % (h, st)
    fn_t = getattr(L, "read_text_optional", None)
    if fn_t is None:
        return False, "没有 read_text_optional"
    t, st2 = fn_t(os.path.join(TMP, "no_such_opt.md"))
    if (t, st2) != ("", "MISSING"):
        return False, "文本缺失时应返回 ('','MISSING')，实得 (%r, %r)" % (t, st2)
    return True, "optional 接口存在且能区分 MISSING"


# ---------------------------------------------------------------- 12 路径归一异常 → 拒绝
def c12():
    import workflow as W
    real = os.path.abspath
    target = os.path.normcase(W.HERE)

    def boom(p):
        try:
            if os.path.normcase(str(p)) == target:
                raise OSError("模拟归一化失败")
        except OSError:
            raise
        return real(p)

    W.os.path.abspath = boom
    try:
        ok, why = W._anchor_ok("D:\\some_root")
    finally:
        W.os.path.abspath = real
    if ok is False:
        return True, "归一化异常时判「不许放行」：%s" % str(why)[:90]
    return False, "归一化异常被 continue 跳过，结果仍然放行（ok=%r）—— 禁区判定可以靠造异常绕过" % (ok,)


# ---------------------------------------------------------------- 13 禁区判断异常 → 当禁区（保守）
def c13():
    import agent_adapter as AA
    real = os.path.abspath

    def boom(p):
        if str(p) == "<BAD>":
            raise OSError("模拟归一化失败")
        return real(p)

    AA.os.path.abspath = boom
    try:
        r = AA._inside("C:\\x\\y", "<BAD>")
    finally:
        AA.os.path.abspath = real
    if r is True:
        return True, "归一化异常时按「在禁区里」处理（保守排除）"
    return False, "归一化异常返回 %r（False=不在禁区=放行）—— 造个异常就能改禁区文件" % (r,)


# ---------------------------------------------------------------- 14/15 读状态时外锚读不了必须停
def _patch_wf_paths(W, d):
    old = (W.SUBLEDGER, W.LEDGER, W.LEDGER_ANCHOR)
    W.SUBLEDGER = os.path.join(d, "workflow_submissions.json")
    W.LEDGER = os.path.join(d, "workflow_ledger.json")
    W.LEDGER_ANCHOR = os.path.join(d, "ledger_anchor.json")
    return old


def _unpatch_wf_paths(W, old):
    W.SUBLEDGER, W.LEDGER, W.LEDGER_ANCHOR = old


def c14():
    import workflow as W
    d = tempfile.mkdtemp(dir=TMP)
    old = _patch_wf_paths(W, d)
    real = LC.anchor_rec

    def boom(*a, **k):
        raise OSError("模拟外锚读不了")

    LC.anchor_rec = boom
    try:
        W._sub_load()
    except W.StateBroken as e:
        return True, "外锚读不了 → StateBroken：%s" % str(e)[:90]
    except Exception as e:
        return True, "外锚读不了 → 抛 %s（不是静默放行）" % type(e).__name__
    finally:
        LC.anchor_rec = real
        _unpatch_wf_paths(W, old)
    return False, "外锚读不了被当成「从没提交过」，返回空账放行 —— 删外锚即可无限重推"


def c15():
    import workflow as W
    d = tempfile.mkdtemp(dir=TMP)
    old = _patch_wf_paths(W, d)
    real = LC.anchor_rec

    def boom(*a, **k):
        raise OSError("模拟外锚读不了")

    LC.anchor_rec = boom
    try:
        W._ledger_check_state()
    except W.StateBroken as e:
        return True, "外锚读不了 → StateBroken：%s" % str(e)[:90]
    except Exception as e:
        return True, "外锚读不了 → 抛 %s（不是静默放行）" % type(e).__name__
    finally:
        LC.anchor_rec = real
        _unpatch_wf_paths(W, old)
    return False, "外锚读不了被当成空账 —— 删台账 + 坏外锚即可抹掉全部交付记录"


CASES = [
    ("外锚坏 JSON 必须抛", c01),
    ("外锚不存在→空锚（对照）", c02),
    ("台账坏 JSON 必须抛", c03),
    ("非空台账删外锚必须拒", c04),
    ("空台账无外锚→建档（对照）", c05),
    ("坏 generation 不得重置", c06),
    ("set_ledger 必须核旧条数", c07),
    ("文件读不到 sha256 必须抛", c08),
    ("目录当文件读必须抛", c09),
    ("文本读不到必须抛", c10),
    ("optional 接口区分 MISSING", c11),
    ("_anchor_ok 归一异常必须拒", c12),
    ("_inside 归一异常当禁区", c13),
    ("_sub_load 外锚读不了必须停", c14),
    ("_ledger_check_state 外锚读不了必须停", c15),
]


def main():
    print("=" * 70)
    print("P0 fail-open 红灯测试（修复前必须失败）")
    print("=" * 70)
    for name, fn in CASES:
        case(name, fn)
    ok = sum(1 for _n, good, _d in RESULTS if good)
    total = len(RESULTS)
    print("-" * 70)
    print("RED_CASES=%d/%d" % (ok, total))
    bad = [n for n, good, _d in RESULTS if not good]
    if bad:
        print("RED_STILL_OPEN=%s" % ",".join(bad))
    print("RED_RESULT=%s" % ("PASS" if ok == total else "FAIL"))
    # 同一结论再报一行：验收表按 P0_RESULT 这个叫法抓
    print("P0_RESULT=%s" % ("PASS" if ok == total else "FAIL"))
    return 0 if ok == total else 1


if __name__ == "__main__":
    sys.exit(main())
