# -*- coding: utf-8 -*-
"""anchor_store.py —— 合并外锚（清单哈希 + 台账链头，一份文件）

为什么合并
    以前是两份锚：integrity_anchor.json 只记清单哈希，ledger_anchor.json 只记链头。
    「清单没重签但台账被整份换掉」只能靠其中一份抓，「台账没动但清单被重签」
    又只能靠另一份抓，谁也不能一次核完。合并成一份以后，一次读取就能同时核
    清单哈希、受签文件数和各台账链头；generation 只增不减，倒退或不见就是被换过。

诚实边界
    Windows 单账号下，能改闸门的人也能改这份锚。这里做到的是「程序层校验 + 留痕」，
    不是物理隔离；独立执行账号 + 目录 ACL 本机未建立。
"""
import datetime as dt
import json
import os

SPEC = "workflow-anchor/2"
# 项目根之外：不在 gates 目录、交付区、草稿区、运行记录里
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
DEFAULT = os.path.join(os.environ.get("GATE_ANCHOR_DIR") or os.path.join(_ROOT, "_工作流外锚"),
                       "integrity_anchor.json")


class AnchorError(Exception):
    """外锚读不了或结构不对：带文件、状态、原因，不打裸栈。

    2026-12-12 修 P0：外锚是「链外唯一能抓整份替换」的那一层，
    读不出来或字段坏了就必须停，不能归零、不能当空锚。
    """

    def __init__(self, path, state, reason):
        self.path = path or ""
        self.state = state
        self.reason = reason
        super().__init__("状态=%s 文件=%s 原因=%s" % (state, self.path or "<未给>", reason))


def _now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def key_of(ledger_path):
    return os.path.normcase(os.path.abspath(ledger_path)).replace("\\", "/")


def empty():
    return {"spec": SPEC, "generation": 0, "at": "", "manifest_sha": "", "files": 0,
            # 2026-12-12：四项固定字段。台账链头除了按路径记在 ledgers 里，
            # 顶层必须另记一份"最近一次推进"的链头与条数 —— 只核内部哈希抓不到
            # "某一整份台账连最后一条一起换掉"，顶层这份就是拿来对它的。
            "ledger_head": "", "ledger_length": 0,
            "ledgers": {},
            "legacy_reseal": {},
            "note": "项目根之外；Windows 单账号仍可写，仅程序层"}


def load(path=None):
    """读合并锚。不存在给空锚；存在但读不了 / 结构不对就抛 AnchorError。

    原来结构不对会把 ledgers 静默改回 {} —— 等于「外锚里的记录全没了」，
    正是要堵的那条路。
    """
    p = path or DEFAULT
    if not os.path.exists(p):
        return empty()
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
    except OSError as e:
        raise AnchorError(p, "ANCHOR_UNREADABLE", "读取失败：%s" % e)
    except ValueError as e:
        raise AnchorError(p, "ANCHOR_INVALID", "JSON 解析失败：%s" % e)
    if not isinstance(d, dict):
        raise AnchorError(p, "ANCHOR_INVALID",
                          "外锚不是一个 json 对象，实为 %s" % type(d).__name__)
    if "ledgers" in d and not isinstance(d.get("ledgers"), dict):
        raise AnchorError(p, "ANCHOR_INVALID",
                          "ledgers 不是对象，实为 %s；不能当空锚" % type(d.get("ledgers")).__name__)
    if "legacy_reseal" in d and not isinstance(d.get("legacy_reseal"), dict):
        raise AnchorError(p, "ANCHOR_INVALID",
                          "legacy_reseal 不是对象，实为 %s"
                          % type(d.get("legacy_reseal")).__name__)
    d.setdefault("spec", SPEC)
    d.setdefault("generation", 0)
    d.setdefault("manifest_sha", "")
    d.setdefault("files", 0)
    d.setdefault("ledger_head", "")
    d.setdefault("ledger_length", 0)
    d.setdefault("ledgers", {})
    d.setdefault("legacy_reseal", {})
    return d


def _save(path, d):
    p = os.path.abspath(path)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def _bump(d, path=None):
    """generation 只增不减。读不出整数就抛 —— 归零重来等于「整份外锚被换过」看不出来。"""
    raw = d.get("generation", 0)
    try:
        g = int(raw)
    except (TypeError, ValueError):
        raise AnchorError(path, "ANCHOR_INVALID",
                          "generation 不是整数（%r）：不能归零重来，这份锚的世代数已经不可信"
                          % (raw,))
    if g < 0:
        raise AnchorError(path, "ANCHOR_INVALID", "generation 是负数（%r）" % (raw,))
    d["generation"] = g + 1
    d["at"] = _now()
    d["spec"] = SPEC
    return d["generation"]


def _check_step(p, d, ledger_path, n):
    """只读预检：这份台账推进到 n 条，外锚允许吗？返回 (ok, 原因)。

    条件就只有一条：旧记录在的话，条数必须正好 +1（一次只追加一条）。
    跳号意味着中间有记录没经过这里 —— 台帐被整份换过，或被别的写者插过。
    """
    old = (d.get("ledgers") or {}).get(key_of(ledger_path))
    if not isinstance(old, dict):
        return True, "外锚里还没有这份台账的记录（首次推进）"
    try:
        old_n = int(old.get("length", -1))
    except (TypeError, ValueError):
        return False, ("外锚里这份台账的旧条数不是整数（%r），判不了现在该推到第几条"
                       % (old.get("length"),))
    if old_n < 0:
        return False, ("外锚里这份台账的旧条数是负数（%r），这份记录已经不可信"
                       % (old.get("length"),))
    if n != old_n + 1:
        return False, ("条数要从 %d 推进到 %d，传入的是 %d —— 中间有记录没经过这里，"
                       "或这份台账被整份换过" % (old_n, old_n + 1, n))
    return True, "旧记录 %d 条，推进到 %d 条" % (old_n, n)


def check_step(ledger_path, length, path=None):
    """给调用方在写盘之前用：条数推进允不允许。读不了也抛。"""
    p = path or DEFAULT
    d = load(p)
    return _check_step(p, d, ledger_path, int(length))


def set_manifest(manifest_sha, files, path=None, extra=None):
    """清单被重签后登记新哈希。台账那一段原样保留，不覆盖。

    extra：签名时一并冻进锚的其它指纹（如各 run 的迁移凭证整份哈希）。
    """
    p = path or DEFAULT
    d = load(p)
    d["manifest_sha"] = manifest_sha or ""
    d["files"] = int(files or 0)
    if extra:
        d.update(extra)
    g = _bump(d, p)
    _save(p, d)
    return g


def set_ledger(ledger_path, head, length, path=None):
    """台账追加一条后推进链头。清单那一段原样保留。

    2026-12-12 修 P0：推进前先核这份台账的旧记录，不一致就抛 AnchorError。
    原来是无条件覆盖 —— 把台账整份换掉再顺手改锚，谁都看不出来。
    """
    p = path or DEFAULT
    d = load(p)
    n = int(length)
    ok, why = _check_step(p, d, ledger_path, n)
    if not ok:
        raise AnchorError(p, "ANCHOR", "拒改外锚：%s" % why)
    old = (d.get("ledgers") or {}).get(key_of(ledger_path))
    if isinstance(old, dict) and old.get("head") and head and old.get("head") == head:
        raise AnchorError(p, "ANCHOR",
                          "拒改外锚：新链头与旧链头相同（%s）—— 没有真正推进"
                          % str(head)[:16])
    d["ledgers"][key_of(ledger_path)] = {"head": head, "length": n}
    d["ledger_head"] = head or ""
    d["ledger_length"] = n
    g = _bump(d, p)
    _save(p, d)
    return g


def check(manifest_sha, ledgers, path=None):
    """一次核完：清单哈希 + 每份台账的链头与条数。返回 (ok, msgs)。

    ledgers: [(台账路径, 盘上链头, 盘上条数)]
    """
    p = path or DEFAULT
    msgs = []
    try:
        d = load(p)
    except AnchorError as e:
        return False, ["合并外锚读不了（%s）" % e]
    except Exception as e:
        return False, ["合并外锚读不了（%s）：%s" % (p, e)]
    if d.get("spec") != SPEC:
        msgs.append("外锚不是合并格式（spec=%r，要 %r）—— 只记了清单、没记台账链头"
                    % (d.get("spec"), SPEC))
    try:
        gen = int(d.get("generation") or 0)
    except Exception:
        gen = -1
    if gen < 1:
        msgs.append("外锚没有 generation（%r）：看不出它有没有被整份换过"
                    % (d.get("generation"),))
    if d.get("manifest_sha") != manifest_sha:
        msgs.append("外锚记的清单哈希 %s 与盘上清单 %s 对不上（清单可能被重签过）"
                    % (str(d.get("manifest_sha"))[:12], str(manifest_sha)[:12]))
    # 顶层链头：合并锚必须固定记着它，缺了或对不上盘上任何一份台账就是被单独换过
    top_h = d.get("ledger_head")
    try:
        top_n = int(d.get("ledger_length", -1))
    except Exception:
        top_n = -1
    if ledgers:
        if not top_h:
            msgs.append("合并外锚没有顶层 ledger_head（台账链头这一项没固定下来）")
        else:
            hit = [1 for _lp, _hd, _ln in ledgers
                   if _hd == top_h and int(_ln) == top_n]
            if not hit:
                msgs.append("外锚顶层链头 %s（%s 条）对不上盘上任何一份台账 —— 被单独换过"
                            % (str(top_h)[:12], top_n))
    got = d.get("ledgers") or {}
    for lp, head, length in ledgers:
        rec = got.get(key_of(lp))
        if not isinstance(rec, dict):
            if int(length) == 0:
                # 一份还没有任何条目的台账，本来就不该在锚里留记录；
                # 一旦写进过条目（盘上 length > 0）就必须有记录，缺了才判错。
                continue
            msgs.append("外锚里没有这份台账的记录：%s" % lp)
            continue
        if rec.get("head") != head:
            msgs.append("台账链头对不上（外锚 %s，盘上 %s）：%s"
                        % (str(rec.get("head"))[:12], str(head)[:12], lp))
        try:
            n = int(rec.get("length", -1))
        except Exception:
            n = -1
        if n != int(length):
            msgs.append("台账条数对不上（外锚 %s 条，盘上 %s 条）：%s" % (n, length, lp))
    return (not msgs), msgs


def reseal_pin(run_id, path=None):
    """外锚里登记的迁移凭证整份哈希（人工签名那一刻写进去的）。没有就返回空串。

    凭证是「交付后闸门代码被合法改过」的放行凭据。签名时把它的整份哈希签进外锚，
    以后凭证改一个字节，这一项就对不上 —— 凭证不能自己给自己续期。
    """
    try:
        d = load(path)
    except Exception:
        return ""
    one = (d.get("legacy_reseal") or {}).get(str(run_id))
    if not isinstance(one, dict):
        return ""
    return one.get("sha256") or ""
