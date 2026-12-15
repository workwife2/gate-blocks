# -*- coding: utf-8 -*-
"""g7_data.py —— 闸7 · 数据层真的学到了没有

为什么要有这一块：现有七块闸门管「在不在对的盘、按不按现行流程、提交真不真」，
没有一块管「这次跑完结局落定了没有、权重动了没有」。
于是出现最常见的那种假绿：配置全对、权限给全、包也打好了，
跑完之后 outcome 还是 unknown，权重一动不动，闸门却全 PASS。

专治：
  「记录通、强化断」——路由和读记录都通，落结局和加权重那一半断掉，
  表面上看系统在跑，实际上信息素一次都没学过。

判据（只认库里的字节，不认任何一句话）：
  1. 库文件不存在 / 打不开 / 没有 runs 表        → NOT_SETUP（还没跑过，不算违规）
  2. runs 有行，但 fed=1 的一条都没有            → FAIL（记录通、强化断）
  3. fed=1 有，但 edges 权重全部等于初始值        → FAIL（反馈写了，权重没动）
  4. fed=1 有，且至少一个权重偏离初始值          → PASS（真的学到了）
  5. 表结构缺 edges 或权重列                     → FAIL（旧库，学不了）

用法：
  python g7_data.py check --root <项目根> --target <库A> --target <库B>
  python g7_data.py selftest
"""
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib as L
import cond_engine as CE

GATE_ID = "G7_DATA"
VERSION = "1.2.1"

# 权重列可能叫这些名字，按顺序找第一个存在的
WEIGHT_COLS = ("weight", "pheromone", "score", "strength")
INIT_WEIGHT = 1.0
EPS = 1e-9


def _open_ro(p):
    uri = "file:" + str(p).replace("\\", "/") + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=10)


def _tables(con):
    cur = con.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
    return {r[0] for r in cur.fetchall()}


def _col_default(con, table, col, fallback=None):
    """从 schema 里取这一列的默认值当「初始权重」。

    2026-12-10 修：原先硬编码 1.0，而 edges.weight 的 DEFAULT 是 0.0，
    于是 edges 只要有一行就被算成「权重已偏离」—— 跑过一次就 PASS，假绿。
    """
    cur = con.cursor()
    cur.execute('PRAGMA table_info("%s")' % table)
    for r in cur.fetchall():
        if r[1] == col:
            d = r[4]
            if d is None:
                return fallback
            try:
                return float(str(d).strip("'\""))
            except ValueError:
                return fallback
    return fallback


def _cols(con, table):
    cur = con.cursor()
    cur.execute('PRAGMA table_info("%s")' % table)
    return [r[1] for r in cur.fetchall()]


def _trace(con, tabs, latest_id, run_count):
    """本次 run 的反馈痕迹。

    2026-12-10 加：只看「有行偏离初始值」会假绿 —— 上一轮把某行改过之后，
    这一轮什么都不做，权重仍然偏离初始值，闸门照样 PASS。
    所以必须能指到本次 run 头上：
      ① feedback_snapshots 里有 run_id=本次 的快照；或
      ② events 里有 run_id=本次、weight 非 0 的那一笔（节点级加权痕迹）。
    只有一次运行、快照又没记 run_id 的旧库，按「唯一归属」认，并在理由里说清是这么认的。
    """
    ev = {"by": "", "snapshots": 0, "events": 0, "events_weighted": 0,
          "nodes": [], "note": "", "sqlite_error": []}
    if "events" in tabs:
        cols = _cols(con, "events")
        if "run_id" in cols:
            sel = '"weight"' if "weight" in cols else "NULL"
            try:
                rows = con.execute(
                    "SELECT node_id, %s FROM events WHERE run_id = ?" % sel,
                    (latest_id,)).fetchall()
            except sqlite3.Error as e:
                rows = []
                ev["sqlite_error"].append("events 按本次 run 查失败：%s" % e)
            ev["events"] = len(rows)
            ev["events_weighted"] = len([r for r in rows
                                         if r[1] is not None and abs(float(r[1])) > EPS])
            ev["nodes"] = sorted({int(r[0]) for r in rows if r[0] is not None})
    if "feedback_snapshots" in tabs:
        cols = _cols(con, "feedback_snapshots")
        if "run_id" in cols:
            try:
                ev["snapshots"] = int(con.execute(
                    "SELECT COUNT(*) FROM feedback_snapshots WHERE run_id = ?",
                    (latest_id,)).fetchone()[0])
                if ev["snapshots"] == 0 and run_count == 1:
                    n = int(con.execute("SELECT COUNT(*) FROM feedback_snapshots").fetchone()[0])
                    if n > 0:
                        ev["snapshots"] = n
                        ev["note"] = "全库只有一次运行、快照没记 run_id，按唯一归属认"
            except sqlite3.Error as e:
                ev["sqlite_error"].append("feedback_snapshots 按本次 run 查失败：%s" % e)
    if ev["snapshots"] > 0:
        ev["by"] = "feedback_snapshots"
    elif ev["events_weighted"] > 0:
        ev["by"] = "events.weight"
    return ev


def inspect_db(p):
    """读一个库，返回 (状态, 明细)。状态: NOT_SETUP / FAIL / PASS。"""
    if not os.path.isfile(p):
        return L.NOT_SETUP, {"db": p, "why": "库文件不存在"}

    try:
        con = _open_ro(p)
    except Exception as e:
        return L.NOT_SETUP, {"db": p, "why": "打不开：%s" % str(e)[:80]}

    try:
        tabs = _tables(con)
        if "runs" not in tabs:
            return L.NOT_SETUP, {"db": p, "why": "没有 runs 表", "tables": sorted(tabs)}

        cur = con.cursor()
        cur.execute("SELECT COUNT(*) FROM runs")
        runs = cur.fetchone()[0]
        if runs == 0:
            return L.NOT_SETUP, {"db": p, "why": "runs 表是空的，还没跑过任务", "runs": 0}

        # outcome 分布（查不了要记下来：写空等于替它编一个结论）
        errs = []
        dist = {}
        try:
            cur.execute("SELECT COALESCE(outcome,'unknown'), COUNT(*) FROM runs GROUP BY 1")
            dist = {str(k): int(v) for k, v in cur.fetchall()}
        except sqlite3.Error as e:
            dist = {}
            errs.append("outcome 分布查不了：%s" % e)

        # fed 计数字段（不同版本叫法不一）
        fed_cols = [c for c in _cols(con, "runs") if c.lower() in ("fed", "feedback_applied")]
        fed, fed_unknown = 0, ""
        if fed_cols:
            c0 = fed_cols[0]
            try:
                cur.execute('SELECT COUNT(*) FROM runs WHERE "%s" IN (1, "1", "true", "True")' % c0)
                fed = cur.fetchone()[0]
            except sqlite3.Error as e:
                # 查不出来是「不知道几条」，写成 0 就变成
                # 「N 次运行、0 次反馈落地」这个假结论了。
                fed_unknown = "反馈条数算不出来（列 %s）：%s" % (c0, e)
                errs.append(fed_unknown)

        detail = {"db": p, "runs": runs, "fed": fed, "outcome_dist": dist}
        if errs:
            detail["sqlite_error"] = errs

        if not fed_cols:
            return L.FAIL, dict(detail, why="runs 表里没有 fed 字段，这套库无法证明反馈落过地")
        if fed_unknown:
            return L.FAIL, dict(detail, why="反馈条数算不出来，不当成 0：%s" % fed_unknown)
        if fed == 0:
            return L.FAIL, dict(detail, why="%d 次运行、0 次反馈落地：记录通、强化断" % runs)

        # 硬判据 A：最近一次运行的结局不能还是 unknown
        latest_id, latest_outcome = None, "unknown"
        try:
            cur.execute("SELECT id, COALESCE(outcome,'unknown') FROM runs ORDER BY id DESC LIMIT 1")
            row = cur.fetchone()
            if row:
                latest_id = int(row[0])
                latest_outcome = str(row[1] or "unknown").strip() or "unknown"
        except sqlite3.Error as e:
            latest_id = None
            errs.append("最近一次运行读不出来：%s" % e)
            detail["sqlite_error"] = errs
        detail["latest_run"] = {"id": latest_id, "outcome": latest_outcome}
        if latest_id is None:
            return L.FAIL, dict(detail, why="读不出最近一次运行（runs 表没有 id 列，或者读不了）")
        if latest_outcome.lower() in ("unknown", "none", "null", ""):
            return L.FAIL, dict(detail, why="最近一次运行(#%d)的结局还是 unknown：判定那一步没落地，"
                                "权重怎么动都说明不了这次学到了什么" % latest_id)

        # 权重有没有真的动过：edges.weight（默认 0.0）与 nodes.pheromone（插入给 1.0）
        # 各自按自己那一列的 schema 默认值当初始值，任一表有行偏离就算学到。
        moved_any = 0
        seen_rows = 0
        per_table = {}
        for tab in ("edges", "nodes"):
            if tab not in tabs:
                continue
            cols = _cols(con, tab)
            wcol = next((c for c in WEIGHT_COLS if c in cols), None)
            if wcol is None:
                continue
            init = _col_default(con, tab, wcol, INIT_WEIGHT)
            try:
                cur.execute('SELECT COUNT(*), SUM(CASE WHEN ABS("%s" - ?) > ? THEN 1 ELSE 0 END) FROM "%s"'
                            % (wcol, tab), (init, EPS))
                tot, mv = cur.fetchone()
            except sqlite3.Error as e:
                # 查不了不等于「一行都没动」。以前这里直接 continue，
                # SQL 失败会被算成「权重移动 0 行」，结论正好反了。
                errs.append("%s 表权重查询失败：%s" % (tab, e))
                detail["sqlite_error"] = errs
                continue
            tot, mv = int(tot or 0), int(mv or 0)
            per_table[tab] = {"col": wcol, "init": init, "rows": tot, "moved": mv}
            seen_rows += tot
            moved_any += mv

        detail["weights"] = per_table
        detail["edges"] = per_table.get("edges", {}).get("rows", 0)
        detail["edges_moved"] = moved_any

        if not per_table:
            if errs:
                return L.FAIL, dict(detail, why="权重那一半算不出来，不能当成没动过：%s"
                                    % "；".join(errs[:3]))
            return L.FAIL, dict(detail, why="edges 和 nodes 两张表都找不到权重列（试过 %s）"
                                % ",".join(WEIGHT_COLS))
        if seen_rows == 0:
            return L.NOT_SETUP, dict(detail, why="权重表是空的，还没形成任何路径")
        if moved_any == 0:
            return L.FAIL, dict(detail, why="反馈落了 %d 条，但 %d 行权重全部停在各自初始值：加权重那一半没生效"
                                % (fed, seen_rows))
        # 硬判据 B：动了的那份权重，得能指到本次 run 头上
        tr = _trace(con, tabs, latest_id, runs)
        detail["trace"] = tr
        if tr.get("sqlite_error"):
            detail["sqlite_error"] = errs + tr["sqlite_error"]
            return L.FAIL, dict(detail, why="反馈痕迹查不出来，不能当成这次没学到：%s"
                                % "；".join(tr["sqlite_error"][:3]))
        if not tr["by"]:
            return L.FAIL, dict(detail, why="权重有 %d 行偏离初始值，但最近一次运行(#%d)没有任何反馈痕迹"
                                "（feedback_snapshots 里没有它的快照，events 里也没有它落的加权记录）："
                                "这只能说明「有人动过」，不能说明「这次学到了」"
                                % (moved_any, latest_id))
        return L.PASS, dict(detail, why="最近一次运行(#%d)结局=%s，反馈落地 %d 条，%d 行里 %d 行权重已偏离初始值，"
                            "且能追到本次 run（%s%s）"
                            % (latest_id, latest_outcome, fed, seen_rows, moved_any, tr["by"],
                               ("，" + tr["note"]) if tr["note"] else ""))
    finally:
        con.close()


def _legacy_check(a):
    targets = list(a.target or [])
    root = a.root

    if not targets:
        # 没给库就按项目根下的约定路径去找
        targets = []
        if root:
            for rel in (r"work\workspace.db", "pheromone.db"):
                p = os.path.join(root, rel)
                if os.path.isfile(p):
                    targets.append(p)
        if not targets:
            return L.NOT_SETUP, ["一个库都没给，项目根下也没找到 work\\workspace.db 或 pheromone.db"], {}, {}

    inputs = {}
    measured = {"dbs": {}}
    worst = L.PASS
    reasons = []
    # FAIL 比 NOT_SETUP 严重：有一个库是真坏，整体就坏
    rank = {L.PASS: 0, L.NOT_SETUP: 1, L.FAIL: 2}

    for p in targets:
        st, d = inspect_db(p)
        name = os.path.basename(p)
        h, hstate = L.sha256_file_optional(p)
        inputs[name] = h if hstate == "OK" else None
        measured.setdefault("input_states", {})[name] = hstate
        measured["dbs"][p] = d
        reasons.append("%s → %s：%s" % (os.path.basename(p), st, d.get("why", "")))
        if rank[st] > rank[worst]:
            worst = st

    return worst, reasons, inputs, measured


# ---------------------------------------------------------------- 按条件卡判
CARD_ENV = "G7_COND_CARD"
CARD_AUDIT_REL = os.path.join("00_流程状态", "AUDIT-A-20261213", "G7_DATA.cond.json")


def card_paths():
    here = os.path.dirname(os.path.abspath(__file__))
    up2 = os.path.dirname(os.path.dirname(here))
    out = []
    if os.environ.get(CARD_ENV):
        out.append(os.environ[CARD_ENV])
    out.append(os.path.join(up2, CARD_AUDIT_REL))
    return out


def load_cond_card():
    for cp in card_paths():
        if os.path.exists(cp):
            data, _err, sha = L.read_json_with_sha(cp)
            if data is not None and isinstance(data, dict) and data.get("conds"):
                data["_raw_sha256"] = sha
                return data, cp
    return None, ""


def _gather_db_facts(p):
    """读一个库，把所有数字取出来，不判。

    返回 (未接入原因, facts, tagged, measured)。
    未接入原因非空 = 这个库还没跑过（库不在/打不开/没有 runs 表/runs 空/权重表空），
    这五档在进卡前就返回，属于「输入尚未准备好」，不是条件不成立。
    """
    facts, tagged, measured = {}, [], {}

    def ns(why):
        return why, facts, tagged, measured

    if not os.path.isfile(p):
        return ns("库文件不存在")
    try:
        con = _open_ro(p)
    except Exception as e:
        return ns("打不开：%s" % str(e)[:80])

    try:
        tabs = _tables(con)
        measured["tables"] = sorted(tabs)
        if "runs" not in tabs:
            return ns("没有 runs 表")
        cur = con.cursor()
        cur.execute("SELECT COUNT(*) FROM runs")
        runs = int(cur.fetchone()[0])
        measured["runs"] = runs
        if runs == 0:
            return ns("runs 表是空的，还没跑过任务")

        errs = []
        dist = {}
        try:
            cur.execute("SELECT COALESCE(outcome,'unknown'), COUNT(*) FROM runs GROUP BY 1")
            dist = {str(k): int(v) for k, v in cur.fetchall()}
        except sqlite3.Error as e:
            errs.append("outcome 分布查不了：%s" % e)
        measured["outcome_dist"] = dist

        fed_cols = [c for c in _cols(con, "runs") if c.lower() in ("fed", "feedback_applied")]
        fed, fed_err = 0, ""
        if fed_cols:
            c0 = fed_cols[0]
            try:
                cur.execute('SELECT COUNT(*) FROM runs WHERE "%s" IN (1, "1", "true", "True")' % c0)
                fed = int(cur.fetchone()[0])
            except sqlite3.Error as e:
                # 查不出来是「不知道几条」，写成 0 就成了「N 次运行 0 次落地」这个假结论
                fed_err = "反馈条数算不出来（列 %s）：%s" % (c0, e)
                errs.append(fed_err)
        facts["有fed字段"] = "" if fed_cols else "runs 表里没有 fed 字段，这套库无法证明反馈落过地"
        facts["反馈算不出"] = fed_err
        facts["反馈条数"] = fed
        facts["反馈可用"] = bool(fed_cols) and not fed_err

        latest_id, latest_outcome, rd_err = None, "unknown", ""
        try:
            cur.execute("SELECT id, COALESCE(outcome,'unknown') FROM runs ORDER BY id DESC LIMIT 1")
            row = cur.fetchone()
            if row:
                latest_id = int(row[0])
                latest_outcome = str(row[1] or "unknown").strip() or "unknown"
            else:
                rd_err = "runs 表读不出任何一行"
        except sqlite3.Error as e:
            rd_err = "最近一次运行读不出来：%s" % e
            errs.append(rd_err)
        if latest_id is None and not rd_err:
            rd_err = "读不出最近一次运行（runs 表没有 id 列，或者读不了）"
        facts["读不出最近运行"] = rd_err
        facts["读得出最近运行"] = (latest_id is not None)
        if latest_id is None:
            facts["最近结局未定"] = ""
        else:
            facts["最近结局未定"] = ("" if latest_outcome.lower() not in ("unknown", "none", "null", "")
                                else ("最近一次运行(#%d)的结局还是 unknown：判定那一步没落地，"
                                      "权重怎么动都说明不了这次学到了什么" % latest_id))
        measured["latest_run"] = {"id": latest_id, "outcome": latest_outcome}

        moved_any, seen_rows, per_table = 0, 0, {}
        for tab in ("edges", "nodes"):
            if tab not in tabs:
                continue
            cols = _cols(con, tab)
            wcol = next((c for c in WEIGHT_COLS if c in cols), None)
            if wcol is None:
                continue
            init = _col_default(con, tab, wcol, INIT_WEIGHT)
            try:
                cur.execute('SELECT COUNT(*), SUM(CASE WHEN ABS("%s" - ?) > ? THEN 1 ELSE 0 END) FROM "%s"'
                            % (wcol, tab), (init, EPS))
                tot, mv = cur.fetchone()
            except sqlite3.Error as e:
                # 查不了不等于「一行都没动」，以前这里 continue 会把结论弄反
                errs.append("%s 表权重查询失败：%s" % (tab, e))
                continue
            tot, mv = int(tot or 0), int(mv or 0)
            per_table[tab] = {"col": wcol, "init": init, "rows": tot, "moved": mv}
            seen_rows += tot
            moved_any += mv

        measured["weights"] = per_table
        measured["edges"] = per_table.get("edges", {}).get("rows", 0)
        measured["edges_moved"] = moved_any

        if per_table:
            facts["没有权重列"] = ""
        elif errs:
            facts["没有权重列"] = "权重那一半算不出来，不能当成没动过：%s" % "；".join(errs[:3])
        else:
            facts["没有权重列"] = ("edges 和 nodes 两张表都找不到权重列（试过 %s）"
                                % ",".join(WEIGHT_COLS))
        facts["有权重列"] = bool(per_table)
        facts["权重行数"] = seen_rows
        facts["权重动过行数"] = moved_any
        facts["可以查痕迹"] = bool(per_table) and seen_rows > 0 and moved_any > 0

        if per_table and seen_rows == 0:
            return ns("权重表是空的，还没形成任何路径")

        tr = {}
        if facts["可以查痕迹"]:
            tr = _trace(con, tabs, latest_id, runs)
            measured["trace"] = tr
        terrs = tr.get("sqlite_error") or []
        facts["痕迹查不出"] = "；".join(terrs[:3]) if terrs else ""
        if not facts["可以查痕迹"] or terrs:
            facts["痕迹不在本次"] = ""
        elif not tr.get("by"):
            facts["痕迹不在本次"] = ("权重有 %d 行偏离初始值，但最近一次运行(#%s)没有任何反馈痕迹"
                                "（feedback_snapshots 里没有它的快照，events 里也没有它落的加权记录）："
                                "这只能说明「有人动过」，不能说明「这次学到了」"
                                % (moved_any, latest_id))
        else:
            facts["痕迹不在本次"] = ""

        if errs:
            measured["sqlite_error"] = errs
        return "", facts, tagged, measured
    finally:
        con.close()


def check(a):
    """v1.2.0 起按条件卡判：一个库判一次卡，九条判据全在卡里。"""
    targets = list(a.target or [])
    root = a.root

    if not targets:
        if root:
            for rel in (r"work\workspace.db", "pheromone.db"):
                p = os.path.join(root, rel)
                if os.path.isfile(p):
                    targets.append(p)
        if not targets:
            return L.NOT_SETUP, [
                "一个库都没给，项目根下也没找到 work\\workspace.db 或 pheromone.db"], {}, {}

    card, card_file = load_cond_card()
    if card is None:
        v, r, i, m = _legacy_check(a)
        return v, list(r) + [
            "条件卡没找到（找过：%s），这一轮退回写死的判据" % "；".join(card_paths())], i, m

    inputs = {}
    measured = {"dbs": {}, "conds": {}}
    worst = L.PASS
    reasons = []
    rank = {L.PASS: 0, L.NOT_SETUP: 1, L.FAIL: 2}

    for p in targets:
        name = os.path.basename(p)
        h, hstate = L.sha256_file_optional(p)
        inputs[name] = h if hstate == "OK" else None
        measured.setdefault("input_states", {})[name] = hstate

        ns_why, facts, tagged, m = _gather_db_facts(p)
        measured["dbs"][p] = m
        if ns_why:
            reasons.append("%s → %s：%s" % (name, L.NOT_SETUP, ns_why))
            if rank[L.NOT_SETUP] > rank[worst]:
                worst = L.NOT_SETUP
            continue

        ctx = CE.Ctx({}, root or "", extra=facts)
        rows = CE.evaluate(card, ctx)
        passed, bad = CE.judge(card, rows)
        bad_ids = set(r["id"] for r in bad)
        explained = set(cid for cid, _t in tagged)
        rs = [t for cid, t in tagged if cid in bad_ids]
        rs += [CE.row_reason(r) for r in bad if r["id"] not in explained]
        rs += CE.warn_reasons(rows)

        measured["conds"][name] = CE.summary(rows)
        measured["%s_failed" % name] = [r["id"] for r in bad]
        measured["%s_skipped" % name] = [r["id"] for r in rows if r["state"] == "skip"]

        if passed:
            reasons.append("%s → %s：最近一次运行(#%s)结局=%s，反馈落地 %s 条，"
                           "%s 行里 %s 行权重已偏离初始值，且能追到本次 run"
                           % (name, L.PASS, m.get("latest_run", {}).get("id"),
                              m.get("latest_run", {}).get("outcome"), facts.get("反馈条数"),
                              facts.get("权重行数"), facts.get("权重动过行数")))
        else:
            reasons.append("%s → %s：%s" % (name, L.FAIL, "；".join(rs) if rs else "（原因见 conds）"))
        st = L.PASS if passed else L.FAIL
        if rank[st] > rank[worst]:
            worst = st

    measured.update(L.cond_card_meta(card, card_file))
    return worst, reasons, inputs, measured


# ---------------------------------------------------------------- 自测
def _mk(path, sqls):
    con = sqlite3.connect(path)
    try:
        for s in sqls:
            con.execute(s)
        con.commit()
    finally:
        con.close()


def selftest():
    def _tmpdb(name, sqls):
        d = tempfile.mkdtemp(prefix="g7_")
        p = os.path.join(d, name)
        _mk(p, sqls)
        return p

    def case_missing():
        d = tempfile.mkdtemp(prefix="g7_")
        a = type("A", (), {"root": d, "target": [os.path.join(d, "nope.db")]})
        return check(a)[0]

    def case_empty():
        p = _tmpdb("e.db", [
            "CREATE TABLE runs(id INTEGER PRIMARY KEY, outcome TEXT, fed INTEGER)",
        ])
        return check(type("A", (), {"root": None, "target": [p]}))[0]

    def case_recorded_not_reinforced():
        """有运行记录、0 次反馈落地 → 这就是记录通、强化断"""
        p = _tmpdb("r.db", [
            "CREATE TABLE runs(id INTEGER PRIMARY KEY, outcome TEXT, fed INTEGER)",
            "CREATE TABLE edges(id INTEGER PRIMARY KEY, weight REAL)",
            "INSERT INTO runs(outcome,fed) VALUES('unknown',0),('unknown',0),('unknown',0)",
            "INSERT INTO edges(weight) VALUES(1.0),(1.0),(1.0)",
        ])
        return check(type("A", (), {"root": None, "target": [p]}))[0]

    def case_fed_but_weight_flat():
        """反馈写了、权重没动 → 加权重那一半没生效"""
        p = _tmpdb("f.db", [
            "CREATE TABLE runs(id INTEGER PRIMARY KEY, outcome TEXT, fed INTEGER)",
            "CREATE TABLE edges(id INTEGER PRIMARY KEY, weight REAL)",
            "INSERT INTO runs(outcome,fed) VALUES('success',1),('success',1)",
            "INSERT INTO edges(weight) VALUES(1.0),(1.0),(1.0)",
        ])
        return check(type("A", (), {"root": None, "target": [p]}))[0]

    def case_learned():
        """反馈落了、权重动了、且能追到本次 run → 学到"""
        p = _tmpdb("ok.db", [
            "CREATE TABLE runs(id INTEGER PRIMARY KEY, outcome TEXT, fed INTEGER)",
            "CREATE TABLE edges(id INTEGER PRIMARY KEY, weight REAL)",
            "CREATE TABLE events(id INTEGER PRIMARY KEY, run_id INTEGER, node_id INTEGER, "
            "kind TEXT, weight REAL DEFAULT 0.0)",
            "INSERT INTO runs(outcome,fed) VALUES('success',1),('failure',1)",
            "INSERT INTO edges(id,weight) VALUES(1,1.25),(2,0.8),(3,1.0)",
            "INSERT INTO events(run_id,node_id,kind,weight) VALUES(2,1,'feedback_applied',0.8)",
        ])
        return check(type("A", (), {"root": None, "target": [p]}))[0]

    def case_no_edges():
        p = _tmpdb("ne.db", [
            "CREATE TABLE runs(id INTEGER PRIMARY KEY, outcome TEXT, fed INTEGER)",
            "INSERT INTO runs(outcome,fed) VALUES('success',1)",
        ])
        return check(type("A", (), {"root": None, "target": [p]}))[0]

    def case_edges_at_default():
        """edges.weight 停在 schema 默认 0.0 → 不算学过（旧判据会误判 PASS）"""
        p = _tmpdb("ed.db", [
            "CREATE TABLE runs(id INTEGER PRIMARY KEY, outcome TEXT, fed INTEGER)",
            "CREATE TABLE edges(src INTEGER, dst INTEGER, weight REAL NOT NULL DEFAULT 0.0)",
            "CREATE TABLE nodes(id INTEGER PRIMARY KEY, pheromone REAL NOT NULL)",
            "INSERT INTO runs(outcome,fed) VALUES('success',1)",
            "INSERT INTO edges(src,dst,weight) VALUES(1,2,0.0),(2,3,0.0)",
            "INSERT INTO nodes(pheromone) VALUES(1.0)",
        ])
        return check(type("A", (), {"root": None, "target": [p]}))[0]

    def case_nodes_moved():
        """edges 停在 0.0、节点信息素涨了、且有本次 run 的痕迹 → 已学到"""
        p = _tmpdb("nm.db", [
            "CREATE TABLE runs(id INTEGER PRIMARY KEY, outcome TEXT, fed INTEGER)",
            "CREATE TABLE edges(src INTEGER, dst INTEGER, weight REAL NOT NULL DEFAULT 0.0)",
            "CREATE TABLE nodes(id INTEGER PRIMARY KEY, pheromone REAL NOT NULL)",
            "CREATE TABLE events(id INTEGER PRIMARY KEY, run_id INTEGER, node_id INTEGER, "
            "kind TEXT, weight REAL DEFAULT 0.0)",
            "INSERT INTO runs(outcome,fed) VALUES('success',1)",
            "INSERT INTO edges(src,dst,weight) VALUES(1,2,0.0)",
            "INSERT INTO nodes(id,pheromone) VALUES(1,1.0),(2,1.25)",
            "INSERT INTO events(run_id,node_id,kind,weight) VALUES(1,2,'feedback_applied',1.25)",
        ])
        return check(type("A", (), {"root": None, "target": [p]}))[0]

    def case_latest_unknown():
        """权重动了，但最近一次 run 结局还是 unknown → 不算学到"""
        p = _tmpdb("lu.db", [
            "CREATE TABLE runs(id INTEGER PRIMARY KEY, outcome TEXT, fed INTEGER)",
            "CREATE TABLE edges(id INTEGER PRIMARY KEY, weight REAL)",
            "CREATE TABLE events(id INTEGER PRIMARY KEY, run_id INTEGER, node_id INTEGER, "
            "kind TEXT, weight REAL DEFAULT 0.0)",
            "INSERT INTO runs(outcome,fed) VALUES('success',1),('unknown',1)",
            "INSERT INTO edges(id,weight) VALUES(1,1.4)",
            "INSERT INTO events(run_id,node_id,kind,weight) VALUES(2,1,'feedback_applied',1.4)",
        ])
        return check(type("A", (), {"root": None, "target": [p]}))[0]

    def case_untraceable():
        """权重偏离了，但快照是别的 run 的、events 里没有本次加权 → 不能算学到"""
        p = _tmpdb("ut.db", [
            "CREATE TABLE runs(id INTEGER PRIMARY KEY, outcome TEXT, fed INTEGER)",
            "CREATE TABLE edges(id INTEGER PRIMARY KEY, weight REAL)",
            "CREATE TABLE feedback_snapshots(run_id INTEGER, payload TEXT, created_at REAL)",
            "INSERT INTO runs(outcome,fed) VALUES('success',1),('success',1)",
            "INSERT INTO edges(id,weight) VALUES(1,1.4)",
            "INSERT INTO feedback_snapshots(run_id,payload) VALUES(1,'ok')",
        ])
        return check(type("A", (), {"root": None, "target": [p]}))[0]

    def case_snapshot_this_run():
        """快照就是本次 run 的、权重也动了 → 学到"""
        p = _tmpdb("sr.db", [
            "CREATE TABLE runs(id INTEGER PRIMARY KEY, outcome TEXT, fed INTEGER)",
            "CREATE TABLE edges(id INTEGER PRIMARY KEY, weight REAL)",
            "CREATE TABLE feedback_snapshots(run_id INTEGER, payload TEXT, created_at REAL)",
            "INSERT INTO runs(outcome,fed) VALUES('success',1),('success',1)",
            "INSERT INTO edges(id,weight) VALUES(1,0.6)",
            "INSERT INTO feedback_snapshots(run_id,payload) VALUES(2,'ok')",
        ])
        return check(type("A", (), {"root": None, "target": [p]}))[0]

    cases = [
        ("库不存在", L.NOT_SETUP, case_missing),
        ("edges 权重全停在 schema 默认 0.0（旧判据会误判）", L.FAIL, case_edges_at_default),
        ("edges 没动但 nodes 信息素涨了", L.PASS, case_nodes_moved),
        ("库空着没跑过", L.NOT_SETUP, case_empty),
        ("3 次运行 0 次反馈（记录通、强化断）", L.FAIL, case_recorded_not_reinforced),
        ("反馈落了但权重全平（加权重没生效）", L.FAIL, case_fed_but_weight_flat),
        ("反馈落了权重也动了", L.PASS, case_learned),
        ("没有 edges 表", L.FAIL, case_no_edges),
        ("最近一次 run 结局 unknown，权重动了也不算学到", L.FAIL, case_latest_unknown),
        ("权重偏离但本次 run 没有痕迹（快照是别的 run 的）", L.FAIL, case_untraceable),
        ("本次 run 有反馈快照、权重也动了", L.PASS, case_snapshot_this_run),
    ]
    return L.selftest_suite(GATE_ID, VERSION, cases)


if __name__ == "__main__":
    sys.exit(L.main_guard(
        lambda: L.main_gate(GATE_ID, VERSION, "数据层真的学到了没有", check, selftest),
        "g7_data"))
