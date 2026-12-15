# -*- coding: utf-8 -*-
"""ledger_chain.py —— 台账哈希链 + 项目根之外的外锚，唯一写入口。

为什么要有它
    原来 _results/workflow_ledger.json 和 workflow_submissions.json 都是普通 JSON。
    删掉一条、改一个数，事后没有任何办法发现。已经有外锚的只有闸门代码
    （_工作流外锚/integrity_anchor.json），所以目前能证明「代码没被改」，
    不能证明「运行台账没被改」。

两条防线的分工
    链内：每条记录带 prev + hash，hash = sha256(prev_hash + canon(本条 JSON))。
          在文件内部改、删任意一条，下一条的 prev / hash 立刻对不上。
    链外：每次写入后，把链头 hash 和条数记进项目根之外的 ledger_anchor.json。
          连最后一条一起改、并把后面的 hash 全部重算（内部自洽），
          链头就和外锚对不上 —— 这一步是只有外锚能抓的。

退出码
    0  正常
    5  链断 / 拒写（文件内部对不上）
    6  外锚对不上（链头或条数跟项目根之外记的不一致）

用法
    python ledger_chain.py append --ledger <台账路径> --entry "{\"run_id\":\"X\"}" [--anchor <外锚路径>]
    python ledger_chain.py verify --ledger <台账路径> [--anchor <外锚路径>]
    python ledger_chain.py selftest
"""

import argparse
import hashlib
import json
import os
import sys
sys.dont_write_bytecode = True
import tempfile
from datetime import datetime

import anchor_store as AS

SPEC = "ledger-chain/1"
ANCHOR_SPEC = "ledger-anchor/1"
DEFAULT_ANCHOR = os.path.join(os.path.dirname(AS.DEFAULT), "ledger_anchor.json")
# 合并外锚：清单哈希和台账链头记在同一份文件里（与 integrity 的外锚是同一份）。
# 台账锚（ledger_anchor.json）保留，只当兼容；合并锚才是「一次核完」用的那一份。
MERGED_ANCHOR = AS.DEFAULT
ZERO = "0" * 64
ALG = "v2"

RC_OK = 0
RC_BROKEN = 5
RC_ANCHOR = 6


class LedgerError(Exception):
    """台账 / 外锚读不了或结构不对：带文件、状态、原因，不打裸栈。

    2026-12-12 修 P0：fail-open 的老毛病是「读不出来就当没有」——
    删掉或写坏一个 json 就等于从没记过。这里反过来：读不出来就停，
    并说清哪个文件、什么状态、为什么。
    """

    def __init__(self, path, state, reason):
        self.path = path or ""
        self.state = state
        self.reason = reason
        super().__init__("状态=%s 文件=%s 原因=%s" % (state, self.path or "<未给>", reason))


# ---------------------------------------------------------------- 指纹
def canon(obj):
    """规范化 JSON：排序键、去空白。两边必须用同一个函数，否则算不出同一个 hash。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _body_of(entry):
    return {k: v for k, v in entry.items() if k not in ("hash", "prev", "alg")}


def h_v2(prev, body):
    return hashlib.sha256((prev + canon(body)).encode("utf-8")).hexdigest()


def h_v1(entry):
    """旧算法：sha256(canon(整条去掉 hash))，prev 在 body 里面。为了不把历史台账判成篡改。"""
    body = {k: v for k, v in entry.items() if k != "hash"}
    return hashlib.sha256(
        json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def entry_hash(prev, entry):
    if entry.get("alg") == ALG:
        return h_v2(prev, _body_of(entry))
    return h_v1(entry)


def verify_chain(entries):
    """逐条核。返回 (ok, 说明)。"""
    prev = ZERO
    for i, e in enumerate(entries, 1):
        if not isinstance(e, dict):
            return False, "第 %d 条不是对象" % i
        if e.get("prev") != prev:
            return False, "第 %d 条的 prev 对不上（前面有记录被删或被改）" % i
        if e.get("hash") != entry_hash(prev, e):
            return False, "第 %d 条内容被改过（hash 不符）" % i
        prev = e["hash"]
    return True, "链条完整，%d 条" % len(entries)


def head_of(entries):
    return entries[-1]["hash"] if entries else ZERO


# ---------------------------------------------------------------- 读写
def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load(ledger_path):
    """读台账。三种情形必须分开，不许混成一种：

      MISSING  文件不存在 —— 返回空账（首次建档走这条，合法）
      INVALID  存在但读不了 / JSON 坏 / 结构不对 —— 抛 LedgerError，绝不当空账

    2026-12-12 修 P0：原来读失败返回空 entries，等于「整份台账一次清零」——
    链条、外锚全都不用核了，删掉或写坏一个 json 就能把历史抹掉。
    """
    d = {"spec": SPEC, "entries": []}
    if not os.path.exists(ledger_path):
        return d
    try:
        with open(ledger_path, "r", encoding="utf-8") as f:
            got = json.load(f)
    except OSError as e:
        raise LedgerError(ledger_path, "LEDGER_UNREADABLE", "读取失败：%s" % e)
    except ValueError as e:
        raise LedgerError(ledger_path, "LEDGER_INVALID", "JSON 解析失败：%s" % e)
    if not isinstance(got, dict):
        raise LedgerError(ledger_path, "LEDGER_INVALID",
                          "顶层不是 json 对象，实为 %s；这份台账不能当空账" % type(got).__name__)
    got.setdefault("spec", SPEC)
    ent = got.get("entries", [])
    if not isinstance(ent, list):
        raise LedgerError(ledger_path, "LEDGER_INVALID",
                          "entries 不是列表，实为 %s；不能当空账" % type(ent).__name__)
    got["entries"] = ent
    return got


def _save_json(path, data):
    p = os.path.dirname(os.path.abspath(path))
    if p:
        os.makedirs(p, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def save(ledger_path, data):
    _save_json(ledger_path, data)


def anchor_key(ledger_path):
    """外锚里用哪把钥匙记这份台账。用规范化绝对路径，跨盘也不打架。"""
    return os.path.normcase(os.path.abspath(ledger_path)).replace("\\", "/")


def load_anchor(anchor_path):
    """读台账锚。三种情形必须分开：

      MISSING  文件不存在 —— 返回空锚（真的还没有，首次建档走这条）
      INVALID  存在但读不了 / JSON 坏 / 结构不对 —— 抛 LedgerError，绝不当空锚

    2026-12-12 修 P0：原来是 `except Exception: pass` 直接返回空锚，
    于是外锚一坏就被当成「从没记过」，换一把锁继续记账还不报错。
    """
    d = {"spec": ANCHOR_SPEC, "ledgers": {}}
    if not anchor_path:
        return d
    if not os.path.exists(anchor_path):
        return d
    try:
        with open(anchor_path, "r", encoding="utf-8") as f:
            got = json.load(f)
    except OSError as e:
        raise LedgerError(anchor_path, "ANCHOR_UNREADABLE", "读取失败：%s" % e)
    except ValueError as e:
        raise LedgerError(anchor_path, "ANCHOR_INVALID", "JSON 解析失败：%s" % e)
    if not isinstance(got, dict):
        raise LedgerError(anchor_path, "ANCHOR_INVALID",
                          "顶层不是 json 对象，实为 %s；这份锚不能当空锚" % type(got).__name__)
    if "ledgers" in got and not isinstance(got.get("ledgers"), dict):
        raise LedgerError(anchor_path, "ANCHOR_INVALID",
                          "ledgers 不是对象，实为 %s；这份锚不能当空锚"
                          % type(got.get("ledgers")).__name__)
    got.setdefault("spec", ANCHOR_SPEC)
    got.setdefault("ledgers", {})
    return got


def save_anchor(anchor_path, data):
    _save_json(anchor_path, data)


def anchor_rec(anchor_path, ledger_path):
    return (load_anchor(anchor_path).get("ledgers") or {}).get(anchor_key(ledger_path))


def merged_rec(ledger_path, path=None):
    """合并外锚里这份台账的记录。文件不存在返回 None；读不了 / 结构不对就抛。

    为什么要单独看它：台账锚和合并锚是两份记录，只要有一份还记着这份台账，
    就不能宣称「历史上没写过」。
    """
    d = AS.load(path or MERGED_ANCHOR)
    kf = getattr(AS, "key_of", None) or anchor_key
    rec = (d.get("ledgers") or {}).get(kf(ledger_path))
    return rec if isinstance(rec, dict) else None


# ---------------------------------------------------------------- 唯一写入口
def append(ledger_path, entry, anchor_path=None, at=None):
    """往台账追加一条。

    返回 (hash 或 None, 状态, 说明)。状态取值：OK / BOOTSTRAP / BROKEN / ANCHOR。
    写之前先核三件事，任一不过就一个字都不写：
      1) 现有链条本身自洽（前一条没被改、没被删）；
      2) 现有链头与项目根之外的外锚记录一致；
      3) 只有「台账为空、台账锚与合并锚都没有旧记录」才算首次建档。

    2026-12-12 修 P0：原来第 3 条只看台账锚。台账里有 6 条、把台账锚删掉，
    再追加一条就被当成首次建档，把链头指纹原地覆盖 —— 删一个 json 就洗白了。
    """
    anchor_path = anchor_path or DEFAULT_ANCHOR
    try:
        data = load(ledger_path)
        entries = data.get("entries") or []
        rec = anchor_rec(anchor_path, ledger_path)
        merged = None if rec is not None else merged_rec(ledger_path)
    except LedgerError as e:
        # 读不出来就拒写，并把文件 / 状态 / 原因原样带回去，不吞
        return None, "ANCHOR", "拒写：台账或外锚读不了（%s）" % e

    ok, why = verify_chain(entries)
    if not ok:
        return None, "BROKEN", "拒写：%s" % why

    head = head_of(entries)
    boot = rec is None
    if not boot:
        if rec.get("head") != head:
            return None, "ANCHOR", ("拒写：外锚记的链头 %s 与盘上 %s 对不上（最后一条被改过，"
                                   "或整份台账被换过）" % (str(rec.get("head"))[:16], head[:16]))
        try:
            want = int(rec.get("count", -1))
        except Exception:
            return None, "ANCHOR", ("拒写：外锚记的条数不是整数（%r），判不了账上几条"
                                   % (rec.get("count"),))
        if want != len(entries):
            return None, "ANCHOR", ("拒写：外锚记 %d 条，盘上 %d 条（有记录被删或被塞进来）"
                                   % (want, len(entries)))
    else:
        # 首次建档的门槛：台账必须真的是空的，两份锚都不能有旧记录
        if entries:
            return None, "ANCHOR", (
                "拒写：台账里已有 %d 条（现链头 %s），但外锚里没有这份台账的记录 —— "
                "外锚被删了，或者这份台账是被换进来的。不当成首次建档"
                % (len(entries), head[:16]))
        if merged is not None:
            return None, "ANCHOR", (
                "拒写：台账锚里没有这份台账，但合并外锚还记着它（链头 %s、%s 条）—— "
                "两份锚不一致，先查清哪一份是真的"
                % (str(merged.get("head"))[:16], merged.get("length")))

    body = dict(entry)
    for k in ("hash", "prev", "alg"):
        body.pop(k, None)
    new = {"prev": head, "alg": ALG}
    new.update(body)
    new["hash"] = h_v2(head, body)
    entries.append(new)
    data.setdefault("spec", SPEC)
    data["entries"] = entries
    data["head"] = new["hash"]
    data["count"] = len(entries)
    save(ledger_path, data)

    newrec = {"head": new["hash"], "count": len(entries), "at": at or now(),
              "ledger": os.path.abspath(ledger_path)}
    if boot:
        newrec["bootstrap"] = True
        newrec["bootstrap_preexisting"] = len(entries) - 1
    anc = load_anchor(anchor_path)
    anc.setdefault("ledgers", {})[anchor_key(ledger_path)] = newrec
    save_anchor(anchor_path, anc)

    # 合并外锚：同一份文件里同时记清单哈希与这份台账的链头（清单那一段不动）。
    # 写不进去只降级、不拦追加，但必须喊出来 —— 静默降级等于没有这一层。
    try:
        AS.set_ledger(ledger_path, new["hash"], len(entries), path=MERGED_ANCHOR)
    except Exception as e:
        print("MERGED_ANCHOR_UPDATE=FAIL —— 合并外锚没更新（%s）；这一轮只更新了台账锚，"
              "「清单 + 链头一次核完」这层这轮不成立" % e)

    return new["hash"], ("BOOTSTRAP" if boot else "OK"), \
        ("已写入第 %d 条%s" % (len(entries), "（首次建档，历史 %d 条一并纳入）"
                                % (len(entries) - 1) if boot else ""))


# ---------------------------------------------------------------- 核验
def verify(ledger_path, anchor_path=None):
    """返回 (退出码, 说明)。不看外锚时只能抓文件内部的改删。"""
    try:
        data = load(ledger_path)
        rec = anchor_rec(anchor_path, ledger_path) if anchor_path else None
    except LedgerError as e:
        return RC_ANCHOR, "台账或外锚读不了：%s" % e
    entries = data.get("entries") or []
    ok, why = verify_chain(entries)
    if not ok:
        return RC_BROKEN, why
    if not anchor_path:
        return RC_OK, why
    if rec is None:
        return RC_ANCHOR, ("外锚里没有这份台账的记录（外锚被删了，或这是一份来路不明的台账）")
    head = head_of(entries)
    if rec.get("head") != head:
        return RC_ANCHOR, ("链头 %s 与外锚 %s 对不上（最后一条被改过，或整份台账被换过）"
                           % (head[:16], str(rec.get("head"))[:16]))
    try:
        want = int(rec.get("count", -1))
    except Exception:
        return RC_ANCHOR, "外锚记的条数不是整数（%r），判不了账上几条" % (rec.get("count"),)
    if want != len(entries):
        return RC_ANCHOR, "条数 %d 与外锚记的 %d 对不上（有记录被删或被追加过）" % (len(entries), want)
    return RC_OK, "%s；链头 %s 与外锚一致" % (why, head[:16])


# ---------------------------------------------------------------- 自测
def selftest():
    ok = 0
    results = []

    def chk(name, got, want):
        nonlocal ok
        good = (got == want)
        ok += 1 if good else 0
        results.append("[%s] %s（期望 %s，实得 %s）"
                       % ("OK  " if good else "判错!", name, want, got))
        return good

    global MERGED_ANCHOR
    keep_merged = MERGED_ANCHOR
    d = tempfile.mkdtemp(prefix="lc_")
    ledger = os.path.join(d, "ledger.json")
    anchor = os.path.join(d, "anchor", "ledger_anchor.json")
    # 合并外锚也放到临时目录：自测绝不写真实外锚
    MERGED_ANCHOR = os.path.join(d, "anchor", "integrity_anchor.json")

    def seed(n=6):
        # 三份都要清：台账、台账锚、合并锚。少清一份，新加的「首次建档」门槛
        # 就会把这次 seed 判成「锚里还有旧记录」而拒写。
        for p in (ledger, anchor, MERGED_ANCHOR):
            if os.path.isfile(p):
                os.remove(p)
        for i in range(1, n + 1):
            append(ledger, {"run_id": "R%d" % i, "note": "第%d条" % i}, anchor,
                   at="2026-12-11 22:00:0%d" % (i % 10))
        return load(ledger).get("entries") or []

    # 1 正常追加 6 条，链条自洽、外锚一致
    es = seed()
    rc, why = verify(ledger, anchor)
    chk("追加 6 条后核查", (rc, len(es), len({e["hash"] for e in es})), (RC_OK, 6, 6))

    # 2 改中间一条的内容
    es = seed()
    es[2]["note"] = "被改过"
    save(ledger, {"spec": SPEC, "entries": es})
    chk("改中间第 3 条 → 验不过", verify(ledger, anchor)[0], RC_BROKEN)

    # 3 删中间一条
    es = seed()
    del es[2]
    save(ledger, {"spec": SPEC, "entries": es})
    chk("删中间第 3 条 → 验不过", verify(ledger, anchor)[0], RC_BROKEN)

    # 4 改最后一条并重算 hash：文件内部自洽了，只有外锚能抓
    es = seed()
    last = es[-1]
    body = _body_of(last)
    body["note"] = "连最后一条一起改"
    last2 = {"prev": last["prev"], "alg": ALG}
    last2.update(body)
    last2["hash"] = h_v2(last2["prev"], body)
    es[-1] = last2
    save(ledger, {"spec": SPEC, "entries": es})
    chk("改最后一条并重算 hash（内部自洽）→ 外锚抓", verify(ledger, anchor)[0], RC_ANCHOR)

    # 5 改外锚里的链头
    seed()
    anc = load_anchor(anchor)
    k = anchor_key(ledger)
    anc["ledgers"][k]["head"] = "f" * 64
    save_anchor(anchor, anc)
    chk("改外锚链头 → 验不过", verify(ledger, anchor)[0], RC_ANCHOR)

    # 6 上一条被改过时，append 拒写（退出码 5 那条路）
    es = seed()
    es[1]["note"] = "偷偷改"
    save(ledger, {"spec": SPEC, "entries": es})
    h, st, _why = append(ledger, {"run_id": "R7"}, anchor)
    chk("链条已断时 append 拒写", (h, st), (None, "BROKEN"))

    # 7 合并外锚：追加一条后链头/条数跟着走，generation 递增
    seed()
    with open(MERGED_ANCHOR, "r", encoding="utf-8") as f:
        g1 = int(json.load(f).get("generation") or 0)
    append(ledger, {"run_id": "R9"}, anchor)
    with open(MERGED_ANCHOR, "r", encoding="utf-8") as f:
        d2 = json.load(f)
    rec = (d2.get("ledgers") or {}).get(anchor_key(ledger)) or {}
    ent = load(ledger)["entries"]
    chk("合并外锚跟着台账走（链头+条数+generation+1）",
        (rec.get("head"), rec.get("length"), int(d2.get("generation") or 0) - g1),
        (head_of(ent), len(ent), 1))

    # 8 坏外锚必须抛，不许当空锚（P0）
    bad_anchor = os.path.join(d, "bad_anchor.json")
    with open(bad_anchor, "w", encoding="utf-8") as f:
        f.write("{这不是 json")
    try:
        load_anchor(bad_anchor)
        chk("坏外锚必须抛", "没抛", "抛")
    except LedgerError as e:
        chk("坏外锚必须抛", (e.state, bool(e.path)), ("ANCHOR_INVALID", True))

    # 9 坏台账必须抛，不许当空账（P0）
    bad_ledger = os.path.join(d, "bad_ledger.json")
    with open(bad_ledger, "w", encoding="utf-8") as f:
        f.write('{"entries": [坏掉了')
    try:
        load(bad_ledger)
        chk("坏台账必须抛", "没抛", "抛")
    except LedgerError as e:
        chk("坏台账必须抛", e.state, "LEDGER_INVALID")

    # 10 台账非空、外锚被删 → 必须拒写，不许当成首次建档（P0）
    seed()
    os.remove(anchor)
    os.remove(MERGED_ANCHOR)
    h, st, _why = append(ledger, {"run_id": "R-sneak"}, anchor)
    chk("非空台账删外锚 → 拒写", (h, st), (None, "ANCHOR"))

    # 11 台账空、台账锚空，但合并锚还记着 → 必须拒写（P0）
    seed()
    os.remove(ledger)
    os.remove(anchor)
    h, st, _why = append(ledger, {"run_id": "R-sneak2"}, anchor)
    chk("合并锚还有旧记录 → 拒写", (h, st), (None, "ANCHOR"))

    MERGED_ANCHOR = keep_merged

    for line in results:
        print(line)
    print("-" * 74)
    print("LEDGER_CHAIN_SELFTEST=%d/%d" % (ok, len(results)))
    print("SELFTEST_RESULT=%s" % ("PASS" if ok == len(results) else "FAIL"))
    return 0 if ok == len(results) else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="台账哈希链：唯一写入口 + 项目根之外的外锚")
    sub = ap.add_subparsers(dest="cmd")

    a1 = sub.add_parser("append", help="追加一条")
    a1.add_argument("--ledger", required=True)
    a1.add_argument("--entry", required=True, help="一条记录的 JSON 字符串")
    a1.add_argument("--anchor", default=None)

    a2 = sub.add_parser("verify", help="核查链条与外锚")
    a2.add_argument("--ledger", required=True)
    a2.add_argument("--anchor", default=None)

    sub.add_parser("selftest", help="自测 11 项")

    a = ap.parse_args(argv)
    if a.cmd == "selftest":
        return selftest()
    if a.cmd == "append":
        try:
            entry = json.loads(a.entry)
        except Exception as e:
            print("ENTRY_JSON_BAD=%s" % e)
            return 2
        if not isinstance(entry, dict):
            print("ENTRY_NOT_OBJECT=1")
            return 2
        try:
            h, st, why = append(a.ledger, entry, a.anchor)
        except LedgerError as e:
            print("APPEND=ANCHOR")
            print("WHY=%s" % e)
            return RC_ANCHOR
        print("APPEND=%s" % st)
        print("HASH=%s" % (h or ""))
        print("WHY=%s" % why)
        if st == "BROKEN":
            return RC_BROKEN
        if st == "ANCHOR":
            return RC_ANCHOR
        return RC_OK
    if a.cmd == "verify":
        try:
            rc, why = verify(a.ledger, a.anchor)
        except LedgerError as e:
            print("VERIFY=FAIL")
            print("WHY=%s" % e)
            return RC_ANCHOR
        print("VERIFY=%s" % ("PASS" if rc == RC_OK else "FAIL"))
        print("WHY=%s" % why)
        print("LEDGER=%s" % os.path.abspath(a.ledger))
        print("ANCHOR=%s" % (os.path.abspath(a.anchor) if a.anchor else "<没核外锚>"))
        return rc
    ap.print_help()
    return 2


if __name__ == "__main__":
    import _lib as L
    sys.exit(L.main_guard(main, "ledger_chain"))
