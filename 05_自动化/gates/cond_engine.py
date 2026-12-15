# -*- coding: utf-8 -*-
"""cond_engine.py —— 条件求值器：卡里写区间，这里只负责"比"。

判据不再写在代码的 if 里，而是写在条件卡（*.cond.json）里。
代码只做三件事：读值、按区间比、按 compose 合成结论。

一条条件卡的样子：
  id        编号，稳定不变，结果里拿它说话
  name      人话名字
  measure   读哪个值（盘上事实）
  range     它必须落在哪个区间（人定的）
  on_fail   block=拦 / warn=只记 / off=关掉
  when      前提；前提不满足这条不适用（不算过也不算不过）
  evidence  证据落在哪个字段

卡里写不出来的一律不判 —— 这就是边界。
"""
import os
import re

import _lib as L

_MISSING = None
_MISS = "（读不到）"

_GIT_CACHE = {}


def _git_root(p):
    """p 所在的 git 仓库根；不在仓库里返回空串。同一条路径只问一次。"""
    if not p:
        return ""
    probe = p if os.path.isdir(p) else os.path.dirname(p)
    if not probe or not os.path.isdir(probe):
        return ""
    key = L.norm(probe)
    if key in _GIT_CACHE:
        return _GIT_CACHE[key]
    code, out = L.git(probe, "rev-parse", "--show-toplevel")
    lines = [x.strip() for x in (out or "").splitlines() if x.strip()]
    root = lines[-1] if (code == 0 and lines) else ""
    _GIT_CACHE[key] = root
    return root


def _per_item(spec, ctx, mode):
    """对一组路径逐项核，返回「不合格的那些」。这是「每一项都满足」的量化，不是控制流。"""
    items = _tmpl(spec.get("items"), ctx) or []
    if not isinstance(items, list):
        items = [items]
    base = _abs(ctx, _tmpl(spec.get("base"), ctx))
    only_within = bool(spec.get("only_within"))
    base_git = _git_root(base) if mode == "other_git" else ""
    out = []
    for t in items:
        t = str(t)
        full = t if os.path.isabs(t) else os.path.join(base, t)
        if mode == "outside":
            if not L.is_within(full, base):
                out.append(t)
            continue
        if only_within and not L.is_within(full, base):
            continue
        if not os.path.exists(full):
            if mode == "missing":
                out.append(t)
            continue
        if mode == "other_git":
            if not base_git:
                continue
            tg = _git_root(full)
            if tg and L.norm(tg) != L.norm(base_git):
                out.append("%s -> %s" % (t, tg))
    return out



class Ctx(object):
    """求值时能拿到的一切。全部来自盘上事实，不含任何推断。"""

    def __init__(self, permit, root, run_dir="", task="", permit_path="", run_id="", extra=None):
        self.permit = permit if isinstance(permit, dict) else {}
        self.root = root or ""
        self.run_dir = run_dir or ""
        self.task = task or ""
        self.permit_path = permit_path or ""
        self.run_id = run_id or ""
        self.extra = dict(extra or {})   # 闸门从盘上算出来的值，卡里用 {{extra.名字}} 引用
        self.inputs = {}          # 算过的文件哈希：{相对路径: 哈希}


def _abs(ctx, p):
    if not p:
        return ""
    return p if os.path.isabs(p) else os.path.join(ctx.root, p)


def _tmpl(v, ctx):
    """把 {{...}} 换成真值。不是模板就原样返回；list 逐项换。"""
    if isinstance(v, list):
        return [_tmpl(x, ctx) for x in v]
    if not isinstance(v, str):
        return v
    s = v.strip()
    if not (s.startswith("{{") and s.endswith("}}")):
        return v
    name = s[2:-2].strip()
    if name == "凭证文件":
        return ctx.permit_path
    if name.startswith("凭证."):
        return ctx.permit.get(name[3:])
    if name in ("--root", "root"):
        return ctx.root
    if name in ("--task",):
        return ctx.task
    if name in ("--run-dir",):
        return ctx.run_dir
    if name in ("本次 run_id", "run_id"):
        return ctx.run_id
    if name.startswith("extra."):
        return ctx.extra.get(name[6:])
    return v


def _rel(ctx, p):
    try:
        if ctx.root and L.is_within(p, ctx.root):
            return os.path.relpath(p, ctx.root)
    except Exception:
        # 只用来算相对路径（存 inputs 的键）；算不出来就退回绝对路径，
        # 判定结果不依赖它，所以这里可以吞
        pass
    return p or ""


def measure(spec, ctx):
    """按 measure 读一个值。读不到返回 None，不抛。"""
    spec = spec or {}
    kind = spec.get("kind")
    if kind == "object_keys":
        v = _tmpl(spec.get("src"), ctx)
        if isinstance(v, dict):
            data = v
        else:
            data, _ = L.read_json(str(v or ""))
            data = data or {}
        keys = list(data.keys())
        if spec.get("only_nonempty"):
            # 只留「值有内容」的键：空串 / None / False / 0 都算没填
            keys = [k for k in keys if data.get(k)]
        return keys
    if kind == "exists":
        p = _abs(ctx, _tmpl(spec.get("path"), ctx))
        return bool(p) and os.path.exists(p)
    if kind == "sha256_file":
        p = _abs(ctx, _tmpl(spec.get("path"), ctx))
        if not p or not os.path.isfile(p):
            return None
        try:
            h = L.sha256_file(p)
        except Exception:
            return None
        ctx.inputs[_rel(ctx, p)] = h
        return h
    if kind == "string":
        v = _tmpl(spec.get("src"), ctx)
        return "" if v is None else str(v)
    if kind == "abs_path":
        return _abs(ctx, _tmpl(spec.get("src"), ctx))
    if kind == "number":
        try:
            return float(_tmpl(spec.get("src"), ctx) or 0)
        except Exception:
            return None
    if kind == "file_count":
        base = _abs(ctx, _tmpl(spec.get("root"), ctx))
        name = _tmpl(spec.get("name"), ctx)
        if not base or not name or not os.path.isdir(base):
            return None
        base = os.path.abspath(base)
        max_depth = int(spec.get("max_depth", 3))
        skip = set(spec.get("skip_dirs") or [])
        n = 0
        for dirpath, dirnames, filenames in os.walk(base):
            depth = dirpath[len(base):].count(os.sep)
            if depth >= max_depth:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames if d not in skip]
            if name in filenames:
                n += 1
        return n
    if kind == "is_dir":
        p = _abs(ctx, _tmpl(spec.get("path"), ctx))
        return bool(p) and os.path.isdir(p)
    if kind == "within":
        p = _abs(ctx, _tmpl(spec.get("path"), ctx))
        b = _abs(ctx, _tmpl(spec.get("base"), ctx))
        return L.is_within(p, b)
    if kind == "forbidden_hit":
        p = _abs(ctx, _tmpl(spec.get("path"), ctx))
        if not p:
            return None
        s = p.replace("/", "\\").lower()
        for pat, why in L.FORBIDDEN:
            if re.search(pat, s):
                return why
        if re.match(r"^[a-z]:\\?$", s):
            return "盘符根目录"
        return ""
    if kind == "git_root":
        return _git_root(_abs(ctx, _tmpl(spec.get("path"), ctx)))
    if kind == "same_path":
        a = _abs(ctx, _tmpl(spec.get("a"), ctx))
        b = _abs(ctx, _tmpl(spec.get("b"), ctx))
        if not a or not b:
            return None
        return L.norm(a) == L.norm(b)
    if kind == "paths_outside":
        return _per_item(spec, ctx, "outside")
    if kind == "paths_missing":
        return _per_item(spec, ctx, "missing")
    if kind == "paths_other_git":
        return _per_item(spec, ctx, "other_git")
    raise ValueError("不认识的 measure.kind：%s" % kind)


def compare(actual, rng, ctx):
    """按 range 比一下。返回 True/False。"""
    rng = rng or {}
    kind = rng.get("kind")
    want = _tmpl(rng.get("value"), ctx)
    if kind == "contains_all":
        if not isinstance(actual, list):
            return False
        return all(x in actual for x in (want or []))
    if kind == "equals":
        if actual is None:
            return False
        return actual == want
    if kind == "in":
        return actual in (want or [])
    if kind == "not_prefix":
        s = "" if actual is None else str(actual)
        return not s.startswith(str(want if want is not None else ""))
    if kind == "nonempty":
        s = "" if actual is None else str(actual).strip()
        return bool(s) == bool(want)
    if kind == "under":
        if actual is None or not str(actual).strip():
            return False
        return L.is_within(str(actual), str(want or ""))
    if kind == "between":
        if actual is None:
            return False
        lo, hi = (want or [None, None])[0], (want or [None, None])[1]
        try:
            return float(lo) <= float(actual) <= float(hi)
        except Exception:
            return False
    if kind == "not_contains_any":
        s = ("" if actual is None else str(actual)).replace("/", "\\").lower()
        for m in (want or []):
            if str(m).lower() in s:
                return False
        return True
    if kind == "empty":
        if actual is None:
            return False
        if isinstance(actual, (list, tuple, set, dict)):
            return len(actual) == 0
        return str(actual).strip() == ""
    if kind == "gte":
        if actual is None:
            return False
        try:
            return float(actual) >= float(want)
        except Exception:
            return False
    raise ValueError("不认识的 range.kind：%s" % kind)


def when_ok(when, ctx):
    """前提。True=要判；False=前提不满足，这条不适用。"""
    if not when:
        return True
    kind = when.get("kind")
    if kind == "nonempty":
        v = _tmpl(when.get("src"), ctx)
        return bool(str(v if v is not None else "").strip())
    if kind == "exists":
        p = _abs(ctx, _tmpl(when.get("path"), ctx))
        return bool(p) and os.path.exists(p)
    if kind == "all":
        return all(when_ok(w, ctx) for w in (when.get("items") or []))
    if kind == "any":
        return any(when_ok(w, ctx) for w in (when.get("items") or []))
    if kind == "is_true":
        return _tmpl(when.get("src"), ctx) is True
    if kind == "is_dir":
        p = _abs(ctx, _tmpl(when.get("path"), ctx))
        return bool(p) and os.path.isdir(p)
    raise ValueError("不认识的 when.kind：%s" % kind)


def _fmt(v):
    if v is None:
        return _MISS
    if isinstance(v, bool):
        return "是" if v else "否"
    if isinstance(v, list):
        return "、".join(str(x) for x in v)
    return str(v)


def evaluate(card, ctx):
    """把卡上每一条都判一遍，返回逐条结果（不改任何东西）。"""
    rows = []
    for c in (card.get("conds") or []):
        rec = {
            "id": c.get("id", ""),
            "name": c.get("name", ""),
            "on_fail": c.get("on_fail", "block"),
            "state": "ok",
            "ok": True,
            "actual": None,
            "expect": None,
            "err": "",
        }
        try:
            if not when_ok(c.get("when"), ctx):
                rec["state"] = "skip"
                rows.append(rec)
                continue
            actual = measure(c.get("measure"), ctx)
            ok = compare(actual, c.get("range"), ctx)
            rec["actual"] = actual
            rec["expect"] = _tmpl((c.get("range") or {}).get("value"), ctx)
            rec["ok"] = bool(ok)
            rec["state"] = "ok" if ok else "fail"
        except Exception as e:
            rec["state"] = "error"
            rec["ok"] = False
            rec["err"] = "%s: %s" % (type(e).__name__, e)
        rows.append(rec)
    return rows


def judge(card, rows):
    """按 compose 合成结论。返回 (过不过, 拦住的那些条)。

    只有 on_fail=block 的条参与合成；warn 只记；off 整条不参与；skip 不参与。
    """
    compose = card.get("compose") or {}
    mode = compose.get("mode", "all")
    live = [r for r in rows if r["on_fail"] == "block" and r["state"] != "skip"]
    if mode == "all":
        bad = [r for r in live if not r["ok"]]
        return (not bad), bad
    if mode == "any":
        good = [r for r in live if r["ok"]]
        return (bool(good) or not live), ([] if (good or not live) else live)
    if mode == "at_least":
        n = int(compose.get("n", 1))
        good = [r for r in live if r["ok"]]
        return (len(good) >= n), ([] if len(good) >= n else live)
    raise ValueError("不认识的 compose.mode：%s" % mode)


def row_reason(r):
    """一条没过，写成一句能对着盘核的话。"""
    if r.get("err"):
        return "第%s条「%s」求值出错：%s" % (r.get("id"), r.get("name"), r.get("err"))
    return "第%s条「%s」没过：实际 %s，要求 %s" % (
        r.get("id"), r.get("name"), _fmt(r.get("actual")), _fmt(r.get("expect")))


def warn_reasons(rows):
    """on_fail=warn 且没过 —— 只记，不拦。"""
    return [row_reason(r) for r in rows if r["on_fail"] == "warn" and r["state"] == "fail"]


def summary(rows):
    """给 measured 用的精简表：数能直接进 gate_result.json。"""
    return [{"id": r["id"], "state": r["state"], "ok": r["ok"],
             "actual": (r["actual"] if not isinstance(r["actual"], (bytes,)) else "<bytes>"),
             "expect": r["expect"]} for r in rows]
