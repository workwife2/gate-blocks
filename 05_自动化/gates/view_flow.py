# -*- coding: utf-8 -*-
"""把最近几次串联运行画成一张能双击打开的单文件图。零依赖、零服务、零端口。

三个刻意设计，都是为了"不启服务器也能实时"：
1. 数据内联进 html。浏览器读不了本地 json（file:// 被 CORS 挡），所以必须内联。
2. 多个版本内联。页面上的「← 上一次」是纯前端切换，不需要后端给你翻页。
3. 数据自己报新鲜度。页面顶部一直显示「这份数据距今多久」，超过阈值标黄。
   —— 这一条比自动刷新更重要：一个看起来实时、其实停在三天前的页面，
      比一个明说自己过期的页面危险得多。

谁会让它变新（三层，从硬到软）：
  硬：stack.py run 结束时自动调一次本文件（代码里挂着，不靠人记）
       run.bat 图
  软：页面自己每 10 秒重载一次，重载读的是磁盘上最新的这份 html
       —— 所以只要有人重画过，页面就会跟上；没人重画，它就一直显示旧的那份，
          并且顶部的新鲜度条会变黄告诉你「没更新」。

数据只从 runs/<run_id>/stack_result.json 取，不读 _results/<GATE>_result.json：
后者每次运行覆盖，混着攻击样例的结果，直接读会张冠李戴。

2026-12-14 阶段13 改：只渲染该 run 的结构化固定字段（verdict / failed_conditions /
skipped_ids / conds / cond_card_sha256 / result_file）。缺字段的旧 run 画成斜纹「不可信」，
永远不给绿；同一次 run 里出现多个项目根，整次不拼成正常画面；skip 单独用蓝色「跳」，
不进通过计数。不读条件卡，不重算任何判据。
"""
import json
import os
import sys
import html

HERE = os.path.dirname(os.path.abspath(__file__))
RESULTS = os.path.join(HERE, "_results")
RUNS = os.path.join(RESULTS, "runs")

KEEP_RUNS = 10          # 页面里保留几次历史，供「返回上一步」
STALE_SECONDS = 600     # 超过这么久没重画，就说这份数据旧了
REFRESH_SECONDS = 10    # 页面自己重载的间隔

SPEC = "gate-stack/2"
VERSION = "2.0.0"
FIXED_FIELDS = ("failed_conditions", "skipped_ids", "conds", "cond_card_sha256")

VERDICT_STYLE = {
    "PASS":       ("放行",   "#2ea36b", "#e8f6ee"),
    "FAIL":       ("拦住",   "#d04a4a", "#fdeaea"),
    "NOT_SETUP":  ("没接入", "#c98a1c", "#fdf4e3"),
    "SKIPPED":    ("没跑",   "#8b939e", "#f2f3f5"),
    "UNRESULTED": ("没产出", "#7b61a8", "#f3effa"),
    "UNTRUSTED":  ("不可信", "#6b7280", "#eceef1"),
}


def list_runs(limit=KEEP_RUNS):
    """最近 limit 次运行，新的在前。只收有 stack_result.json 的目录。"""
    if not os.path.isdir(RUNS):
        return []
    ids = sorted(d for d in os.listdir(RUNS) if os.path.isdir(os.path.join(RUNS, d)))
    out = []
    for rid in reversed(ids):
        p = os.path.join(RUNS, rid, "stack_result.json")
        if not os.path.isfile(p):
            continue
        try:
            with open(p, "r", encoding="utf-8-sig") as f:
                run = json.load(f)
        except Exception as e:
            out.append({"run_id": rid, "at": "", "broken": "读不出来：%s" % e, "results": []})
            continue
        run["_path"] = os.path.relpath(p, HERE)
        out.append(run)
        if len(out) >= limit:
            break
    return out


PARTS_STYLE = {
    "PASS":    ("通过",     "#2ea36b", "#e8f6ee"),
    "FAIL":    ("失败",     "#d04a4a", "#fdeaea"),
    "HUMAN":   ("要人处理", "#c98a1c", "#fdf4e3"),
    "PARTIAL": ("部分完成", "#9aa0a6", "#f2f3f5"),
}


def load_parts():
    """主巢上一次跑完留下的三件零件状态。没有就返回 None，页面据实说明。"""
    p = os.path.join(RESULTS, "hub", "parts.json")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return None


def parse_stdout(text):
    """旧格式 run 里只有闸门打印；只作历史展示，不参与任何判据。"""
    reasons, measured = [], {}
    for ln in (text or "").splitlines():
        if ln.startswith("REASON="):
            reasons.append(ln[7:])
        elif ln.startswith("MEASURED="):
            try:
                measured = json.loads(ln[9:])
            except Exception:
                measured = {"原始": ln[9:]}
    return reasons, measured


def _resolve_path(p):
    if not p:
        return ""
    return p if os.path.isabs(p) else os.path.join(HERE, p.replace("/", os.sep))


def run_roots(run):
    """同一次 run 里出现过的项目根。多于一个就不许拼成正常画面。"""
    seen = []
    for r in run.get("results", []):
        rt = str((r or {}).get("root") or "")
        if rt and rt not in seen:
            seen.append(rt)
    if not seen and run.get("root"):
        seen.append(str(run["root"]))
    return seen


def gate_untrusted(r):
    """这一门的固定字段本身可信吗？返回原因，空串表示可信。"""
    if not isinstance(r, dict) or not r:
        return ""
    missing = [k for k in FIXED_FIELDS if k not in r]
    if missing:
        return "旧格式，无固定契约字段（缺 %s）" % "、".join(missing)
    gap = r.get("contract_gap") or []
    if r.get("verdict") == "SKIPPED" and gap == ["NOT_RUN"]:
        return ""
    if gap:
        return "契约缺字段：%s" % "、".join(gap)
    if not r.get("contract_ok"):
        return "契约未通过"
    return ""


def result_file_trouble(r):
    """stack_result 引用的那份结果文件对不对得上？对不上就不能当正常画面。"""
    p = _resolve_path(str(r.get("result_file") or ""))
    if not p:
        return "没有指向结果文件，无法核对"
    if not os.path.isfile(p):
        return "结果文件不在了：%s" % r.get("result_file")
    try:
        with open(p, "r", encoding="utf-8-sig") as f:
            d = json.load(f)
    except Exception as e:
        return "结果文件读不出来：%s" % e
    if not isinstance(d, dict):
        return "结果文件不是 JSON 对象"
    if str(d.get("verdict") or "") != str(r.get("verdict") or ""):
        return "stack_result 说 %s，结果文件说 %s" % (r.get("verdict"), d.get("verdict"))
    m = d.get("measured") if isinstance(d.get("measured"), dict) else {}
    if str(m.get("cond_card_sha256") or "") != str(r.get("cond_card_sha256") or ""):
        return "条件卡哈希与结果文件不一致"
    return ""


def gate_html(b, r, why):
    """一扇门的整块。字段缺就画斜纹，绝不给绿。"""
    gid = b.get("id", "")
    verdict = str(r.get("verdict") or "SKIPPED")
    label, color, bg = VERDICT_STYLE.get(verdict, VERDICT_STYLE["UNTRUSTED"])
    striped = bool(why) or verdict in ("UNRESULTED", "UNTRUSTED")
    if why:
        label, color, bg = "不可信", "#6b7280", "#eceef1"

    p = []
    p.append('<details class="node" data-k="%s" data-trust="%s" style="border-left-color:%s">'
             % (html.escape(gid), "no" if striped else "yes", color))
    p.append('<summary><span class="gid">%s</span><span class="gname">%s</span>'
             '%s<span class="badge" style="background:%s;color:%s">%s</span></summary>'
             % (html.escape(gid), html.escape(b.get("name", "")),
                ('<span class="inline-warn">%s</span>' % html.escape(why)) if why else "",
                bg, color, label))
    p.append('<div class="body">')

    if why:
        p.append('<h4>为什么不可信</h4><div class="kv">%s</div>' % html.escape(why))
    if r.get("exit") is not None:
        p.append('<h4>退出码</h4><div class="kv">%s</div>' % html.escape(str(r.get("exit"))))
    if r:
        gap = r.get("contract_gap") or []
        c = "通过" if r.get("contract_ok") else ("不通过：%s" % "、".join(gap) if gap else "不通过")
        p.append('<h4>固定字段契约</h4><div class="kv">%s</div>' % html.escape(c))
        p.append('<h4>结果文件</h4><div class="kv">%s</div>'
                 % html.escape(str(r.get("result_file") or "（没有：这一门没产出结构化结果）")))
        p.append('<h4>检查时间</h4><div class="kv">%s</div>'
                 % html.escape(str(r.get("checked_at") or "（没有）")))

        fcs = r.get("failed_conditions") or []
        p.append("<h4>没满足的条件（%d 条）</h4>" % len(fcs))
        if fcs:
            p.append('<div class="chips">%s</div>' % "".join(
                '<span class="chip bad">%s</span>' % html.escape(str(x)) for x in fcs))
        else:
            p.append('<p class="none">没有。</p>')

        sks = r.get("skipped_ids") or []
        p.append("<h4>按规则跳过的条件（%d 条，不算通过）</h4>" % len(sks))
        if sks:
            p.append('<div class="chips">%s</div>' % "".join(
                '<span class="chip skip">跳 %s</span>' % html.escape(str(x)) for x in sks))
        else:
            p.append('<p class="none">没有。</p>')

        conds = r.get("conds") or []
        p.append("<h4>逐条实测（%d 条）</h4>" % len(conds))
        if conds:
            p.append('<table class="cond"><thead><tr><th>组</th><th>条件</th>'
                     '<th>判定</th><th>实测</th><th>期望</th></tr></thead><tbody>')
            for cnd in conds:
                ok = cnd.get("ok")
                mark = "通过" if ok is True else ("没过" if ok is False else (cnd.get("state") or "—"))
                cls = "ok" if ok is True else ("bad" if ok is False else "")
                p.append('<tr><td>%s</td><td>%s</td><td class="%s">%s</td><td>%s</td><td>%s</td></tr>'
                         % (html.escape(str(cnd.get("group") or "—")),
                            html.escape(str(cnd.get("id") or "")), cls, html.escape(str(mark)),
                            html.escape(str(cnd.get("actual"))),
                            html.escape(str(cnd.get("expect")))))
            p.append("</tbody></table>")
        else:
            p.append('<p class="none">这一门没有落下逐条实测。</p>')

        p.append('<h4>条件卡</h4><div class="kv">%s\n哈希 %s\n版本 %s</div>' % (
            html.escape(str(r.get("cond_card") or "（无）")),
            html.escape(str(r.get("cond_card_sha256") or "（无）")),
            html.escape(str(r.get("cond_card_version") or "（无）"))))

    reasons = r.get("reasons") or []
    if not reasons and r.get("stdout"):
        reasons, _old = parse_stdout(r.get("stdout"))
    if reasons:
        p.append("<h4>闸门自己的原话</h4><ul>")
        for rs in reasons:
            p.append("<li>%s</li>" % html.escape(str(rs)))
        p.append("</ul>")
    elif verdict == "SKIPPED":
        p.append('<h4>为什么没跑</h4><p class="none">'
                 '前面的闸门没通过，链停在那里，这一块根本没被调用。</p>')

    raw = r.get("raw_tail") or r.get("stdout") or ""
    if raw:
        p.append('<h4>原始输出尾部（仅供人看，不参与判据）</h4><pre class="raw">%s</pre>'
                 % html.escape(str(raw)[:1200]))

    p.append('<p class="why">这块要防什么：%s</p>' % html.escape(b.get("why", "")))
    p.append("</div></details>")
    return "".join(p)


def version_html(blocks, run, idx, total):
    """一个版本（一次运行）的整块内容。idx=0 是最新那次。

    只认 run 级固定字段：results[].verdict / failed_conditions / skipped_ids /
    conds / cond_card_sha256。缺字段的旧 run 一律画成「不可信」斜纹，绝不给绿。
    """
    by_gate = {r.get("gate"): (r or {}) for r in run.get("results", [])}
    phase_order = blocks.get("phase_order") or []
    phase_name = blocks.get("phase_name") or {}
    all_blocks = sorted(blocks.get("blocks") or [], key=lambda x: x.get("order", 0))

    groups = {}
    for b in all_blocks:
        groups.setdefault(b.get("phase"), []).append(b)

    roots = run_roots(run)
    legacy = any(k not in (by_gate.get(b["id"]) or {})
                 for b in all_blocks for k in FIXED_FIELDS[:1])
    rows = {}
    counts, pass_n, skip_n = {}, 0, 0
    for b in all_blocks:
        r = by_gate.get(b["id"]) or {}
        v = str(r.get("verdict") or "SKIPPED")
        why = gate_untrusted(r) if r else ("旧格式，无固定契约字段（这一门在旧记录里没有结果）"
                                           if legacy else "")
        if not why and r:
            why = result_file_trouble(r)
        if len(roots) > 1:
            why = why or "这一次 run 里出现 %d 个项目根，整次不可信" % len(roots)
        rows[b["id"]] = (r, why)
        counts[v] = counts.get(v, 0) + 1
        if v == "PASS" and not why:
            pass_n += 1
        if v == "SKIPPED":
            skip_n += 1

    stopped = run.get("stopped_at_first_failure")
    stop_at, stop_name = 0, ""
    for i, b in enumerate(all_blocks, 1):
        if str((rows[b["id"]][0] or {}).get("verdict") or "SKIPPED") != "PASS":
            stop_at, stop_name = i, b.get("name", "")
            break

    if run.get("broken"):
        head = "这一次的运行记录坏了：%s" % run["broken"]
    elif not run.get("results"):
        head = "这一次没有落下任何门结果。"
    elif pass_n == len(all_blocks) and not skip_n:
        head = "这一轮八块全部放行。"
    elif stopped and stop_at:
        head = "这一轮跑到第 %d 关「%s」就停了。" % (stop_at, stop_name)
    else:
        head = "这一轮跑完了，有被拦住的。"
    if legacy and not run.get("broken"):
        head = "这是旧格式的运行记录，八门只能当历史看。"

    summary = "、".join(
        "%d 块%s" % (counts[v], label)
        for v, label in (("PASS", "放行"), ("FAIL", "拦住"), ("NOT_SETUP", "没接入"),
                         ("SKIPPED", "没跑"), ("UNRESULTED", "没产出"),
                         ("UNTRUSTED", "不可信"))
        if counts.get(v))
    summary += "；通过计数 %d / %d（没跑不参与）" % (pass_n, len(all_blocks))

    p = []
    p.append('<h1>闸门流程</h1>')
    p.append('<p class="lead">%s 这一轮共 %d 块闸，%s。</p>' % (
        html.escape(head), len(all_blocks), html.escape(summary)))

    p.append('<div class="meta">')
    p.append("<span>run_id <b>%s</b></span>" % html.escape(str(run.get("run_id") or "-")))
    p.append("<span>项目根 <b>%s</b></span>" % html.escape(
        roots[0] if len(roots) == 1 else ("（%d 个根，不一致）" % len(roots) if roots else "（无）")))
    p.append("<span>时间 <b>%s</b></span>" % html.escape(str(run.get("at") or "-")))
    p.append("<span>格式 <b>%s</b></span>" % html.escape(str(run.get("spec") or "旧格式")))
    p.append("<span>编制 <b>%s 人</b></span>" % html.escape(str(run.get("people") or 1)))
    p.append("<span>遇错即停 <b>%s</b></span>" % ("是" if stopped else "否"))
    p.append("<span>第 <b>%d / %d</b> 次</span>" % (idx + 1, total))
    p.append("</div>")

    if legacy:
        p.append('<p class="legacy">旧格式，无固定契约字段：这次 run 的 stack_result 里没有 '
                 'failed_conditions / skipped_ids / conds / cond_card_sha256，'
                 '只能当历史看，八门一律标「不可信」，不给绿色。</p>')
    if len(roots) > 1:
        p.append('<p class="legacy">同一次 run 里出现了 %d 个项目根（%s），不拼成正常画面。</p>'
                 % (len(roots), html.escape("、".join(roots))))

    for ph in phase_order:
        items = groups.get(ph, [])
        if not items:
            continue
        p.append('<div class="phase"><p class="pname">%s</p>' % html.escape(phase_name.get(ph, ph)))
        for i, b in enumerate(items):
            r, why = rows[b["id"]]
            p.append(gate_html(b, r, why))

            if i < len(items) - 1:
                p.append('<div class="conn">↓</div>')
        p.append("</div>")

    p.append('<div class="runid">这一版的数据源：%s</div>' % html.escape(run.get("_path", "")))
    return "".join(p)


CSS = """
*{box-sizing:border-box}
body{margin:0;padding:0 20px 40px;background:#fbfbfc;color:#1d2129;
     font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;font-size:15px;line-height:1.6}
.wrap{max-width:1000px;margin:0 auto}
h1{font-size:22px;margin:0 0 6px;letter-spacing:.5px}
.lead{font-size:15px;color:#4e5969;margin:0 0 14px}
.meta{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:22px}
.meta span{background:#fff;border:1px solid #e5e6eb;border-radius:20px;padding:4px 12px;font-size:12.5px;color:#4e5969}
.meta b{color:#1d2129;font-weight:600}
.bar{position:sticky;top:0;z-index:9;background:#fbfbfc;padding:10px 0 12px;border-bottom:1px solid #eceef1;margin-bottom:18px;
     display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.bar button{font:inherit;font-size:13.5px;padding:6px 14px;border-radius:8px;border:1px solid #d9dde3;
     background:#fff;color:#1d2129;cursor:pointer}
.bar button:hover:not(:disabled){border-color:#86909c}
.bar button:disabled{opacity:.38;cursor:default}
.pos{font-size:13px;color:#86909c;font-family:ui-monospace,Consolas,monospace}
.fresh{margin-left:auto;font-size:12.5px;padding:5px 12px;border-radius:20px;border:1px solid}
.fresh.ok{color:#2ea36b;background:#e8f6ee;border-color:#bfe5d0}
.fresh.warn{color:#a8730f;background:#fdf4e3;border-color:#f0dcb4}
.fresh.old{color:#b23636;background:#fdeaea;border-color:#f3c9c9}
.auto{font-size:12.5px;color:#4e5969;display:flex;align-items:center;gap:6px;cursor:pointer;user-select:none}
.phase{margin-bottom:4px}
.pname{font-size:13px;color:#86909c;letter-spacing:1px;margin:0 0 10px;padding-left:2px}
.node{background:#fff;border-radius:12px;border-left:4px solid;padding:12px 16px;margin-bottom:10px;
      box-shadow:0 1px 3px rgba(0,0,0,.05);cursor:pointer}
.node summary{list-style:none;display:flex;align-items:center;gap:12px;cursor:pointer;outline:none}
.node summary::-webkit-details-marker{display:none}
.gid{font-family:ui-monospace,Consolas,monospace;font-size:12.5px;color:#86909c;min-width:92px}
.gname{font-weight:600;flex:1;font-size:15px}
.badge{font-size:12px;padding:3px 11px;border-radius:20px;font-weight:600;white-space:nowrap}
.body{padding:12px 0 2px;border-top:1px dashed #e5e6eb;margin-top:12px;font-size:13.5px;color:#4e5969}
.body h4{margin:10px 0 4px;font-size:12px;color:#86909c;letter-spacing:.5px;font-weight:600}
.body ul{margin:0;padding-left:18px}
.body li{margin-bottom:4px}
.kv{font-family:ui-monospace,Consolas,monospace;font-size:12.5px;background:#f7f8fa;border-radius:6px;
    padding:8px 10px;white-space:pre-wrap;word-break:break-all;color:#3d4757}
.why{color:#86909c;font-size:12.5px;margin-top:6px;font-style:normal}
.conn{text-align:center;color:#c9cdd4;font-size:15px;margin:-4px 0 6px;line-height:1}
.foot{background:#fff;border:1px solid #e5e6eb;border-radius:12px;padding:16px 18px;margin-top:24px;font-size:13.5px;color:#4e5969}
.foot b{color:#1d2129}
.foot ol{margin:8px 0 0;padding-left:20px}
.foot li{margin-bottom:6px}
.runid{color:#86909c;font-size:12px;margin-top:14px;text-align:center;font-family:ui-monospace,Consolas,monospace}
.ver.hide{display:none}
.node[data-trust="no"]{background:repeating-linear-gradient(135deg,#fff 0 9px,#f1f2f4 9px 18px)}
.node[data-trust="no"] .badge{border:1px solid #6b7280}
.inline-warn{font-size:12px;color:#5b6373;background:#eceef1;border-radius:20px;padding:2px 10px;margin-right:6px}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:2px 0 0}
.chip{font-family:ui-monospace,Consolas,monospace;font-size:12px;border-radius:6px;padding:2px 8px}
.chip.bad{color:#a32626;background:#fdeaea}
.chip.skip{color:#1c5fa8;background:#e8f0fb}
.none{color:#86909c;font-size:12.5px;margin:2px 0 0}
table.cond{width:100%;border-collapse:collapse;margin-top:2px;font-size:12.5px}
table.cond th{text-align:left;color:#86909c;font-weight:600;font-size:11.5px;padding:4px 6px;border-bottom:1px solid #eceef1}
table.cond td{padding:4px 6px;border-bottom:1px solid #f2f3f5;font-family:ui-monospace,Consolas,monospace;word-break:break-all}
table.cond td.ok{color:#2ea36b}
table.cond td.bad{color:#d04a4a}
pre.raw{font-family:ui-monospace,Consolas,monospace;font-size:11.5px;background:#f7f8fa;border-radius:6px;
    padding:8px 10px;white-space:pre-wrap;word-break:break-all;color:#5b6373;max-height:220px;overflow:auto;margin:0}
.legacy{margin:0 0 16px;padding:10px 14px;border:1px solid #d9dde3;border-left:4px solid #6b7280;
    background:repeating-linear-gradient(135deg,#fff 0 9px,#f4f5f7 9px 18px);border-radius:8px;font-size:13px;color:#3d4757}
.parts{background:#fff;border:1px solid #e5e6eb;border-radius:12px;padding:14px 18px;margin-bottom:20px}
.pt{font-size:13px;color:#86909c;letter-spacing:.5px;margin:0 0 10px}
.pt span{color:#c9cdd4}
.pgrid{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}
.pcard{border-left:3px solid #ccc;background:#fafbfc;border-radius:8px;padding:10px 12px}
.phd{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px}
.phd b{font-size:14px}
.phd span{font-size:11.5px;padding:2px 9px;border-radius:20px;font-weight:600;white-space:nowrap}
.pcard p{margin:0;font-size:12.5px;color:#4e5969;white-space:pre-wrap;word-break:break-all}
.pfoot{margin:12px 0 0;font-size:12.5px;color:#86909c;line-height:1.6}
.pfoot code{background:#f2f3f5;border-radius:4px;padding:1px 5px}
@media(max-width:720px){.pgrid{grid-template-columns:1fr}}
"""

JS = """
(function(){
  var RUNS = JSON.parse(document.getElementById('runs').textContent);
  var TOTAL = RUNS.length;
  var KEY_IDX = 'gf_idx', KEY_OPEN = 'gf_open', KEY_AUTO = 'gf_auto';
  var idx = parseInt(sessionStorage.getItem(KEY_IDX) || '0', 10);
  if (isNaN(idx) || idx < 0 || idx >= TOTAL) idx = 0;

  function vers(){ return document.querySelectorAll('.ver'); }

  function show(i){
    idx = i;
    vers().forEach(function(el, k){ el.classList.toggle('hide', k !== i); });
    document.getElementById('pos').textContent = '第 ' + (i+1) + ' / ' + TOTAL + ' 次';
    document.getElementById('prev').disabled = (i >= TOTAL - 1);
    document.getElementById('next').disabled = (i <= 0);
    sessionStorage.setItem(KEY_IDX, String(i));
    restoreOpen();
    paintFresh();
  }

  function curKey(){ return 'open_' + idx + '_'; }

  function restoreOpen(){
    var saved = (sessionStorage.getItem(KEY_OPEN) || '').split(',');
    var box = vers()[idx];
    if (!box) return;
    box.querySelectorAll('details.node').forEach(function(d){
      if (saved.indexOf(d.getAttribute('data-k')) >= 0) d.open = true;
    });
  }

  function saveOpen(){
    var box = vers()[idx];
    if (!box) return;
    var on = [];
    box.querySelectorAll('details.node').forEach(function(d){
      if (d.open) on.push(d.getAttribute('data-k'));
    });
    sessionStorage.setItem(KEY_OPEN, on.join(','));
  }

  function paintFresh(){
    var el = document.getElementById('fresh');
    var run = RUNS[idx] || {};
    var at = run.at || '';
    var ms = Date.parse(at.replace(' ', 'T'));
    if (isNaN(ms)) { el.className = 'fresh old'; el.textContent = '这份数据没有时间戳，不能判断新旧'; return; }
    var sec = Math.round((Date.now() - ms) / 1000);
    var txt;
    if (sec < 0) txt = '时间戳在未来，本机时间可能不对';
    else if (sec < 60) txt = '这份数据 ' + sec + ' 秒前生成';
    else if (sec < 3600) txt = '这份数据 ' + Math.round(sec/60) + ' 分钟前生成';
    else txt = '这份数据 ' + (sec/3600).toFixed(1) + ' 小时前生成';
    if (sec > 600) { el.className = 'fresh old'; txt += ' · 已经旧了，闸门可能没在跑'; }
    else if (sec > 120) { el.className = 'fresh warn'; txt += ' · 有点旧'; }
    else { el.className = 'fresh ok'; }
    el.textContent = txt;
  }

  document.getElementById('prev').onclick = function(){ saveOpen(); if (idx < TOTAL-1) show(idx+1); };
  document.getElementById('next').onclick = function(){ saveOpen(); if (idx > 0) show(idx-1); };
  document.getElementById('home').onclick = function(){ saveOpen(); show(0); };

  var autoBox = document.getElementById('auto');
  var auto = sessionStorage.getItem(KEY_AUTO) !== '0';
  autoBox.checked = auto;
  autoBox.onchange = function(){
    auto = autoBox.checked;
    sessionStorage.setItem(KEY_AUTO, auto ? '1' : '0');
  };

  setInterval(function(){
    if (!auto || document.hidden) return;
    saveOpen();
    location.reload();
  }, """ + str(REFRESH_SECONDS * 1000) + """);

  show(idx);
})();
"""


def render(blocks, runs):
    total = len(runs)
    p = []
    p.append("<!doctype html>\n<html lang=\"zh\"><head><meta charset=\"utf-8\">")
    p.append("<title>闸门流程</title>")
    p.append("<style>%s</style></head><body><div class=\"wrap\">" % CSS)

    p.append('<div class="bar">')
    p.append('<button id="prev" type="button">← 上一次</button>')
    p.append('<span class="pos" id="pos">第 1 / %d 次</span>' % total)
    p.append('<button id="next" type="button">下一次 →</button>')
    p.append('<button id="home" type="button">回到最新</button>')
    p.append('<label class="auto"><input type="checkbox" id="auto"> 自动更新（每 %d 秒）</label>' % REFRESH_SECONDS)
    p.append('<span class="fresh ok" id="fresh">计算中…</span>')
    p.append("</div>")

    parts = load_parts()
    if parts:
        p.append('<div class="parts"><p class="pt">主巢这一轮调度了三件零件<span>（%s）</span></p>'
                 '<div class="pgrid">' % html.escape(str(parts.get("at", ""))))
        for pt in parts.get("parts", []):
            label, color, bg = PARTS_STYLE.get(pt.get("state"), ("未知", "#9aa0a6", "#f2f3f5"))
            p.append('<div class="pcard" style="border-left-color:%s">'
                     '<div class="phd"><b>%s</b><span style="color:%s;background:%s">%s</span></div>'
                     '<p>%s</p></div>'
                     % (color, html.escape(pt.get("name", "")), color, bg, label,
                        html.escape(str(pt.get("detail", "")))))
        p.append('</div><p class="pfoot">主巢判定 <b>%s</b>，跑了 <b>%s</b> 轮。'
                 '这三件零件分工是：监察负责喊停、闸门编排负责干活、问题审查负责判原因——'
                 '判的人和改的人不是同一个，所以不会一起转圈。</p></div>'
                 % (html.escape(str(parts.get("verdict", ""))), html.escape(str(parts.get("rounds", "")))))
    else:
        p.append('<div class="parts"><p class="pt">还没跑过主巢</p>'
                 '<p class="pfoot">先跑一次 <code>python hub.py run --root &lt;项目根&gt;</code>，'
                 '这里才会出现三件零件的状态。</p></div>')

    for i, run in enumerate(runs):
        cls = "ver" if i == 0 else "ver hide"
        p.append('<div class="%s">%s</div>' % (cls, version_html(blocks, run, i, total)))

    p.append("""<div class="foot">
<b>怎么读这张图</b>
<ol>
<li>每块左边那条颜色就是它的状态：绿=放行、红=拦住、黄=没接入、灰=没跑、斜纹=不可信。</li>
<li>点开任意一块，能看到这一门自己落下的固定字段：没满足的条件、跳过的条件、逐条实测、条件卡哈希。</li>
<li>灰色那几块不是"通过"，是"根本没被调用"。蓝标签「跳」是规则允许跳过的条件，也不算通过。</li>
<li>旧格式的 run（没有固定契约字段）一律斜纹标「不可信」，就算当年写了 PASS 也不给绿。</li>
<li>右上角那个时间条最重要：它说这份数据是几分钟前生成的。超过 10 分钟会变黄变红——
    那说明闸门这段时间没跑，你看到的是旧的，别当成刚发生的。</li>
</ol>
</div>""")

    p.append("<script type=\"application/json\" id=\"runs\">%s</script>"
             % json.dumps(runs, ensure_ascii=False).replace("</", "<\\/"))
    p.append("<script>%s</script>" % JS)
    p.append("</div></body></html>")
    return "".join(p)


def selftest():
    """旧格式 run 的回归：必须渲染成「不可信」，不能崩、不能误绿。"""
    import tempfile
    with open(os.path.join(HERE, "blocks.json"), "r", encoding="utf-8-sig") as f:
        blocks = json.load(f)
    gids = [b["id"] for b in sorted(blocks.get("blocks") or [], key=lambda x: x.get("order", 0))]
    cases = []

    old = {"run_id": "ST_OLD", "at": "2026-12-01 10:00:00", "root": "R",
           "people": 1, "stopped_at_first_failure": False,
           "results": [{"gate": g, "verdict": "PASS", "exit": 0,
                        "stdout": "VERDICT=PASS\nREASON=旧格式"} for g in gids]}

    def case_old():
        doc = render(blocks, [old])
        return "PASS" if (doc.count('data-trust="no" style=') == len(gids)
                          and "旧格式，无固定契约字段" in doc
                          and "这一轮八块全部放行" not in doc) else "FAIL"

    def make_new(gid, verdict, sha="a" * 64):
        d = tempfile.mkdtemp(prefix="vf_")
        p = os.path.join(d, "%s_result.json" % gid)
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"verdict": verdict, "root": "R", "checked_at": "2026-12-14 17:00:00",
                       "failed_conditions": [], "skipped_ids": [],
                       "measured": {"conds": [{"id": "C1", "state": "judged", "ok": True,
                                               "actual": 1, "expect": 1}],
                                    "cond_card": "卡.md", "cond_card_sha256": sha,
                                    "cond_card_version": "1"}}, f)
        return p

    new = {"run_id": "ST_NEW", "at": "2026-12-14 17:00:00", "root": "R", "people": 1,
           "spec": "gate-stack/2", "stopped_at_first_failure": False, "results": []}
    for g in gids:
        p = make_new(g, "NOT_SETUP")
        new["results"].append({"gate": g, "verdict": "NOT_SETUP", "exit": 0, "root": "R",
                               "run_id": "ST_NEW", "checked_at": "2026-12-14 17:00:00",
                               "failed_conditions": [], "skipped_ids": ["C4"],
                               "conds": [{"group": "", "id": "C1", "state": "judged",
                                          "ok": None, "actual": 1, "expect": 1}],
                               "cond_card": "卡.md", "cond_card_sha256": "a" * 64,
                               "cond_card_version": "1", "reasons": ["没接入"],
                               "result_file": p.replace("\\", "/"), "raw_tail": "",
                               "contract_ok": True, "contract_gap": []})

    def case_new():
        doc = render(blocks, [new])
        return "PASS" if (doc.count('data-trust="yes" style=') == len(gids)
                          and "旧格式" not in doc.split("</h1>")[0]) else "FAIL"

    def case_skip_blue():
        run = json.loads(json.dumps(new))
        for r in run["results"]:
            r["verdict"] = "SKIPPED"
            r["contract_ok"] = False
            r["contract_gap"] = ["NOT_RUN"]
            r["result_file"] = ""
            r["cond_card_sha256"] = ""
            r["skipped_ids"] = []
        doc = render(blocks, [run])
        return "PASS" if ("chip skip" not in doc and "没跑" in doc
                          and "通过计数 0 / %d" % len(gids) in doc) else "FAIL"

    def case_root_mixed():
        run = json.loads(json.dumps(new))
        for i, r in enumerate(run["results"]):
            r["root"] = "R" if i % 2 == 0 else "R2"
        doc = render(blocks, [run])
        return "PASS" if (doc.count('data-trust="no" style=') >= len(gids)
                          and "不拼成正常画面" in doc) else "FAIL"

    def case_file_mismatch():
        run = json.loads(json.dumps(new))
        run["results"][0]["verdict"] = "FAIL"   # 与结果文件里的 NOT_SETUP 对不上
        doc = render(blocks, [run])
        return "PASS" if ("结果文件说 NOT_SETUP" in doc) else "FAIL"

    cases = [
        ("旧格式 run 全部标不可信，不给绿", case_old),
        ("新格式 run 字段齐全，正常出灯", case_new),
        ("全都没跑时通过计数为 0", case_skip_blue),
        ("同一次 run 两个项目根，整次不可信", case_root_mixed),
        ("结果文件与 stack_result 不一致，整车不可信", case_file_mismatch),
    ]
    ok = 0
    print("=" * 62)
    print("view_flow v%s 自测：只认 run 级固定字段" % VERSION)
    print("=" * 62)
    for name, fn in cases:
        try:
            v = fn()
        except Exception as e:
            v, name = "FAIL", "%s（崩了：%s）" % (name, e)
        ok += 1 if v == "PASS" else 0
        print("[%s] %s" % ("OK  " if v == "PASS" else "判错!", name))
    print("-" * 62)
    print("SELFTEST=%d/%d" % (ok, len(cases)))
    print("SELFTEST_RESULT=" + ("PASS" if ok == len(cases) else "FAIL"))
    return 0 if ok == len(cases) else 1


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "selftest":
        return selftest()
    blocks_path = os.path.join(HERE, "blocks.json")
    if not os.path.isfile(blocks_path):
        sys.exit("缺 blocks.json：%s" % blocks_path)
    with open(blocks_path, "r", encoding="utf-8-sig") as f:
        blocks = json.load(f)

    runs = list_runs()
    if not runs:
        sys.exit("找不到任何一次串联运行：%s 下没有 stack_result.json" % RUNS)

    doc = render(blocks, runs)
    out = os.path.join(HERE, "闸门流程.html")
    with open(out, "w", encoding="utf-8") as f:
        f.write(doc)

    print("版本数 = %d（最新 %s）" % (len(runs), runs[0].get("run_id", "")))
    print("输出   = %s" % out)
    print("字节   = %d" % len(doc.encode("utf-8")))
    stat = {}
    no_trust = []
    for r in runs[0].get("results", []):
        v = str(r.get("verdict") or "?")
        stat[v] = stat.get(v, 0) + 1
        if gate_untrusted(r) or result_file_trouble(r):
            no_trust.append(str(r.get("gate") or "?"))
    print("最新状态 = %s" % json.dumps(stat, ensure_ascii=False))
    print("契约不通过 = %s" % ("、".join(no_trust) if no_trust else "无"))
    print("项目根 = %s" % ("、".join(run_roots(runs[0])) or "（无）"))
    _p = load_parts()
    if _p:
        print("三件零件 = %s" % " / ".join("%s:%s" % (x.get("name"), x.get("state"))
                                       for x in _p.get("parts", [])))
    else:
        print("三件零件 = 还没跑过主巢")
    print("RENDER_OK=1")
    return 0


if __name__ == "__main__":
    import _lib as L
    sys.exit(L.main_guard(main, "view_flow"))
