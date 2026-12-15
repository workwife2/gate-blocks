# -*- coding: utf-8 -*-
"""workflow.py —— 唯一入口。所有交付只能从这道门出去。

为什么必须有这一个（2026-12-10）：
  闸门各自能跑，就等于各自能被绕过。绕过的方式很朴素：不跑闸门，
  直接把成品拷进最终交付目录。想让闸门有约束力，最终目录就不能交给执行方写。

两道关：
  一、顺序：preflight → start → handoff → submit → close。
      任何一段没 PASS，后面的料不生成，最终交付目录一个字节都不写。
  二、物理：执行方只写 staging（草稿区）；delivery（交付区）只由本控制器
      在四段全过之后写一次，写完立刻自核，并把清单哈希记进追加式台账
      （每条带前一条的哈希，改一条历史就断链）。

用法：
  python workflow.py run --root <项目根> --run-dir <运行目录> --task <任务卡>
        --target <被核对象> [--target ...] [--receipt ...] [--doc ...] [--repo ...]
        [--cards-manifest ...] [--staging <草稿目录>] [--force]
  python workflow.py verify --run-id <运行号>    核交付目录有没有被改过
  python workflow.py selftest
退出码：0 = 交付目录已生成且自核通过 / 1 = 某段没 PASS，没出交付目录
        2 = 试到上限锁死（要带理由解锁）/ 3 = 料没备齐 / 4 = 同一份答案重复提交被拒
        6 = 人按了停（不是失败）/ 7 = 断点不可信（证据核不过，旧结论一条不复用）
"""
import argparse
import datetime as dt
import glob
import hashlib
import json
import os
import shutil
import subprocess
import sys
sys.dont_write_bytecode = True

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib as L
import runner as R
import integrity as I
import task_types as TT
import ledger_chain as LC
import anchor_store as AS

# 版本仓在受签目录之外（05_自动化\verstore.py）：每次开跑前给闸门代码落一版基线，
# 改崩了能按时间戳退回。它不进 gates，所以不影响签名文件数与入口覆盖检查。
_PARENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PARENT not in sys.path:
    sys.path.insert(0, _PARENT)
try:
    import verstore as VS
    _VS_ERR = ""
except Exception as _e_vs:      # 版本仓缺了不能让主流程起不来
    VS = None
    _VS_ERR = str(_e_vs)[:160]

HERE = os.path.dirname(os.path.abspath(__file__))
_CODE_STORE = os.path.join(_PARENT, "code_versions")


def _snapshot_code(note=""):
    """开跑前给闸门代码落一版基线。落不成只打印，不拦主流程。"""
    if VS is None:
        print("CODE_VERSION=SKIP —— 版本仓没加载：%s" % _VS_ERR)
        return None
    try:
        names = sorted(n for n in os.listdir(HERE) if n.endswith(".py"))
        paths = [os.path.join(HERE, n) for n in names]
        v = VS.record(_CODE_STORE, "gates", paths,
                      note=note or "开跑前自动落一版")
        print("CODE_VERSION=%s —— %d 个文件已落基线" % (v, len(paths)))
        return v
    except Exception as e:
        print("CODE_VERSION=SKIP —— 落版失败：%s" % str(e)[:160])
        return None
WORKFLOW_VERSION = "1.0.0"
PHASES = ["start", "handoff", "submit", "close"]

DELIVERY_ROOT = os.path.join(L.DEFAULT_OUT, "delivery")
STAGING_ROOT = os.path.join(L.DEFAULT_OUT, "staging")
RUNS_ROOT = os.path.join(L.DEFAULT_OUT, "runs")
VERIFY_ROOT = os.path.join(L.DEFAULT_OUT, "verify")
LEDGER = os.path.join(L.DEFAULT_OUT, "workflow_ledger.json")
SUBLEDGER = os.path.join(L.DEFAULT_OUT, "workflow_submissions.json")
LINK_ROOT = os.path.join(L.DEFAULT_OUT, "workflow_link")
# 台账链头的锚点，放在项目根之外，和执行方的可写范围分开（与 integrity_anchor.json 并列）
LEDGER_ANCHOR = LC.DEFAULT_ANCHOR

# ---------------------------------------------------------------- 按停与断点
def _stop_file():
    """停牌位置：结果根目录（_results）里的 STOP 文件，自测重定向后也跟着隔离。"""
    return os.path.join(os.path.dirname(RUNS_ROOT) or L.DEFAULT_OUT, "STOP")


def _stop_requested():
    """停牌存在就算要停。内容当理由，没写也算。"""
    p = _stop_file()
    if not os.path.exists(p):
        return False, ""
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            return True, (f.read(300).strip() or "(没写理由)")
    except OSError:
        return True, "(牌子在，内容读不出来)"


def _state_path(base):
    return os.path.join(base, "state.json")


def _canon(d):
    """规范 JSON：算自查哈希用，字段顺序和空格都不许影响结果。"""
    return json.dumps(d, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _state_sha(payload):
    """断点自查哈希：把 state_sha256 摘掉再算，谁改了一个字都对不上。"""
    body = {k: v for k, v in (payload or {}).items() if k != "state_sha256"}
    return hashlib.sha256(_canon(body).encode("utf-8")).hexdigest()


def _state_save(base, rid, root, entries, status, stopped_at="", note="",
                binding=None):
    """断点落盘：先写 tmp 再换名，断电也不会留下半份 JSON。

    v2 起每条结论都必须带证据（结果文件相对路径 + SHA-256 + verdict + exit_code），
    顶层再记下这次跑绑死的东西（任务、卡、凭证、代码哈希、必过闸）。
    恢复时逐条核账，不再只信「verdict 写着 PASS」。
    """
    payload = {"spec": "workflow_state/2", "run_id": rid, "root": root,
               "updated_at": L.now_str(), "status": status,
               "stopped_at": stopped_at, "note": note,
               "binding": binding or {}, "entries": entries}
    payload["state_sha256"] = _state_sha(payload)
    p = _state_path(base)
    tmp = p + ".tmp"
    try:
        os.makedirs(base, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)
    except OSError as e:
        print("STATE_WRITE_FAILED=%s" % e)
        return ""
    return p


def _state_load(base, rid, root):
    """断点只认同一个 run、同一个项目根，而且必须是 v2。

    返回 (doc, why, untrusted)。文件不在 / run 或根对不上 → 当成没有断点（退出 3）；
    格式是旧版、或自查哈希对不上 → untrusted（退出 7）：旧断点没有证据字段，
    缺字段就放行等于把字段删掉即绕过，所以一律不认。
    """
    p = _state_path(base)
    if not os.path.isfile(p):
        return None, "没有断点文件：%s" % p, False
    doc, err = L.read_json(p)
    if err:
        return None, "断点文件读不了：%s" % err, True
    if not isinstance(doc, dict):
        return None, "断点文件不是一个对象", True
    if doc.get("run_id") != rid:
        return None, "断点属于 run %s，不是这次的 %s" % (doc.get("run_id"), rid), False
    if os.path.abspath(doc.get("root") or "") != os.path.abspath(root or ""):
        return None, "断点的项目根和这次不一致：%s" % doc.get("root"), False
    if doc.get("spec") != "workflow_state/2":
        return None, ("断点格式是 %s，不是 workflow_state/2 —— 旧断点没有证据字段，一律不认"
                      % doc.get("spec")), True
    if doc.get("state_sha256") != _state_sha(doc):
        return None, "断点自查哈希对不上（文件被改过）", True
    return doc, "", False


def _permit_sha(permit_path):
    """开工凭证的哈希：盘上真有这个文件就算文件哈希，否则按文本算（红测传的是字面值）。"""
    if permit_path and os.path.isfile(permit_path):
        try:
            return L.sha256_file(permit_path)
        except L.LibError:
            return ""
    return L.sha256_text(permit_path or "")


def _binding_of(a, required, permit_path):
    """把这次跑绑死的东西折成一份：任务、类型、卡、凭证、代码哈希、必过闸。"""
    card = getattr(a, "cards_manifest", None) or ""
    card_p = card if (not card or os.path.isabs(card)) else os.path.join(
        getattr(a, "root", "") or "", card)
    card_sha = ""
    if card_p and os.path.isfile(card_p):
        try:
            card_sha = L.sha256_file(card_p)
        except L.LibError:
            card_sha = ""
    try:
        code_sha = _dict_sha(I.compute()[0])
    except Exception:
        code_sha = ""
    pp = permit_path if isinstance(permit_path, str) else ""
    return {"task": getattr(a, "task", "") or "",
            "task_type": getattr(a, "task_type", None),
            "touches_db": bool(getattr(a, "touches_db", False)),
            "card_path": card_p or "", "card_sha256": card_sha,
            "permit_path": pp, "permit_sha256": _permit_sha(pp),
            "code_hashes_sha256": code_sha,
            "required_gates": list(required or [])}


def _evidence(base, outdir, gate, r):
    """把这块闸的结果文件登记成可复核的证据：该闸输出目录里必须恰好一份结果文件。"""
    try:
        files = sorted(glob.glob(os.path.join(outdir, "*result*.json")))
    except OSError:
        files = []
    if len(files) != 1:
        return {"relpath": "", "sha256": "", "verdict": "", "exit_code": None,
                "problem": "结果文件应有且只有 1 份，实际 %d 份" % len(files)}
    p = files[0]
    try:
        h = L.sha256_file(p)
    except L.LibError:
        h = ""
    doc, _err = L.read_json(p)
    ok_doc = doc if isinstance(doc, dict) else {}
    return {"relpath": os.path.relpath(p, base).replace("\\", "/"),
            "sha256": h, "verdict": ok_doc.get("verdict"),
            "exit_code": ok_doc.get("exit_code")}


def _verify_entry(base, ph, g, e):
    """核一条已完成的闸到底有没有真凭据。返回问题列表，空 = 可信。"""
    r = e.get("result") or {}
    if r.get("verdict") == L.SKIP:
        return []
    ev = e.get("evidence")
    if not isinstance(ev, dict) or not ev:
        return ["%s::%s 没有证据字段（旧断点不可信）" % (ph, g)]
    bad = []
    rel = (ev.get("relpath") or "").replace("\\", "/")
    if not rel or rel.startswith("/") or ".." in rel.split("/"):
        return ["%s::%s 证据路径不合法：%r" % (ph, g, rel)]
    if ev.get("problem"):
        bad.append("%s::%s %s" % (ph, g, ev.get("problem")))
    parts = rel.split("/")
    if len(parts) < 3 or not parts[-2].endswith("_" + g):
        bad.append("%s::%s 证据不在该闸的输出目录里：%s" % (ph, g, rel))
    p = os.path.join(base, rel.replace("/", os.sep))
    if not L.is_within(p, base):
        bad.append("%s::%s 证据跑到 run 目录外面去了：%s" % (ph, g, rel))
        return bad
    if not os.path.isfile(p):
        bad.append("%s::%s 证据文件不在了：%s" % (ph, g, rel))
        return bad
    if os.path.islink(p):
        bad.append("%s::%s 证据是个链接，不是普通文件：%s" % (ph, g, rel))
        return bad
    try:
        now = L.sha256_file(p)
    except L.LibError as ex:
        bad.append("%s::%s 证据读不了（%s）" % (ph, g, getattr(ex, "state", ex)))
        return bad
    if now != (ev.get("sha256") or ""):
        bad.append("%s::%s 证据文件被改过（%s → %s）"
                   % (ph, g, (ev.get("sha256") or "")[:12], now[:12]))
    doc, err = L.read_json(p)
    if err or not isinstance(doc, dict):
        bad.append("%s::%s 证据文件读不出结论：%s" % (ph, g, err))
        return bad
    if doc.get("verdict") != L.PASS:
        bad.append("%s::%s 证据文件自己写的结论是 %s，不是 PASS"
                   % (ph, g, doc.get("verdict")))
    if doc.get("exit_code") not in (0,):
        bad.append("%s::%s 证据文件写的退出码是 %s，不是 0"
                   % (ph, g, doc.get("exit_code")))
    for k in ("verdict", "file_verdict"):
        if k in r and r.get(k) != doc.get("verdict"):
            bad.append("%s::%s 断点记的 %s=%s 和证据文件 %s 对不上"
                       % (ph, g, k, r.get(k), doc.get("verdict")))
            break
    if "exit_code" in r and r.get("exit_code") != doc.get("exit_code"):
        bad.append("%s::%s 断点记的 exit_code=%s 和证据文件 %s 对不上"
                   % (ph, g, r.get("exit_code"), doc.get("exit_code")))
    return bad


def _verify_resume(state, base, a, required):
    """恢复前统一核账：绑定没变、每条结论背后的证据都还在且自洽。"""
    bad = []
    b = state.get("binding") or {}
    if not b:
        return ["断点里没有绑定信息（旧格式，不可信）"]
    now = _binding_of(a, required, b.get("permit_path") or "")
    for k, label in (("task", "任务"), ("task_type", "任务类型"),
                     ("touches_db", "动不动库"), ("card_sha256", "任务卡内容"),
                     ("permit_sha256", "开工凭证"),
                     ("code_hashes_sha256", "闸门代码"),
                     ("required_gates", "必过闸清单")):
        if b.get(k) != now.get(k):
            bad.append("%s变了（断点记的：%s，现在：%s）" % (label, b.get(k), now.get(k)))
    for e in (state.get("entries") or []):
        key = e.get("key") or ""
        ph, _sep, g = key.partition("::")
        if not g:
            bad.append("断点条目 key 不成形：%r" % key)
            continue
        bad.extend(_verify_entry(base, ph, g, e))
    return bad


def _trim_resume_to_trusted_prefix(state, required):
    """断点裁剪：只保留第一条 FAIL/NOT_SETUP 之前的连续已完成前缀。

    按断点条目原始执行顺序扫：
      · PASS → 保留（证据/绑定仍由 _verify_resume 逐条核）
      · SKIP → 只有该门不属于 required 才算合法跳过，保留
      · 第一条 FAIL / NOT_SETUP / 其它非完成结论 → 重跑边界：本条及其后全部不沿用
        （后面就算写着 PASS 也不越过失败点沿用）
    必过闸被标成 SKIP、或 key 不成形 → bad 非空，整次按 UNTRUSTED 处理。
    返回 (trimmed_state, info)，不修改传进来的 state。
    """
    req = set(required or [])
    entries = state.get("entries") or []
    kept, bad, boundary, dropped = [], [], "", 0
    for i, e in enumerate(entries):
        key = (e or {}).get("key") or ""
        _ph, _sep, g = key.partition("::")
        if not g:
            bad.append("断点条目 key 不成形：%r" % key)
            break
        r = e.get("result") if isinstance(e.get("result"), dict) else {}
        v = (r or {}).get("verdict")
        if v == L.PASS:
            kept.append(e)
            continue
        if v == L.SKIP:
            if g in req:
                bad.append("%s 标成 SKIP，但它是必过闸，不算合法跳过" % key)
                break
            kept.append(e)
            continue
        boundary, dropped = key, len(entries) - i
        break
    info = {"kept": [e.get("key") for e in kept], "boundary": boundary,
            "dropped": dropped, "bad": bad}
    if bad:
        return None, info
    out = dict(state)
    out["entries"] = kept
    return out, info


RUN_GATE = R.run_one          # 自测里换成假的，不动真闸
CHECK_INTEGRITY = I.check     # 自测里换成放行，不动真签名
PERMIT_NAME = "start_permission.json"


# ---------------------------------------------------------------- 基础
def _sha(p):
    return L.sha256_file(p)


def _tree(root, skip=()):
    """目录里每个文件的相对路径 → 哈希。"""
    out = {}
    if not os.path.isdir(root):
        return out
    for base, _dirs, files in os.walk(root):
        for n in sorted(files):
            rel = os.path.relpath(os.path.join(base, n), root).replace("\\", "/")
            if rel in skip:
                continue
            out[rel] = _sha(os.path.join(base, n))
    return out


def _diff(want, now):
    """比较两份 {路径: 哈希}，返回人话描述。"""
    msgs = []
    for k in sorted(want):
        if k not in now:
            msgs.append("少了 %s" % k)
        elif want[k] != now[k]:
            msgs.append("被改了 %s（%s → %s）" % (k, want[k][:12], (now[k] or "")[:12]))
    for k in sorted(now):
        if k not in want:
            msgs.append("多出 %s" % k)
    return msgs


def _dict_sha(d):
    """把 {相对路径: 哈希} 折成一串，用来一句话证明「交付的就是验收那份」。"""
    h = hashlib.sha256()
    for k in sorted(d or {}):
        h.update(("%s %s\n" % (k, d[k])).encode("utf-8"))
    return h.hexdigest()


# ---------------------------------------------------------------- 提交指纹（同一份答案不许推第二遍）
SKIP_DIR = {".git", "__pycache__", "_results", "node_modules", ".venv",
            "logs", "work", "dist", "build"}
SKIP_EXT = {".pyc", ".log", ".db-wal", ".db-shm", ".tmp"}

# 运行目录里由 workflow / 适配器自己写的东西：每跑一次都会变，收进指纹等于永远判不出重复
RUN_ARTIFACT = {"NEXT_MUST_FIX.md", "fix_ticket.json", "pipeline_result.json",
                "workflow_result.json", "repair_report.json", "gate_result.json"}
RUN_ARTIFACT_PREFIX = ("repair_prompt_", "repair_agent_", "repair_report_")


def _is_run_artifact(name):
    if name in RUN_ARTIFACT:
        return True
    if name.startswith(RUN_ARTIFACT_PREFIX):
        return True
    return os.path.splitext(name)[1].lower() in SKIP_EXT


# 阶段产物比对时要剔掉的东西：这些是闸门每跑一次就重写的结果文件
# （结论、待修单、验签结论），拿它们当"不可变证据"等于让 verify 咬自己的尾巴，
# 交付后哪怕只补一个字段，下一次 verify 也会判成篡改。
# 真正的交付物在 delivery 里，由 man["files"] 逐字节严格比对，不在这里放水。
PIPELINE_RESULT_FILES = {"workflow_result.json", "verify_result.json", "fix_ticket.json",
                         "NEXT_MUST_FIX.md", "repair_report.json", "gate_result.json",
                         "pipeline_result.json"}


def _pipeline_view(d):
    """只看阶段产物里真正有内容的那些，剔掉闸门自己的结果文件。"""
    return {k: v for k, v in (d or {}).items()
            if os.path.basename(k) not in PIPELINE_RESULT_FILES}


# 指纹的覆盖上限：以前是「400 个文件 + 深度 3」，超了就静默截断 ——
# 项目根一旦超过 400 个文件、或第 4 层以下有改动，指纹根本看不见，
# 于是「补了材料」还被判成「和上次一模一样」（退出码 4）。这是真发生过的卡点。
# 现在深度不限，文件数上限放到 5 万；真撞上就在指纹里显式记 TRUNC 并在控制台喊出来。
FINGERPRINT_LIMIT = 50000


def _tree_files(root, lim=None):
    """目录下所有文件（全深度）。lim 只防无穷，撞上由上层显式标记，不静默砍。"""
    out = []
    cap = int(lim or FINGERPRINT_LIMIT)
    root = os.path.abspath(root)
    if not os.path.isdir(root):
        return out
    for base, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP_DIR]
        for n in sorted(files):
            if os.path.splitext(n)[1].lower() in SKIP_EXT:
                continue
            out.append(os.path.join(base, n))
            if len(out) >= cap:
                return out
    return out


def _tree_digest(root, rel_rd="", limit=None):
    """把整棵树的「相对路径 + 哈希」折成一串：返回 (摘要, 文件数, 是否撞上上限)。

    不在内存里留整张表，走一遍就折进去，文件再多也不顶内存。
    run_dir 之内 workflow 自己写的产物（待修单/阶段结果/报告）跳过 ——
    它们每跑一次都变，收进指纹等于每份答案都是「新的」。
    """
    cap = int(limit or FINGERPRINT_LIMIT)
    h = hashlib.sha256()
    cnt = 0
    root = os.path.abspath(root)
    if not os.path.isdir(root):
        return "", 0, False
    for base, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP_DIR]
        for n in sorted(files):
            if os.path.splitext(n)[1].lower() in SKIP_EXT:
                continue
            p = os.path.join(base, n)
            rel = os.path.relpath(p, root).replace("\\", "/")
            in_rd = bool(rel_rd) and (rel == rel_rd or rel.startswith(rel_rd + "/"))
            if in_rd and _is_run_artifact(n):
                continue
            h.update(("%s|%s\n" % (rel, _sha(p))).encode("utf-8"))
            cnt += 1
            if cnt >= cap:
                return h.hexdigest(), cnt, True
    return h.hexdigest(), cnt, False


def _item_of(p):
    p = os.path.abspath(p)
    if not os.path.exists(p):
        return "%s|MISSING" % p
    if os.path.isdir(p):
        fs = _tree_files(p)
        h = hashlib.sha256()
        for f in fs:
            h.update(("%s|%s\n" % (os.path.relpath(f, p), _sha(f))).encode("utf-8"))
        return "%s|DIR|%d|%s" % (p, len(fs), h.hexdigest())
    return "%s|%s" % (p, _sha(p))


def submission_fingerprint(a):
    """这一份答案是「改过了」还是「原样又推一遍」，全看这个指纹变不变。

    收进去的：被核对象、项目根文件树、材料路径与材料内容、任务类型、闸门代码。
    故意不收的：_results 里的运行产物、交付区、草稿区、运行目录里 workflow 自己写的
    待修单/结果/日志——那些每跑一次都会变，收进去就等于每份答案都是新的。

    2026-12-11 修正两处漏洞：
      a) 原来把整个运行目录排除。于是「把材料补进运行目录」盘上明明变了，指纹不变，
         重推立刻被 REJECT_DUPLICATE 挡住，补材料类修复没有出路。
         现在只排除运行产物（_is_run_artifact），人补进去的东西照算。
      b) 材料原来只收路径字符串。于是把回执内容真写了，指纹不变。
         现在 receipt / doc / cards_manifest 的内容也算进去。
    """
    items = []
    for t in (getattr(a, "target", None) or []):
        items.append("T:%s" % _item_of(t))
    root = getattr(a, "root", None)
    rd = getattr(a, "run_dir", None)
    rel_rd = ""
    if root and rd:
        try:
            rel_rd = os.path.relpath(os.path.abspath(rd),
                                     os.path.abspath(root)).replace("\\", "/")
        except Exception:
            rel_rd = ""
        if rel_rd.startswith(".."):
            rel_rd = ""
    if root and os.path.isdir(root):
        tree_sha, tree_n, truncated = _tree_digest(root, rel_rd)
        items.append("TREE:%s|%d|%s" % (rel_rd, tree_n, tree_sha))
        if truncated:
            items.append("TRUNC:1")
            print("FINGERPRINT_TRUNCATED=YES —— 项目根文件数撞上 %d 的上限，指纹只覆盖前一部分；"
                  "这条必须写进报告，不能当成都核过了。" % FINGERPRINT_LIMIT)
    for k in ("run_dir", "task", "receipt", "doc", "repo", "cards_manifest", "card_root"):
        items.append("M:%s|%r" % (k, getattr(a, k, None)))
    # 材料的内容也要收：只收路径的话，把回执内容写了不算改动
    for k in ("receipt", "doc", "cards_manifest"):
        p = getattr(a, k, None)
        if not p:
            continue
        pp = p if os.path.isabs(p) else os.path.join(root or "", p)
        items.append("C:%s|%s" % (k, _item_of(pp) if os.path.exists(pp) else "MISSING"))
    items.append("K:%s|%s" % (getattr(a, "task_type", None),
                              bool(getattr(a, "touches_db", False))))
    for n in sorted(os.listdir(HERE)):
        if n.endswith((".py", ".cmd")):
            items.append("G:%s|%s" % (n, _sha(os.path.join(HERE, n))))
    fp = hashlib.sha256("\n".join(sorted(items)).encode("utf-8")).hexdigest()
    return fp, items


class StateBroken(Exception):
    """状态文件读不了 / 被删 / 链断了 —— 停下来，不许当成「从没发生过」。

    fail-open 的代价：删一个 json 就能把「试了几次、锁没锁、哪些答案被拒过」全部清零，
    于是同一份答案可以无限重推、锁死也能绕过去。这一层必须 fail-closed。
    """


def _sub_load(strict=True):
    """读防重推台账。坏了、被删了、链断了都抛 StateBroken，不回退成空账。"""
    if not os.path.isfile(SUBLEDGER):
        try:
            rec = LC.anchor_rec(LEDGER_ANCHOR, SUBLEDGER)
        except Exception as e:
            msg = ("防重推台账不在了（%s），而且台账外锚读不出/已损坏（%s），"
                   "无法确认它是否有历史记录，不能当成从没提交过"
                   % (SUBLEDGER, e))
            if strict:
                raise StateBroken(msg)
            rec = None
            state = "ANCHOR_UNREADABLE"
            state_error = msg
        else:
            state = "ANCHOR_OK"
            state_error = ""
        if strict and rec is not None:
            raise StateBroken(
                "防重推台账不在了（%s），但台账外锚记着它曾有 %s 条记录（最近一次 %s）—— "
                "被删了就不能当成从没提交过。恢复这个文件，或由人确认后归档重建"
                % (SUBLEDGER, rec.get("count"), rec.get("at")))
        return {"spec": "workflow-submissions/1", "entries": [],
                "_read_state": state, "_read_error": state_error}
    d, err = L.read_json(SUBLEDGER)
    if not isinstance(d, dict) or not isinstance(d.get("entries"), list):
        raise StateBroken("防重推台账读不了（%s）：%s" % (SUBLEDGER, err or "entries 不是列表"))
    ok, why = LC.verify_chain(d["entries"])
    if not ok:
        raise StateBroken("防重推台账的哈希链断了：%s" % why)
    return d


def _sub_add(fp, root, run_id, verdict, note=""):
    """往防重推台账追加一条。走链式追加：带 prev/hash，并同步项目根之外的外锚。

    不用裸 append 的原因：_sub_load 会逐条核 verify_chain，
    一条没有 prev/hash 的记录写进去，下一次读就整份判成「链断了」，谁都跑不动。
    写不进去就抛 StateBroken —— 台账没记上等于「这次没提交过」，那正是要去堵的洞。
    """
    why_open = _open_account_guard(SUBLEDGER)
    if why_open:
        raise StateBroken(why_open)
    h, st, why = LC.append(SUBLEDGER,
                           {"fp": fp, "root": root, "run_id": run_id,
                            "verdict": verdict, "note": note,
                            "at": L.now_str()},
                           LEDGER_ANCHOR)
    if h is None:
        raise StateBroken("防重推台账写不进去（%s）：%s" % (SUBLEDGER, why))
    return h


def _sub_same(fp):
    """同一个指纹、上次没通过的提交。有就等于「同一份答案又推了一遍」。"""
    d = _sub_load()
    return [e for e in d.get("entries", [])
            if e.get("fp") == fp and e.get("verdict") != L.PASS]


# ---------------------------------------------------------------- link 文件（链式，跳不过去）
def _link_path(rid):
    return os.path.join(LINK_ROOT, rid, "workflow_link.json")


def _link_load(rid, base=None):
    """读 link 文件。缺了但运行目录已经跑过 → 停下，不许当成 NEW。

    首次跑 link 不存在是正常的；可如果这个 run_id 的运行目录里已经有阶段结果或待修单，
    说明链曾经存在，这时候读不到就是被人删了。当成 NEW 等于把「试了几次、锁没锁」清零。
    """
    p = _link_path(rid)
    if os.path.isfile(p):
        d, err = L.read_json(p)
        if not isinstance(d, dict):
            raise StateBroken("link 文件读不了（%s）：%s" % (p, err or "不是一个 json 对象"))
        d.setdefault("chain", [])
        d.setdefault("unlocks", [])
        return d
    if base and os.path.isdir(base):
        traces = [n for n in ("workflow_result.json", "fix_ticket.json",
                              "NEXT_MUST_FIX.md", "preflight.txt")
                  if os.path.isfile(os.path.join(base, n))]
        if traces:
            raise StateBroken(
                "link 文件不见了（%s），但这个 run_id 的运行目录里已经有 %s —— 状态被删了。"
                "当成新链会把「试了几次、锁没锁」全部清零" % (p, "、".join(traces)))
    return {"spec": "workflow-link/1", "run_id": rid, "attempts": 0,
            "max_attempts": 3, "state": "NEW", "chain": [], "unlocks": []}


def _link_save(rid, link):
    p = _link_path(rid)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(link, f, ensure_ascii=False, indent=2)
    return p


def _link_record(rid, link, entry):
    entry["n"] = len(link["chain"]) + 1
    entry["at"] = L.now_str()
    entry["prev"] = link["chain"][-1]["fp"] if link["chain"] else ""
    link["chain"].append(entry)
    _link_save(rid, link)
    return entry


# ---------------------------------------------------------------- 待修单
def build_ticket(results, root, note="", stopped=""):
    """把「不过」翻成一张照着就能改的单子。不通过不只是一句驳回。

    stopped：停在哪一阶段。results 为空（那一步根本没跑起来）时，
    单子不能是空的——执行体拿到空单就不知道该改什么，闭环在这一环断掉。
    """
    items = []
    for r in results:
        if r.get("verdict") in (L.PASS, L.SKIP):
            continue
        reasons = r.get("reasons") or []
        items.append({
            "gate": r.get("gate"),
            "verdict": r.get("verdict"),
            "kind": "SETUP" if r.get("verdict") == L.NOT_SETUP else "FIX",
            "why": reasons[:5],
            "改什么": ("这块闸还没接入或材料没备齐，先补料，不是改代码能解决的。"
                       if r.get("verdict") == L.NOT_SETUP else
                       "按 why 逐条改盘上的事实，改完再提交；只改措辞不算改。"),
            "什么证据才算过": "重跑同一块闸：gate_result.json 里 verdict=PASS "
                              "且 exit_code=0 且进程退出码 0",
        })
    if not items:
        items.append({
            "gate": stopped or "unknown",
            "verdict": L.NOT_SETUP,
            "kind": "SETUP",
            "why": [note or ("%s 这一阶段没跑起来，盘上没有任何闸门结果" % (stopped or "这一步"))],
            "改什么": "这一阶段根本没跑起来，先照 why 把料备齐或把环境修好；"
                      "这一步不是改代码能解决的。",
            "什么证据才算过": "重跑同一阶段：该阶段产出 gate_result.json，"
                              "verdict=PASS 且 exit_code=0 且进程退出码 0",
        })
    return {"spec": "fix-ticket/2", "at": L.now_str(), "root": root,
            "stopped_at": stopped, "open_count": len(items),
            "note": note, "items": items}


def _write_ticket(base, ticket):
    os.makedirs(base, exist_ok=True)
    p = os.path.join(base, "fix_ticket.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(ticket, f, ensure_ascii=False, indent=2)
    md = ["# 待修单（%s）" % ticket["at"], "",
          "ticket_id：`%s`　停在哪一步：`%s`"
          % (ticket.get("ticket_id", "（未编号）"), ticket.get("stopped_at", "")), "",
          "共 %d 项不过。**改完再提交；一个字不改再推会被直接拒，不跑闸门、不计次数。**"
          % ticket["open_count"], ""]
    if ticket.get("note"):
        md += ["停因：%s" % ticket["note"], ""]
    for i, it in enumerate(ticket["items"], 1):
        md.append("## %d. %s → %s" % (i, it["gate"], it["verdict"]))
        md.append("")
        md.append("- 改什么：" + it["改什么"])
        for w in it["why"]:
            md.append("- 为什么不过：" + str(w))
        md.append("- 什么算过：" + it["什么证据才算过"])
        md.append("")
    if not ticket["items"]:
        md.append("（这一步没有闸门结果，停因见上。）")
    mp = os.path.join(base, "NEXT_MUST_FIX.md")
    with open(mp, "w", encoding="utf-8") as f:
        f.write("\n".join(md))
    return p, mp


def _fail(rid, link, a, fp, base, results, stopped, note, max_attempts):
    """不通过就落在三样东西上：link 链、待修单、台账。执行方照着改。"""
    link["max_attempts"] = max_attempts
    link["attempts"] = int(link.get("attempts", 0)) + 1
    bad = [r for r in results if r.get("verdict") not in (L.PASS, L.SKIP)]
    ticket = build_ticket(results, a.root, note=note, stopped=stopped)
    _stamp = "".join(ch for ch in str(L.now_str()) if ch.isdigit())[:14]
    ticket["ticket_id"] = "%s-r%02d-%s" % (rid, int(link["attempts"]), _stamp)
    ticket["round"] = int(link["attempts"])
    _ticket_json, ticket_md = _write_ticket(base, ticket)
    _link_record(rid, link, {"fp": fp, "state": "NEEDS_FIX", "stopped_at": stopped,
                             "failed": [r.get("gate") for r in bad][:8],
                             "reasons": ((bad[0].get("reasons") or [])[:3] if bad else [note])})
    locked = link["attempts"] >= int(max_attempts or 3)
    link["state"] = "LOCKED" if locked else "NEEDS_FIX"
    _link_save(rid, link)
    _sub_add(fp, a.root, rid, L.FAIL, note)
    print("-" * 74)
    print("待修单 = %s" % ticket_md)
    print("尝试 = %d/%d" % (link["attempts"], max_attempts))
    if locked:
        print("LOCKED —— 这条链已经试了 %d 次都没过。" % link["attempts"])
        print("  要再来必须带理由解锁：python workflow.py unlock --run-id %s --why \"为什么这次能过\"" % rid)
        print("  理由会记进 link 文件，删不掉。")
    else:
        print("下一轮必须让至少一个被核对象真的变样，否则同指纹直接拒（退出码 4）。")
    return 2 if locked else 1


def unlock(rid, why):
    """锁死之后唯一的路：带理由解锁。理由进 link，删不掉。"""
    if not (why or "").strip():
        print("UNLOCK=FAIL —— 解锁必须写理由：--why \"为什么这次能过\"")
        return 3
    try:
        link = _link_load(rid, os.path.join(RUNS_ROOT, rid))
    except StateBroken as e:
        print("UNLOCK=FAIL —— %s" % e)
        return 3
    if link.get("state") != "LOCKED":
        print("UNLOCK=SKIP —— 这次没锁死（当前状态 %s），不用解锁" % link.get("state"))
        return 0
    link.setdefault("unlocks", []).append({"at": L.now_str(), "why": why,
                                           "from": link.get("state"),
                                           "attempts": link.get("attempts")})
    link["state"] = "NEEDS_FIX"
    link["attempts"] = 0
    p = _link_save(rid, link)
    print("UNLOCK=OK —— 已解锁，尝试次数归零，理由已留痕：%s" % why)
    print("LINK_FILE=%s" % p)
    return 0


def status(rid=None):
    """看这条链走过的每一步：同一份答案推过几次、每次错在哪。"""
    if not rid:
        if not os.path.isdir(LINK_ROOT):
            print("还没有任何提交记录")
            return 3
        names = sorted(n for n in os.listdir(LINK_ROOT)
                       if os.path.isdir(os.path.join(LINK_ROOT, n)))
        if not names:
            print("还没有任何提交记录")
            return 3
        for n in names[-12:]:
            try:
                link = _link_load(n)
            except StateBroken as e:
                print("%-24s FAIL %s" % (n, e))
                continue
            print("%-24s %-16s %s/%s" % (n, link.get("state"),
                                         link.get("attempts"), link.get("max_attempts")))
        print("LINK_ROOT=%s" % LINK_ROOT)
        return 0
    try:
        link = _link_load(rid, os.path.join(RUNS_ROOT, rid))
    except StateBroken as e:
        print("状态=FAIL —— %s" % e)
        return 3
    print("run_id=%s 状态=%s 尝试=%s/%s" % (rid, link.get("state"),
                                          link.get("attempts"), link.get("max_attempts")))
    for c in link.get("chain", []):
        print("  #%-2d %-18s fp=%-12s prev=%-12s %s"
              % (c.get("n"), c.get("state"), (c.get("fp") or "")[:12],
                 (c.get("prev") or "")[:12], "、".join(c.get("failed") or [])))
    for u in link.get("unlocks", []):
        print("  解锁 %s 理由=%s" % (u.get("at"), u.get("why")))
    print("LINK_FILE=%s" % _link_path(rid))
    return 0


# ---------------------------------------------------------------- 台账（追加式+哈希链）
def _ledger_snapshot(path):
    """一份台账现在的 (链头, 条数)；不在或读不了就给显式标记，不冒充成 0 条。"""
    if not os.path.isfile(path):
        return "<不存在>", 0
    d, _err = L.read_json(path)
    entries = d.get("entries") if isinstance(d, dict) else None
    if not isinstance(entries, list):
        return "<读不了>", 0
    return LC.head_of(entries), len(entries)


def _ledger_check_state(strict=True):
    """交付台账这一层 fail-closed：缺了、坏了、链断了、和外锚对不上，一律停下。

    2026-12-12 补的两处缝：
      · 文件不在就返回空账 —— 把台账删掉，历史上所有交付记录就"从没发生过"；
      · 只在写入时核链条 —— 读的时候链断了照样往下跑。
    """
    if not os.path.isfile(LEDGER):
        try:
            rec = LC.anchor_rec(LEDGER_ANCHOR, LEDGER)
        except Exception as e:
            msg = ("交付台账不在了（%s），而且台账外锚读不出/已损坏（%s），"
                   "无法确认它是否有历史记录，不能当成空账"
                   % (LEDGER, e))
            if strict:
                raise StateBroken(msg)
            rec = None
            state = "ANCHOR_UNREADABLE"
            state_error = msg
        else:
            state = "ANCHOR_OK"
            state_error = ""
        try:
            n = int((rec or {}).get("count", 0))
        except Exception as e:
            msg = ("交付台账不在了（%s），台账外锚记录的条数不可解析（%r）：%s"
                   % (LEDGER, (rec or {}).get("count"), e))
            if strict:
                raise StateBroken(msg)
            n = 0
            state = "ANCHOR_COUNT_INVALID"
            state_error = msg
        if rec is not None and n > 0:
            raise StateBroken(
                "交付台账不在了（%s），但台账外锚记着它曾有 %d 条记录（最近一次 %s）—— "
                "被删了不能当成空账" % (LEDGER, n, (rec or {}).get("at")))
        return {"spec": "workflow-ledger/1", "entries": [],
                "_read_state": state, "_read_error": state_error}
    d, err = L.read_json(LEDGER)
    if not isinstance(d, dict) or not isinstance(d.get("entries"), list):
        raise StateBroken("交付台账读不了（%s）：%s" % (LEDGER, err or "entries 不是列表"))
    ok, why = LC.verify_chain(d["entries"])
    if not ok:
        raise StateBroken("交付台账的哈希链断了：%s" % why)
    if os.path.isfile(LEDGER_ANCHOR):
        rc, aw = LC.verify(LEDGER, LEDGER_ANCHOR)
        if rc != 0:
            raise StateBroken("交付台账与外锚对不上：%s" % aw)
    return d


def _merged_anchor_ok():
    """一次核完：清单哈希 + 每份台账的链头与条数（合并外锚 anchor_store）。

    闸门代码逐文件哈希由 I.compute 核；这里补的是只有项目根之外的锚才能证明的两件：
    清单有没有被事后重签、台账有没有被整份换掉（连最后一条一起改、内部自洽也算）。
    """
    ledgers = [(p,) + _ledger_snapshot(p) for p in (LEDGER, SUBLEDGER)]
    return AS.check(I.manifest_sha(), ledgers, path=I.ANCHOR)


def _ledger_load():
    """读交付台账。缺 / 坏 / 链断一律抛 StateBroken，不回退成空账。"""
    return _ledger_check_state()


def _open_account_guard(ledger_path):
    """首次开账必须已有签名留下的清单哈希。

    2026-12-13 补：把台账和外锚一起删掉再重建，是「唯一性」最后没堵的口子——
    LC.append 一旦发现台账是空的，就当首次建档无条件接受（状态 BOOTSTRAP）。
    签名那一刻 set_manifest 会写下清单哈希；锚里没有它，说明这份外锚从没被签过名。
    已有记录的台账不走这道门，免得把正常追加也拦了。
    """
    try:
        entries = ((LC.load(ledger_path) or {}).get("entries") or []) \
            if os.path.isfile(ledger_path) else []
    except Exception:
        return ""      # 读不了交给 LC.append 按链断处理，这里不抢它的判据
    if entries:
        return ""
    try:
        a = AS.load(I.ANCHOR)
    except Exception as e:
        return "拒写台账：外锚读不了（%s）—— 判断不了这是不是首次开账" % type(e).__name__
    if not str(a.get("manifest_sha") or "").strip():
        return ("拒写台账：这次是首次开账，但外锚里没有签名留下的清单哈希"
                "（manifest_sha 为空）—— 把台账和外锚一起删掉再重建，这条路不通")
    return ""


def _ledger_add(entry):
    """交付台账。唯一写入口是 ledger_chain.append：写前先核上一条，写后推进外锚。

    写不进去（链断或外锚不符）就不写，返回 None，并且把原因打出来 ——
    宁可当场失败，也不留一份说不清来源的台账。
    """
    why_open = _open_account_guard(LEDGER)
    if why_open:
        print("!! " + why_open)
        return None
    h, st, why = LC.append(LEDGER, dict(entry), LEDGER_ANCHOR)
    if h is None:
        print("!! 交付台账写入被拒（%s）：%s" % (st, why))
        return None
    return h


def _ledger_find(run_id):
    data = _ledger_load()
    entries = data.get("entries") or []
    ok, why = LC.verify_chain(entries)
    if not ok:
        return None, False, why
    hit = None
    for e in entries:
        if e.get("run_id") == run_id:
            hit = e
    if hit is None:
        return None, False, "台账里没有这次交付的记录"
    # 顺带核外锚：整份台账连最后一条一起被换掉时，只有这里抓得住
    if os.path.isfile(LEDGER_ANCHOR):
        rc, aw = LC.verify(LEDGER, LEDGER_ANCHOR)
        if rc != 0:
            return None, False, aw
    return hit, True, ""


# ---------------------------------------------------------------- 子进程与字节码
def _child_env():
    """子进程必须继承"不产字节码"。漏一个入口，.pyc 就会冒出来把签名弄失效。"""
    e = dict(os.environ)
    e["PYTHONDONTWRITEBYTECODE"] = "1"
    e["PYTHONIOENCODING"] = "utf-8"
    return e


def _purge_pycache():
    """清掉闸门目录下已知的缓存。清不掉就报，不许带着未知字节码跑闸门。"""
    bad = []
    for dirpath, dirnames, filenames in os.walk(HERE):
        for d in list(dirnames):
            if d == "__pycache__":
                p = os.path.join(dirpath, d)
                try:
                    shutil.rmtree(p)
                except Exception as e:
                    bad.append("%s（%s）" % (p, e))
                dirnames.remove(d)
        for fn in filenames:
            if fn.lower().endswith((".pyc", ".pyo")):
                p = os.path.join(dirpath, fn)
                try:
                    os.remove(p)
                except Exception as e:
                    bad.append("%s（%s）" % (p, e))
    return (not bad), "；".join(bad[:5])


def _find_pyc():
    """闸门目录里还剩哪些字节码（跑完再查一遍，专抓偷偷产 pyc 的入口）。"""
    found = []
    for dirpath, _dn, filenames in os.walk(HERE):
        for fn in filenames:
            if fn.lower().endswith((".pyc", ".pyo")):
                found.append(os.path.join(dirpath, fn))
    return found


# ---------------------------------------------------------------- 预检
def preflight_stage(root, outfile):
    p = os.path.join(HERE, "preflight.py")
    if not os.path.exists(p):
        return False, "没有 preflight.py"
    out, rc = "", None
    try:
        r = subprocess.run([sys.executable, p, "--repo", root], cwd=HERE,
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=900, env=_child_env())
        out, rc = (r.stdout or "") + (r.stderr or ""), r.returncode
    except Exception as e:
        out = "跑不起来：%s" % e
    if outfile:
        os.makedirs(os.path.dirname(outfile), exist_ok=True)
        with open(outfile, "w", encoding="utf-8") as f:
            f.write(out)
    ok = (rc == 0) and ("PREFLIGHT=PASS" in out)
    last = [ln for ln in out.strip().splitlines() if ln.strip()]
    return ok, (last[-1] if last else "无输出")


CHECK_PREFLIGHT = preflight_stage


# ---------------------------------------------------------------- 四段
def run_phases(a, base, allowed=None, resume=None, state_meta=None):
    """四段逐闸跑：每块闸之前看一次停牌，每块闸之后把断点落盘。

    kind 三种："" 跑完 / "GATE" 闸门判不过 / "STOP" 人按了停。
    按停必须和闸门不过分开报：按停不是失败，不能记一次失败尝试，
    否则停满 max_attempts 次就把整条链锁死了。
    """
    results, stopped, kind = [], "", ""
    done, evid = {}, {}
    for e in ((resume or {}).get("entries") or []):
        k = e.get("key")
        r = e.get("result") if isinstance(e.get("result"), dict) else None
        # FAIL 不是「做完了」：留着它会挡住这块闸重判，所以丢掉
        if k and r and r.get("verdict") != L.FAIL:
            done[k] = r
            evid[k] = e.get("evidence") or {}
    entries = [{"key": k, "result": v, "evidence": evid.get(k) or {}}
               for k, v in done.items()]
    meta = state_meta or {}
    rid, root = meta.get("run_id", ""), meta.get("root", "")
    binding = meta.get("binding") or {}
    if done:
        print("断点里已有 %d 块闸的结论，这些不重跑：" % len(done))
        for k in done:
            print("   沿用 %s" % k)
    for ph in PHASES:
        miss = R.missing_materials(ph, a)
        if miss:
            stopped, kind = "%s(缺料)" % ph, "GATE"
            print("阶段 %-8s [断料] 缺：%s" % (ph, "、".join(l for _, l in miss)))
            results.append({"gate": "MATERIAL_%s" % ph.upper(), "verdict": L.NOT_SETUP,
                            "reasons": ["缺 %s" % l for _, l in miss]})
            break
        for i, g in enumerate(R.PHASES[ph], 1):
            key = "%s::%s" % (ph, g)
            if key in done:
                r0 = done[key]
                results.append(r0)
                print("%-8s %-12s [RESUME 沿用：%s]" % (ph, g, r0.get("verdict")))
                if r0.get("verdict") == L.FAIL:
                    stopped, kind = g, "GATE"
                    break
                if r0.get("verdict") == L.NOT_SETUP:
                    stopped, kind = g, "NOT_SETUP"
                    break
                # 合法 SKIP（非必过闸）跟正常跑法一致：算完成，接着跑下一块
                continue
            hit, why_stop = _stop_requested()
            if hit:
                stopped, kind = "%s::%s" % (ph, g), "STOP"
                print("RUN_STATE=STOPPED")
                print("STOP_FILE=%s" % _stop_file())
                print("STOP_REASON=%s" % why_stop)
                print("STOPPED_BEFORE=%s —— 这道闸还没开始，没留半成品" % stopped)
                _state_save(base, rid, root, entries, "STOPPED", stopped, why_stop,
                            binding=binding)
                break
            if allowed is not None and g not in allowed:
                if g == "g7_data":
                    tt = getattr(a, "task_type", None)
                    tdb = bool(getattr(a, "touches_db", False))
                    if tt == "document":
                        # document 类型根本不使用数据层闸，不伪造一条 SKIP 结论。
                        continue
                    if not (tt == "code" and not tdb):
                        r = {"gate": g, "verdict": L.NOT_SETUP,
                             "reasons": ["G7 只有在 task_type=code 且 touches_db=false "
                                         "时才允许标为不适用；当前 %s / touches_db=%s"
                                         % (tt, tdb)]}
                        results.append(r)
                        entries.append({"key": key, "result": r})
                        _state_save(base, rid, root, entries, "RUNNING",
                                    binding=binding)
                        stopped, kind = g, "GATE"
                        break
                r = {"gate": g, "verdict": L.SKIP,
                     "reasons": ["任务类型 %s 不要求这块闸（凭证里已预先声明）"
                                 % getattr(a, "task_type", "?")],
                     "rc": 0, "file_verdict": L.SKIP, "exit_code": 0}
                results.append(r)
                entries.append({"key": key, "result": r})
                _state_save(base, rid, root, entries, "RUNNING")
                print("%-8s %-12s [SKIP]" % (ph, g))
                continue
            outdir = os.path.join(base, ph, "%02d_%s" % (i, g))
            r = RUN_GATE(g, a, outdir)
            results.append(r)
            entries.append({"key": key, "result": r,
                           "evidence": _evidence(base, outdir, g, r)})
            _state_save(base, rid, root, entries, "RUNNING", binding=binding)
            print("%-8s %-12s [%s]" % (ph, g, r.get("verdict")))
            for x in (r.get("reasons") or [])[:2]:
                print("         - " + x)
            if r.get("verdict") == L.FAIL:
                stopped, kind = g, "GATE"
                break
            if r.get("verdict") in (L.NOT_SETUP, L.SKIP):
                stopped, kind = g, "NOT_SETUP"
                break
        if stopped:
            break
    if not stopped:
        _state_save(base, rid, root, entries, "DONE", binding=binding)
    return results, stopped, kind

def _dump(base, root, run_id, results, stopped, delivery, task_type=None, trunc=False,
          verdict=None, exit_code=None, touches_db=False):
    required_passed = sum(1 for r in results if r.get("verdict") == L.PASS)
    g7_skipped = any(
        r.get("gate") == "g7_data" and r.get("verdict") == L.SKIP
        for r in results
    )
    if task_type == "code" and not touches_db and verdict == L.PASS and g7_skipped:
        gate_summary = "七个必过闸 PASS；G7 不适用（task_type=code、touches_db=false）"
    else:
        gate_summary = "%d 个闸 PASS%s" % (
            required_passed, "；G7 SKIP" if g7_skipped else "")
    payload = {"spec": "workflow/1", "workflow_version": WORKFLOW_VERSION,
               "run_id": run_id, "root": root, "at": L.now_str(),
               "task_type": task_type,
               "touches_db": bool(touches_db),
               # 2026-12-12：带 --allow-trunc 硬跑时，这一轮判重只覆盖前一部分文件。
               # 必须落进结果文件，不能只在屏幕上打一行就算交代过了。
               "fingerprint_truncated": bool(trunc),
               "trunc_note": (("指纹只覆盖前 %d 个文件（--allow-trunc 显式确认），"
                               "判重结论只对前一部分成立") % FINGERPRINT_LIMIT) if trunc else "",
               "stopped_at": stopped, "delivery_dir": delivery,
               # 2026-12-12：四条验收口径必须落进文件本身，不许只靠屏幕打印。
               # 顶层没有 verdict 和 exit_code 的结果文件，同没跑过一样。
               "verdict": verdict, "exit_code": exit_code,
               "gate_summary": gate_summary,
               "results": [{"gate": r.get("gate"), "verdict": r.get("verdict"),
                            "rc": r.get("rc"), "file_verdict": r.get("file_verdict"),
                            "exit_code": r.get("exit_code"),
                            "reasons": (r.get("reasons") or [])[:5]} for r in results]}
    p = os.path.join(base, "workflow_result.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return p


def finalize(run_id, base, staging, a, results, force=False):
    """四段全过之后，先冻结运行结果，再由控制器写交付区。"""
    ddir = os.path.join(DELIVERY_ROOT, run_id)
    if os.path.exists(ddir):
        if not force:
            return None, "交付目录已经存在：%s（交付区只由控制器写；要重做加 --force）" % ddir
        shutil.rmtree(ddir, ignore_errors=True)
    staged = _tree(staging)
    if not staged:
        # 过闸不等于交付。草稿区一个文件都没有，说明任务没往 staging 放产物，
        # 那就没有东西可交——不许拿一份空清单冒充交付成功。
        return None, ("草稿区是空的：%s 里一个产物都没有。过了闸但没有东西可交，不算交付。"
                      % staging)
    try:
        os.makedirs(ddir, exist_ok=True)
    except OSError as e:
        _env_blocked("CREATE_DIR", ddir, e,
                     "交付区只由控制器写；执行方在这里被拒是隔离生效，不是交付失败")
        return None, ("交付区建不出来（PATH_STATE=%s）：%s"
                      % (_path_state("CREATE_DIR", e), ddir))
    if os.path.isdir(staging):
        for name in sorted(os.listdir(staging)):
            s, d = os.path.join(staging, name), os.path.join(ddir, name)
            if os.path.isdir(s):
                shutil.copytree(s, d)
            else:
                shutil.copy2(s, d)
    landed = _tree(ddir)
    if staged != landed:
        shutil.rmtree(ddir, ignore_errors=True)
        return None, ("交付区和验收时的草稿区对不上，已撤掉交付目录：%s"
                      % "；".join(_diff(staged, landed)[:6]))
    # 先在交付清单之前冻结最终 workflow_result。manifest 一旦生成，pipeline 内
    # 任何文件都不许再改写；否则 verify 每次都会把自己上一次写的文件判成篡改。
    _dump(base, a.root, run_id, results, "", ddir,
          getattr(a, "task_type", None),
          trunc=getattr(a, "_trunc_ack", False),
          verdict=L.PASS, exit_code=0,
          touches_db=bool(getattr(a, "touches_db", False)))
    code_hashes, _missing = I.compute()
    man = {"spec": "delivery/1", "workflow_version": WORKFLOW_VERSION,
           "run_id": run_id, "at": L.now_str(), "root": a.root,
           "task_type": getattr(a, "task_type", None),
           "required_gates": getattr(a, "_required", None),
           "code_hashes": code_hashes,
           "integrity_sha": I.manifest_sha(),
           "force_reason": getattr(a, "force_reason", "") or "",
           "staging": staging,
           "staging_files": staged,
           "staging_sha256": _dict_sha(staged),
           "phases": [{"phase": ph, "gates": R.PHASES[ph]} for ph in PHASES],
           "files": _tree(ddir),
           "pipeline": _tree(base)}
    mpath = os.path.join(ddir, "delivery_manifest.json")
    with open(mpath, "w", encoding="utf-8") as f:
        json.dump(man, f, ensure_ascii=False, indent=2)
    man_sha = _sha(mpath)
    _ledger_add({"run_id": run_id, "manifest_sha256": man_sha,
                 "files": len(man["files"]), "pipeline": len(man["pipeline"]),
                 "task_type": man.get("task_type"),
                 "force_reason": man.get("force_reason", ""),
                 "at": man["at"]})
    return ddir, man_sha


def _check_artifact_binding(man):
    """交付清单和验收时的草稿区清单，是不是同一份。

    单独抽出来，是为了能拿两份手工 dict 直接喂进来验它拦不拦得住，
    不必把整条 pipeline 跑一遍才敢说它有用。
    返回 (通过否, 人话)。
    """
    if not isinstance(man, dict):
        return False, "清单不是个字典：%r" % type(man).__name__
    sf = man.get("staging_files")
    if sf is None:
        return False, "清单里没有草稿区清单（staging_files），交付和验收时那份对不上"
    if _dict_sha(sf) != man.get("staging_sha256"):
        return False, "清单里草稿区那一栏被改过（折起来的哈希对不上）"
    files = man.get("files") or {}
    if sf != files:
        return False, "交付的文件和验收时那份对不上：%s" % "；".join(_diff(sf, files)[:6])
    return True, "交付清单和验收时那份逐条一致（%d 个文件）" % len(files)


def verify(run_id):
    """核交付，并把结论落成文件。屏幕打印不算证据，文件里的 verdict/exit_code 才算。"""
    ok_pc, why_pc = _purge_pycache()
    if not ok_pc:
        msg = "闸门目录里有清不掉的字节码：%s" % why_pc
        print("BYTECODE=FAIL —— " + msg)
        return 3, msg
    rc, msg = _verify_core(run_id)
    try:
        outdir = os.path.join(VERIFY_ROOT, run_id)
        os.makedirs(outdir, exist_ok=True)
        p = os.path.join(outdir, "verify_result.json")
        base = os.path.join(RUNS_ROOT, run_id)
        ddir = os.path.join(DELIVERY_ROOT, run_id)
        mpath = os.path.join(ddir, "delivery_manifest.json")
        payload = {
            "spec": "verify/1",
            "run_id": run_id,
            "verdict": L.PASS if rc == 0 else L.FAIL,
            "exit_code": int(rc),
            "detail": msg,
            "manifest_sha256": _sha(mpath),
            "delivery_sha256": _dict_sha(_tree(ddir, skip=("delivery_manifest.json",))),
            "pipeline_sha256": _dict_sha(_tree(base)),
        }
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        old = None
        if os.path.isfile(p):
            with open(p, "rb") as f:
                old = f.read()
        if old != data:
            tmp = p + ".tmp-%d" % os.getpid()
            try:
                with open(tmp, "wb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, p)
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
        msg = msg + "\n（结论已落盘：%s）" % p
    except Exception as e:
        fail = "VERIFY_RESULT_WRITE=FAIL —— verify 结果文件没写成：%s" % e
        print(fail)
        return 3, msg + "\n" + fail
    return rc, msg


def _legacy_reseal(run_id, man, now_hashes):
    """交付之后闸门代码又被合法改过时，靠一份逐项对得上的迁移凭证放行；限单个 run。

    凭证的整份哈希由人工签名外锚冻住（integrity sign 时写进 anchor 的 legacy_reseal），
    所以它不能被改写去给别的版本或别的 run 续期；外锚里没有这个 run 的指纹就不认。
    返回 (状态, 凭证, 说明)：none 没这份凭证；ok 放行；reject 有凭证但不认。
    """
    p = os.path.join(VERIFY_ROOT, run_id, "legacy_reseal_v1.json")
    if not os.path.isfile(p):
        return "none", None, ""
    pin = AS.reseal_pin(run_id, path=I.ANCHOR)
    if not pin:
        return ("reject", None,
                "这个 run 没登记过迁移凭证（外锚里没有 %s 的指纹），盘上这份不认：%s"
                % (run_id, p))
    try:
        got = _sha(p)
    except Exception as e:
        return "reject", None, "迁移凭证读不了：%s" % e
    if got != pin:
        return ("reject", None, "迁移凭证被改过：外锚冻的是 %s，盘上是 %s"
                % (pin[:12], got[:12]))
    try:
        with open(p, "r", encoding="utf-8") as f:
            res = json.load(f)
    except Exception as e:
        return "reject", None, "迁移凭证不是合法 json：%s" % e

    def bad(what):
        return ("reject", None,
                "迁移凭证登记的值和盘上对不上（%s），这张凭证不放行" % what)

    lim = res.get("limits") or {}
    old, new = res.get("old") or {}, res.get("new") or {}
    ev = res.get("evidence") or {}
    was = man.get("code_hashes") or {}
    if res.get("spec") != "legacy_reseal/1":
        return bad("spec=%r" % res.get("spec"))
    if res.get("scope") != run_id or lim.get("only_run") != run_id:
        return bad("scope / limits.only_run 不是 %s" % run_id)
    for k in ("delivery_modified", "ledger_modified", "expands_to_other_runs"):
        if lim.get(k) is not False:
            return bad("limits.%s 必须是 false" % k)
    if old.get("code_hashes_sha256") != _dict_sha(was):
        return bad("old.code_hashes_sha256")
    if old.get("integrity_sha") != man.get("integrity_sha"):
        return bad("old.integrity_sha")
    if old.get("workflow_py") != was.get("workflow.py"):
        return bad("old.workflow_py")
    if new.get("code_hashes_sha256") != _dict_sha(now_hashes):
        return bad("new.code_hashes_sha256（凭证只认它登记的这一版代码）")
    if new.get("workflow_py") != (now_hashes or {}).get("workflow.py"):
        return bad("new.workflow_py")
    dm = os.path.join(DELIVERY_ROOT, run_id, "delivery_manifest.json")
    wr = os.path.join(RUNS_ROOT, run_id, "workflow_result.json")
    if not os.path.isfile(dm) or ev.get("delivery_manifest_sha256") != _sha(dm):
        return bad("evidence.delivery_manifest_sha256")
    if not os.path.isfile(wr) or ev.get("workflow_result_sha256") != _sha(wr):
        return bad("evidence.workflow_result_sha256")
    tree = ev.get("delivery_tree") or {}
    if not tree:
        return bad("evidence.delivery_tree 是空的")
    for name, h in tree.items():
        fp = os.path.join(DELIVERY_ROOT, run_id, name)
        if not os.path.isfile(fp) or _sha(fp) != h:
            return bad("evidence.delivery_tree[%s]" % name)
    return "ok", res, ""


def _verify_core(run_id):
    """0 = 交付目录和台账都没被动过；1 = 有改动、缺文件或缺记录。"""
    ok_i, why_i = CHECK_INTEGRITY()
    if not ok_i:
        return 1, "闸门代码签名核不过：" + "；".join(why_i[:3])
    ok_a, why_a = _anchor_ok("")
    if not ok_a:
        return 1, "外锚位置不合法（核验这一环不能自己给自己盖章）：" + why_a
    # 合并外锚：清单哈希 + 两份台账的链头，一次核完（少一样都不算过）
    ok_m, why_m = _merged_anchor_ok()
    if not ok_m:
        return 1, "合并外锚对不上：" + "；".join(why_m[:3])
    ddir = os.path.join(DELIVERY_ROOT, run_id)
    mpath = os.path.join(ddir, "delivery_manifest.json")
    if not os.path.isfile(mpath):
        return 1, "交付目录或清单不在了：%s" % mpath
    try:
        with open(mpath, "r", encoding="utf-8") as f:
            man = json.load(f)
    except Exception as e:
        return 1, "清单读不了：%s" % e

    entry, chain_ok, why = _ledger_find(run_id)
    if not chain_ok:
        return 1, why
    if entry.get("manifest_sha256") != _sha(mpath):
        return 1, "清单本身被改过（台账记的哈希对不上）"

    # 任务类型：当时声明了什么，现在还得是合法类型
    if man.get("task_type") not in TT.TYPES:
        return 1, "清单里的任务类型不是合法类型：%r" % man.get("task_type")
    # 闸门代码：交付时那一版和现在这一版必须一样（改过闸门就得重签，这里是查它没被偷改）
    now_hashes, missing = I.compute()
    if missing:
        return 1, "受签的闸门文件不在了：%s" % "、".join(missing)
    reseal_state, reseal, reseal_why = _legacy_reseal(run_id, man, now_hashes)
    if reseal_state == "reject":
        return 1, "迁移凭证不放行：" + reseal_why
    reseal_note = ""
    if reseal:
        reseal_note = "\n（代码迁移已登记：%s，原因：%s）" % (
            reseal.get("created_at") or "?", (reseal.get("reason") or "?")[:60])
    if man.get("code_hashes") != now_hashes:
        if not reseal:
            changed = [n for n in sorted(now_hashes)
                       if (man.get("code_hashes") or {}).get(n) != now_hashes[n]]
            return 1, "闸门代码和交付时那一版不一样：%s" % "、".join(changed[:8])
    # 清单外锚：清单本身不能是事后重签的
    if man.get("integrity_sha") != I.manifest_sha():
        if not reseal:
            return 1, "签名清单在交付之后被重签过（外锚哈希对不上）"

    # 交付的必须是验收过的那份：草稿区清单要和交付清单逐条一致
    ok_b, why_b = _check_artifact_binding(man)
    if not ok_b:
        return 1, why_b

    base = os.path.join(RUNS_ROOT, run_id)
    msgs = _diff(man.get("files") or {}, _tree(ddir, skip=("delivery_manifest.json",)))
    msgs += _diff(_pipeline_view(man.get("pipeline") or {}),
                  _pipeline_view(_tree(base)))
    # 内容可以被闸门自己重写，但这些结果文件不能消失——被删了就是有人抹了记录。
    gone = [k for k in (man.get("pipeline") or {})
            if os.path.basename(k) in PIPELINE_RESULT_FILES
            and not os.path.isfile(os.path.join(base, k))]
    if gone:
        msgs.append("闸门结果文件被删了：" + "、".join(sorted(gone)[:6]))

    head = "run=%s 交付目录=%s，清单里 %d 个文件、阶段产物 %d 个" % (
        run_id, ddir, len(man.get("files") or {}), len(man.get("pipeline") or {}))
    if msgs:
        return 1, head + "\n核不过：" + "\n  - ".join([""] + msgs[:12])
    return 0, head + "\n核过了：交付区和台账一字未动。" + reseal_note


# ---------------------------------------------------------------- 环境状态（方案 A）
# worker 只读代码、只写草稿区；runs / delivery / 台账由控制器独占。
# 所以「执行方建不了权威目录」是隔离生效的证据，不是故障。
# 这两者必须分开打：混成一个退出码，自动化就分不清「隔离按设计挡住了」和「这一轮白跑了」。
ENV_READ_OPS = ("LIST_DIR", "READ_FILE", "STAT")


def _path_state(op, e):
    """把一次失败的盘上操作归成可判读的状态。"""
    if op in ENV_READ_OPS:
        return "UNREADABLE"          # 读不到（含被 ACL 拒读）
    if isinstance(e, PermissionError):
        return "ACL_DENIED"
    if isinstance(e, FileNotFoundError):
        return "NOT_FOUND"
    return "WRITE_FAILED"


def _env_blocked(op, path, e, note=""):
    """目录/文件操作失败时的统一出口：结构化状态 + 退出码 3。"""
    print("RUN_STATE=ENV_BLOCKED")
    print("OPERATION=%s" % op)
    print("PATH_STATE=%s" % _path_state(op, e))
    print("PATH=%s" % path)
    print("REASON=%s: %s" % (type(e).__name__, str(e)[:300]))
    if note:
        print("NOTE=%s" % note)
    print("EXITCODE=3")
    return 3


# ---------------------------------------------------------------- 开工凭证（类型与动库口径）
def _permit_path(a):
    """开工凭证在哪。

    2026-12-12 改：只认三种来源，不再到处碰运气。
      1) --permit <文件>  显式指定，给了就只认它（找不到就是没有）
      2) 默认唯一候选     ROOT\\03_发送区\\<run_id>\\start_permission.json
      3) --run-dir <目录> 兼容候选（凭证也可能就放在运行目录里）
    旧位置（root/<task>/、root/）只留兼容并打警告：它们分不清
    「这一张卡的放行」和「随便哪张卡的放行」，也分不清「没签」和「放错地方了」。
    不递归搜 03_发送区 —— 一张凭证被别的任务捡走，比没有凭证更糟。
    """
    root = getattr(a, "root", "") or ""
    rid = getattr(a, "_permit_rid", "") or getattr(a, "run_id", "") or ""

    p = (getattr(a, "permit", "") or "").strip()
    if p:
        full = p if os.path.isabs(p) else os.path.join(root, p)
        return full if os.path.isfile(full) else ""

    cand = []
    if rid and root:
        cand.append(os.path.join(root, "03_发送区", rid, PERMIT_NAME))
    rd = getattr(a, "run_dir", None)
    if rd:
        full = rd if os.path.isabs(rd) else os.path.join(root, rd)
        cand.append(full if full.endswith(PERMIT_NAME) else os.path.join(full, PERMIT_NAME))
    for full in cand:
        if full and os.path.isfile(full):
            return full

    task = getattr(a, "task", None)
    legacy = []
    if root and task:
        legacy.append((os.path.join(root, task, PERMIT_NAME), "root/<task>"))
    if root:
        legacy.append((os.path.join(root, PERMIT_NAME), "root"))
    for full, why in legacy:
        if os.path.isfile(full):
            print("PERMIT_WARN=旧位置兼容 —— 凭证在 %s（%s）。新规矩是 "
                  "ROOT\\03_发送区\\<run_id>\\%s，这一轮先认，下一轮移除。"
                  % (full, why, PERMIT_NAME))
            return full
    return ""


def _permit_decl(a):
    """task_type / touches_db 只能来自开工凭证，不许运行时口头声明。

    为什么必须这样：这两项决定"哪些闸必过"。运行时才定，等于看缺什么就跳什么。
    返回 (ok, task_type, touches_db, 说明, 凭证路径)。
    """
    p = _permit_path(a)
    if not p:
        return False, None, None, (
            "找不到开工凭证 %s —— 类型和动不动库必须在开工前定死，"
            "开工凭证只能由有权的人签（AI 不许给自己签放行）" % PERMIT_NAME), ""
    doc, err = L.read_json(p)
    if not isinstance(doc, dict):
        return False, None, None, "开工凭证读不了：%s" % (err or "不是一个 json 对象"), p
    if not doc.get("task_type"):
        return False, None, None, "开工凭证里没有 task_type —— 任务类型必须开工前声明", p
    if ("touches_db" not in doc) or (not isinstance(doc.get("touches_db"), bool)):
        return False, None, None, "开工凭证里没有布尔型 touches_db —— 动不动库必须开工前声明", p
    rid_p = getattr(a, "_permit_rid", "") or getattr(a, "run_id", "") or ""
    got_rid = str(doc.get("run_id") or "").strip()
    if not got_rid:
        return False, None, None, (
            "开工凭证里没有 run_id —— 放行必须钉在具体一次运行上，"
            "一张凭证能开无限次工就不叫放行"), p
    if rid_p and got_rid != str(rid_p):
        return False, None, None, (
            "这张凭证是给 run_id=%s 开的，这次在跑 %s —— 拿别的运行的放行开工"
            % (got_rid, rid_p)), p
    issuer = str(doc.get("issuer") or "").strip()
    if not issuer:
        return False, None, None, "开工凭证没有 issuer —— 没写谁放的，等于没人放", p
    if issuer.startswith("待填"):
        return False, None, None, (
            "开工凭证的 issuer 还是「%s」—— 签字人没填，按没签处理" % issuer), p
    tt, tdb = doc["task_type"], bool(doc["touches_db"])
    cli_tt = getattr(a, "task_type", None)
    cli_tdb = bool(getattr(a, "touches_db", False))
    if cli_tt and cli_tt != tt:
        return False, None, None, ("凭证声明的是 %s，命令行要按 %s 跑 —— 开工后不许改类型换清单"
                                   % (tt, cli_tt)), p
    if cli_tdb != tdb:
        return False, None, None, ("凭证声明 touches_db=%s，命令行是 %s —— 开工后不许改口径"
                                   % (tdb, cli_tdb)), p
    return True, tt, tdb, "凭证已预先声明：类型 %s、touches_db=%s" % (tt, tdb), p


LOAD_PERMIT = _permit_decl


def _anchor_ok(root):
    """外锚不许落在执行方能写的地方：放进去就等于自己给自己盖章。"""
    ap = os.path.abspath(I.ANCHOR)
    spots = [("闸门目录", HERE), ("交付区", DELIVERY_ROOT), ("草稿区", STAGING_ROOT),
             ("运行记录", RUNS_ROOT), ("项目根", root or "")]
    for name, d in spots:
        if not d:
            continue
        try:
            dd = os.path.abspath(d)
        except Exception as e:
            return False, (
                "%s路径归一化失败：原值=%r，异常=%s：%s。"
                "无法判定它是不是锚所在目录，按拒写处理"
                % (name, d, type(e).__name__, e))
        if ap == dd or ap.startswith(dd + os.sep):
            return False, ("外锚在%s里（%s）—— 执行方能写的地方不能当锚，"
                           "把 --anchor 指到项目之外" % (name, ap))
    return True, "外锚在项目与执行区之外：%s" % ap


# ---------------------------------------------------------------- 入口
def run(a, run_id=None):
    rid = run_id or getattr(a, "run_id", None) or dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    a._permit_rid = rid          # 凭证按 run_id 定位，必须钉在这次运行上
    _snapshot_code("开跑前自动落一版 rid=%s" % rid)
    base = os.path.join(RUNS_ROOT, rid)
    force = bool(getattr(a, "force", False))
    force_reason = (getattr(a, "force_reason", "") or "").strip()

    # 0.0) 先核闸门代码签名：闸门自己被改了，后面算的哈希、判的重都不可信。
    #   2026-12-11 修顺序：原来签名校验排在指纹计算后面，被改过的闸门能先跑一遍
    #   指纹代码再报错，而且报出来的是 REJECT_DUPLICATE —— 违规的是闸门，记的却是
    #   提交人的账。先验签、再比哈希，这是顺序问题，不是口味问题。
    ok_i, msgs_i = CHECK_INTEGRITY()
    if not ok_i:
        print("INTEGRITY=FAIL —— 闸门代码没通过签名校验，一个字都不跑：")
        for m in msgs_i[:6]:
            print("  - " + m)
        return 3

    # 0.0a) 台账这一层先核：缺了、坏了、链断了、和外锚对不上，一个字都不跑。
    #   2026-12-12 补：原来只有防重推台账在跑之前核，交付台账要等 finalize 才读，
    #   于是「先把台账删掉再跑」能一路跑到最后才炸，中间该停的都没停。
    try:
        _ledger_check_state()
    except StateBroken as e:
        print("LEDGER=FAIL —— %s" % e)
        print("LEDGER_FILE=%s" % LEDGER)
        print("  台账被删/改过就不许重跑：先恢复这个文件，或由人确认后把这条链归档。")
        return 3

    # 0.0b) 防重复上交：这一份答案和上一次没通过的那份，是不是一模一样
    max_attempts = int(getattr(a, "max_attempts", 3) or 3)
    try:
        link = _link_load(rid, base)
    except StateBroken as e:
        print("LINK=FAIL —— %s" % e)
        print("LINK_FILE=%s" % _link_path(rid))
        print("  状态被删/改过就不许重跑：先恢复这个文件，或由人确认后把这条链归档。")
        return 3
    link["max_attempts"] = max_attempts
    if link.get("state") == "LOCKED":
        print("LOCKED —— 这条链已经试了 %s/%s 次都没过，锁死了。"
              % (link.get("attempts"), max_attempts))
        print("  要再来必须带理由解锁：python workflow.py unlock --run-id %s --why \"为什么这次能过\"" % rid)
        print("  LINK_FILE=%s" % _link_path(rid))
        return 2
    fp, fp_items = submission_fingerprint(a)
    try:
        same = _sub_same(fp)
    except StateBroken as e:
        print("SUBLEDGER=FAIL —— %s" % e)
        print("SUBLEDGER=%s" % SUBLEDGER)
        return 3
    if same:
        prev = same[-1]
        _link_record(rid, link, {"fp": fp, "state": "REJECT_DUPLICATE",
                                 "verdict": "REJECTED",
                                 "reasons": ["与 %s 那次提交实质内容完全相同（%s）"
                                             % (prev.get("at"), fp[:12]),
                                             "被核的 %d 个对象一个字没变，跑多少遍结果都一样"
                                             % len(fp_items)]})
        link["state"] = "REJECT_DUPLICATE"
        _link_save(rid, link)
        print("REJECT_DUPLICATE —— 和 %s 那次提交一模一样（指纹 %s）。"
              % (prev.get("at"), fp[:12]))
        print("  不跑闸门、不计次数。要让闸门重判，盘上至少得有一个被核对象真的变了。")
        print("  指纹覆盖 %d 项：被核对象、项目根文件树、任务类型、材料路径、闸门代码。"
              % len(fp_items))
        return 4
    print("FINGERPRINT=%s（%d 项）" % (fp, len(fp_items)))
    # 0.0c) 指纹撞上覆盖上限：这份指纹只代表前一部分被核对象，
    #   拿它判「和上次一模一样」根本不成立 —— 不完整就不放行。
    if any(x == "TRUNC:1" for x in fp_items):
        if not bool(getattr(a, "allow_trunc", False)):
            print("FINGERPRINT_TRUNCATED=FAIL —— 项目根文件数撞上覆盖上限 %d，"
                  "指纹只覆盖前一部分。" % FINGERPRINT_LIMIT)
            print("  指纹不完整时「同指纹」这个判断不成立，不放行、不判重、不跑闸。")
            print("  三个办法：把被核范围收窄到 --target；把项目根里的杂物挪出去；"
                  "确实要在大目录上跑，显式加 --allow-trunc（会记进报告）。")
            return 3
        a._trunc_ack = True
        print("FINGERPRINT_TRUNCATED=ACK —— 带 --allow-trunc 显式覆盖："
              "这一轮判重只覆盖前 %d 个文件，报告里必须写出这条。" % FINGERPRINT_LIMIT)

    # 0) 外锚：清单外的那个锚对不上，说明有人改了签名连锚一起改了
    ok_a, why_a = _anchor_ok(getattr(a, "root", ""))
    if not ok_a:
        print("ANCHOR=FAIL —— " + why_a)
        return 3
    print("ANCHOR=%s" % why_a)

    # 0.2) 任务类型与动不动库：只能来自开工凭证，不许运行时口头声明
    ok_p, tt_p, tdb_p, why_p, permit_p = LOAD_PERMIT(a)
    if not ok_p:
        print("TASK_TYPE=FAIL —— " + why_p)
        return 3
    a.task_type, a.touches_db = tt_p, bool(tdb_p)
    tt = tt_p
    ok_t, why_t = TT.validate({"task_type": tt, "touches_db": bool(tdb_p)})
    if not ok_t:
        print("TASK_TYPE=FAIL —— " + why_t)
        return 3
    print("PERMIT=%s" % permit_p)
    print(why_p)
    # 卡清单里若另写了类型，必须和凭证一致：不许开工后临时改类型换清单
    cm = getattr(a, "cards_manifest", None)
    if cm:
        cp = cm if os.path.isabs(cm) else os.path.join(getattr(a, "root", "") or "", cm)
        if os.path.isfile(cp):
            doc, _rd = L.read_json(cp)
            if isinstance(doc, dict) and doc.get("task_type"):
                if doc["task_type"] != tt:
                    print("TASK_TYPE=FAIL —— 卡清单里声明的是 %s，这次却要按 %s 跑，不许临时改类型"
                          % (doc["task_type"], tt))
                    return 3
    required, _ = TT.required_for(tt, bool(tdb_p))
    a._required = required

    # 0.2) 草稿区位置写死：执行方只能往这一个地方写
    staging = os.path.join(STAGING_ROOT, rid)
    given = getattr(a, "staging", None)
    if given and os.path.abspath(given) != os.path.abspath(staging):
        print("STAGING=FAIL —— 草稿区只能在 %s" % staging)
        print("  传进来的 %s 不在规定位置；执行方不许自选落盘处。" % given)
        return 3
    sd, dd = os.path.abspath(staging), os.path.abspath(DELIVERY_ROOT)
    if sd == dd or sd.startswith(dd + os.sep) or dd.startswith(sd + os.sep):
        print("STAGING=FAIL —— 草稿区和交付区重叠（%s / %s）" % (sd, dd))
        return 3

    # 0.3) run_id 不许复用；旧交付不许被继承
    ddir = os.path.join(DELIVERY_ROOT, rid)
    try:
        existing = os.listdir(base) if os.path.isdir(base) else []
    except OSError as e:
        return _env_blocked("LIST_DIR", base, e,
                            "读不了运行记录目录，分不清这是首次跑还是重跑")
    if existing:
        if not force:
            if link.get("state") == "CLOSED_PASS":
                print("RUN_ID=FAIL —— run_id %s 已经走完过一条链（%s）。要重做必须 --force 并写清理由。"
                      % (rid, base))
                return 3
            print("提示：run_id %s 是这条修复链的继续（第 %d 次），沿用同一目录。"
                  % (rid, int(link.get("attempts", 0)) + 1))
        elif not force_reason:
            print("FORCE=FAIL —— --force 必须同时给 --force-reason \"为什么重做\"，理由会记进台账。")
            return 3
    if os.path.isdir(ddir):
        if not force:
            print("DELIVERY=FAIL —— 交付目录已存在：%s（要重做加 --force 并写清理由）" % ddir)
            return 3
        if not force_reason:
            print("FORCE=FAIL —— --force 必须同时给 --force-reason，理由会记进台账。")
            return 3
        print("提示：--force 重做，先清掉旧交付目录（不留旧稿，避免继承上一轮的结果）")
        shutil.rmtree(ddir, ignore_errors=True)

    try:
        os.makedirs(base, exist_ok=True)
    except OSError as e:
        return _env_blocked("CREATE_DIR", base, e,
                            "权威运行记录只由控制器建；执行方在这里被拒是隔离生效，不是环境坏")
    try:
        if not os.path.isdir(staging):
            os.makedirs(staging, exist_ok=True)
            print("提示：草稿区原来是空的，已建：%s" % staging)
    except OSError as e:
        return _env_blocked("CREATE_DIR", staging, e,
                            "草稿区是执行方唯一能写的地方，建不出来就没法干活")

    print("=" * 74)
    print("唯一工作流 · run=%s" % rid)
    print("任务类型 = %s（必过 %d 块：%s）" % (tt, len(required), "、".join(required)))
    print("项目根 = %s" % a.root)
    print("草稿区 = %s" % staging)
    print("=" * 74)

    # 0.4) 闸门目录里不许留字节码：上一轮剩下的先清掉，清不掉就别跑
    ok_pc, why_pc = _purge_pycache()
    if not ok_pc:
        print("BYTECODE=FAIL —— 闸门目录里有清不掉的字节码：%s" % why_pc)
        print("  带着未知 .pyc 跑闸门，签名等于形同虚设。手工清掉再来。")
        _dump(base, a.root, rid, [], "pycache", "", getattr(a, "task_type", None),
              trunc=getattr(a, "_trunc_ack", False), verdict=L.FAIL, exit_code=3,
              touches_db=bool(getattr(a, "touches_db", False)))
        return 3

    ok_pf, why_pf = CHECK_PREFLIGHT(a.root, os.path.join(base, "preflight.txt"))
    print("preflight  [%s] %s" % ("过" if ok_pf else "拦", why_pf))
    if not ok_pf:
        _dump(base, a.root, rid, [], "preflight", "", getattr(a, "task_type", None),
              trunc=getattr(a, "_trunc_ack", False), verdict=L.FAIL, exit_code=1,
              touches_db=bool(getattr(a, "touches_db", False)))
        print("STOPPED_AT=preflight")
        print("DELIVERY=NONE —— 交付区一个字节都没写。")
        return _fail(rid, link, a, fp, base, [], "preflight", "预检没过", max_attempts)

    resume_state = None
    binding = _binding_of(a, required, permit_p)
    if getattr(a, "resume", False):
        if force:
            print("RESUME=FORCE —— 带 --force 不做断点续跑：旧结论一律不复用，从第一块闸重判")
        else:
            resume_state, why_rs, untrusted = _state_load(base, rid, a.root)
            if resume_state is None:
                if untrusted:
                    print("RESUME=UNTRUSTED —— " + why_rs)
                    print("RESUME_EXITCODE=7")
                    print("DELIVERY=NONE —— 交付区一个字节都没写。")
                    return 7
                print("RESUME=FAIL —— " + why_rs)
                return 3
            trimmed, tinfo = _trim_resume_to_trusted_prefix(resume_state, required)
            if tinfo["bad"]:
                print("RESUME=UNTRUSTED —— 断点前缀里有不合法条目，一条都不沿用：")
                for x in tinfo["bad"][:10]:
                    print("    - " + x)
                print("RESUME_EXITCODE=7")
                print("DELIVERY=NONE —— 交付区一个字节都没写。")
                return 7
            bad = _verify_resume(trimmed, base, a, required)
            if bad:
                print("RESUME=UNTRUSTED —— 断点里的结论核不过，一条都不沿用：")
                for x in bad[:10]:
                    print("    - " + x)
                if len(bad) > 10:
                    print("    ……另有 %d 条" % (len(bad) - 10))
                print("RESUME_EXITCODE=7")
                print("DELIVERY=NONE —— 交付区一个字节都没写。")
                print("要接着跑请整轮重来；或加 --force 并写清理由（旧结论照样不复用）。")
                return 7
            n_all = len(resume_state.get("entries") or [])
            if tinfo["dropped"]:
                print("RESUME_TRIM —— 断点 %d 条：保留可信前缀 %d 条，从 %s 起重跑（%d 条不沿用）"
                      % (n_all, len(tinfo["kept"]), tinfo["boundary"], tinfo["dropped"]))
            else:
                print("RESUME_TRIM —— 断点 %d 条全在可信已完成前缀里，一条不裁" % n_all)
            resume_state = trimmed
            print("RESUME=1 —— 断点认了：已完成 %d 块闸，核账全过，从下一块接着跑"
                  % len(resume_state.get("entries") or []))
    results, stopped, kind = run_phases(a, base, allowed=set(required),
                                        resume=resume_state,
                                        state_meta={"run_id": rid, "root": a.root,
                                                    "binding": binding})
    if stopped and kind == "STOP":
        print("-" * 74)
        print("RUN_STATE=STOPPED —— 这是你按了停，不是闸门判 FAIL")
        print("RESUMABLE=1 —— 删掉停牌文件后加 --resume 从断点接着跑")
        print("STATE_FILE=%s" % _state_path(base))
        print("DELIVERY=NONE —— 交付区一个字节都没写。")
        print("不记失败：按停不消耗尝试次数（attempts 不动）")
        print("EXITCODE=6")
        return 6
    if stopped and kind == "NOT_SETUP":
        print("-" * 74)
        print("STOPPED_AT=%s" % stopped)
        print("STOP_KIND=NOT_SETUP —— 这道闸的凭据还没建立（还没跑过 / 不适用），不是判不过")
        print("DELIVERY=NONE —— 交付区一个字节都没写。")
        print("不记失败：还没跑过不等于违规，attempts 不动")
        # 这一轮没写 link 的话，下一轮 --resume 会因运行目录已有结果、link 却不见而判状态被删；
        # 记一条 NOT_SETUP（不加 attempts），链就还在，续跑认得出来。
        _link_record(rid, link, {"fp": fp, "state": "NOT_SETUP", "stopped_at": stopped,
                                 "verdict": L.NOT_SETUP,
                                 "reasons": ["停在这一段且是 NOT_SETUP：%s" % stopped]})
        link["state"] = "NOT_SETUP"
        _link_save(rid, link)
        _dump(base, a.root, rid, results, stopped, "",
              getattr(a, "task_type", None),
              trunc=getattr(a, "_trunc_ack", False),
              verdict=L.NOT_SETUP, exit_code=8,
              touches_db=bool(getattr(a, "touches_db", False)))
        print("EXITCODE=8")
        return 8
    if stopped:
        print("-" * 74)
        print("STOPPED_AT=%s" % stopped)
        print("DELIVERY=NONE —— 交付区一个字节都没写。")
        _fail(rid, link, a, fp, base, results, stopped,
              "停在这一段：%s" % stopped, max_attempts)
        if link.get("state") == "LOCKED":
            _rc = 2
        else:
            _rc = 3 if str(stopped).endswith("(缺料)") else 1
        _dump(base, a.root, rid, results, stopped, "", getattr(a, "task_type", None),
              trunc=getattr(a, "_trunc_ack", False), verdict=L.FAIL, exit_code=_rc,
              touches_db=bool(getattr(a, "touches_db", False)))
        return _rc

    # 跑完再查一遍：有入口没继承环境变量的话，这儿会抓出来
    left = _find_pyc()
    if left:
        print("BYTECODE=FAIL —— 跑闸门的过程中又产出了 %d 个字节码：" % len(left))
        for x in left[:5]:
            print("   " + x)
        print("  说明有入口没继承 PYTHONDONTWRITEBYTECODE。修好入口再来。")
        _dump(base, a.root, rid, results, "pycache", "", getattr(a, "task_type", None),
              trunc=getattr(a, "_trunc_ack", False), verdict=L.FAIL, exit_code=3,
              touches_db=bool(getattr(a, "touches_db", False)))
        return 3

    # 2026-12-12 补：finalize 里复制产物、冻结结果、算清单哈希都可能失败。
    # 原来这里裸调，炸出去就成 ENTRY_CRASH、退出码 1——跟「闸门判 FAIL」同一个码，
    # 自动化分不清「程序炸了」和「闸门没过」。这里按两种分开报。
    try:
        ddir, extra = finalize(rid, base, staging, a, results, force=force)
    except OSError as e:
        return _env_blocked("FINALIZE", DELIVERY_ROOT, e,
                            "交付区只由控制器写；执行方在这里被拒是隔离生效，不是交付失败")
    except Exception as e:
        print("FINALIZE_CRASH=1")
        print("OPERATION=FINALIZE")
        print("EXCEPTION_TYPE=%s" % type(e).__name__)
        print("REASON=%s" % str(e)[:500])
        try:
            _dump(base, a.root, rid, results, "finalize_crash", "",
                  getattr(a, "task_type", None),
                  trunc=getattr(a, "_trunc_ack", False), verdict=L.FAIL, exit_code=5,
                  touches_db=bool(getattr(a, "touches_db", False)))
        except Exception as e2:
            print("RESULT_DUMP_FAILED=%s" % str(e2)[:200])
        print("FINALIZE_EXITCODE=5 —— 程序异常；闸门判 FAIL 是 1，两者不是一回事")
        return 5
    if not ddir:
        print("-" * 74)
        print("DELIVERY=NONE —— " + str(extra))
        _fail(rid, link, a, fp, base, results, "finalize",
              "交付区和草稿区对不上", max_attempts)
        if link.get("state") == "LOCKED":
            _rc = 2
        else:
            _rc = 1
        _dump(base, a.root, rid, results, "finalize", "", getattr(a, "task_type", None),
              trunc=getattr(a, "_trunc_ack", False), verdict=L.FAIL, exit_code=_rc,
              touches_db=bool(getattr(a, "touches_db", False)))
        return _rc
    print("-" * 74)
    print("DELIVERY_DIR=%s" % ddir)
    print("MANIFEST_SHA256=%s" % extra)
    code, detail = verify(rid)
    print("SELF_VERIFY=%s" % ("PASS" if code == 0 else "FAIL"))
    print(detail)
    if code == 0:
        _sub_add(fp, a.root, rid, L.PASS)
        _link_record(rid, link, {"fp": fp, "state": "CLOSED_PASS", "verdict": "PASS"})
        link["state"] = "CLOSED_PASS"
        _link_save(rid, link)
        print("FIXLOOP_STATE=CLOSED_PASS —— 这条链走完了，交付目录已由控制器写一次。")
    else:
        _sub_add(fp, a.root, rid, L.FAIL, "交付自核不过")
        _link_record(rid, link, {"fp": fp, "state": "NEEDS_FIX", "verdict": "FAIL",
                                 "reasons": ["交付自核不过：" + str(detail)[:200]]})
        link["state"] = "NEEDS_FIX"
        _link_save(rid, link)
        print("待修单方向：交付目录和台账对不上，见上面核不过的那几行。")
        # 自核不过就不是合格交付。撤掉控制器刚写的交付目录，再落失败结果；
        # 失败时允许改结果，因为此刻没有可保留的合格交付。
        shutil.rmtree(ddir, ignore_errors=True)
        _dump(base, a.root, rid, results, "verify", "", getattr(a, "task_type", None),
              trunc=getattr(a, "_trunc_ack", False), verdict=L.FAIL, exit_code=int(code),
              touches_db=bool(getattr(a, "touches_db", False)))
    print("RESULT_FILE=%s" % os.path.join(base, "workflow_result.json"))
    return code


# ---------------------------------------------------------------- 自测
def _fake_gate(gate, a, outdir):
    """假闸门：只看项目根下的 subject.txt 是不是 good。自测不碰真闸、不碰真库。"""
    os.makedirs(outdir, exist_ok=True)
    good = False
    try:
        with open(os.path.join(a.root, "subject.txt"), "r", encoding="utf-8") as f:
            good = f.read().strip() == "good"
    except Exception:
        good = False
    verdict = L.PASS if good else L.FAIL
    with open(os.path.join(outdir, "gate_result.json"), "w", encoding="utf-8") as f:
        json.dump({"verdict": verdict, "exit_code": 0 if good else 1}, f)
    return {"gate": gate, "verdict": verdict, "reasons": [] if good else ["样例不过"],
            "rc": 0 if good else 1, "file_verdict": verdict,
            "exit_code": 0 if good else 1}


def selftest():
    import tempfile

    global RUN_GATE, CHECK_PREFLIGHT, CHECK_INTEGRITY, LOAD_PERMIT, DELIVERY_ROOT, STAGING_ROOT, \
        RUNS_ROOT, VERIFY_ROOT, LEDGER, SUBLEDGER, LINK_ROOT, LEDGER_ANCHOR, FINGERPRINT_LIMIT, \
        _CODE_STORE
    keep = (RUN_GATE, CHECK_PREFLIGHT, CHECK_INTEGRITY, LOAD_PERMIT,
            DELIVERY_ROOT, STAGING_ROOT, RUNS_ROOT, VERIFY_ROOT, LEDGER, SUBLEDGER, LINK_ROOT,
            LEDGER_ANCHOR, FINGERPRINT_LIMIT, I.ANCHOR, I.ANCHOR_DIR, LC.MERGED_ANCHOR,
            _CODE_STORE)
    d = tempfile.mkdtemp(prefix="wf_")
    # 自测里 run() 会触发 _snapshot_code：落版指到本次临时仓，真实 code_versions 一字节不写
    real_store = _CODE_STORE
    real_index = os.path.join(real_store, "gates", "index.json")
    real_sha0 = _sha(real_index) if os.path.isfile(real_index) else None
    tmp_store = os.path.join(d, "_code_versions")
    _CODE_STORE = tmp_store
    DELIVERY_ROOT = os.path.join(d, "delivery")
    STAGING_ROOT = os.path.join(d, "staging")
    RUNS_ROOT = os.path.join(d, "runs")
    VERIFY_ROOT = os.path.join(d, "verify")
    LEDGER = os.path.join(d, "workflow_ledger.json")
    SUBLEDGER = os.path.join(d, "workflow_submissions.json")
    LINK_ROOT = os.path.join(d, "workflow_link")
    LEDGER_ANCHOR = os.path.join(d, "anchor", "ledger_anchor.json")
    # 合并外锚也放临时目录：自测绝不写真实外锚（真实外锚只能由人重签后更新）
    I.ANCHOR = os.path.join(d, "anchor", "integrity_anchor.json")
    I.ANCHOR_DIR = os.path.dirname(I.ANCHOR)
    LC.MERGED_ANCHOR = I.ANCHOR
    AS.set_manifest(I.manifest_sha(), len(I.compute()[0]), path=I.ANCHOR)
    def _fake_permit(a):
        tt = getattr(a, "task_type", None) or "code"
        tdb = bool(getattr(a, "touches_db", False))
        return True, tt, tdb, "自测：凭证声明 %s / touches_db=%s" % (tt, tdb), "<自测凭证>"

    RUN_GATE = _fake_gate
    CHECK_INTEGRITY = lambda: (True, ["自测：签名校验放行，不算真签"])
    LOAD_PERMIT = _fake_permit
    CHECK_PREFLIGHT = lambda root, outfile: (True, "PREFLIGHT=PASS（自测假预检）")

    def mkenv(tag, subject="good", staging=True, rid=None):
        root = os.path.join(d, tag, "root")
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, "subject.txt"), "w", encoding="utf-8") as f:
            f.write(subject)
        # 新规：草稿区只能落在 STAGING_ROOT/<run_id>，执行方不许自选位置
        st = os.path.join(STAGING_ROOT, rid or ("R_" + tag))
        if staging:
            os.makedirs(st, exist_ok=True)
            with open(os.path.join(st, "成品.md"), "w", encoding="utf-8") as f:
                f.write("# 成品\n真的内容\n")
        tgt = os.path.join(d, tag, "target")
        os.makedirs(tgt, exist_ok=True)
        return root, st, tgt

    def mkargs(root, st, tgt, **kw):
        base = {"root": root, "run_dir": os.path.join(root, "run"), "task": "任务卡",
                "target": [tgt], "receipt": "回执.md", "doc": "引用.md",
                "repo": root, "cards_manifest": "cards.json", "card_root": None,
                "db": [], "staging": st, "force": False, "require_target": True,
                "task_type": "code", "touches_db": False, "force_reason": "",
                "max_attempts": 3, "resume": False}
        base.update(kw)
        return type("A", (), base)()

    def full(tag, subject="good", staging=True):
        root, st, tgt = mkenv(tag, subject, staging)
        rid = "R_" + tag
        code = run(mkargs(root, st, tgt), run_id=rid)
        return rid, code, os.path.join(DELIVERY_ROOT, rid), os.path.join(RUNS_ROOT, rid)

    def case_full_pass():
        rid, code, ddir, base = full("fullpass")
        ok = code == 0 and os.path.isfile(os.path.join(ddir, "delivery_manifest.json")) \
            and os.path.isfile(os.path.join(ddir, "成品.md"))
        return "PASS" if ok else "FAIL(退出码 %s)" % code

    def case_gate_fail():
        rid, code, ddir, base = full("gatefail", subject="bad")
        return "PASS" if code == 1 and not os.path.exists(ddir) else "FAIL(%s,交付目录存在=%s)" % (
            code, os.path.exists(ddir))

    def case_missing_target():
        root, st, tgt = mkenv("nomat")
        code = run(mkargs(root, st, tgt, target=[]), run_id="R_nomat")
        ddir = os.path.join(DELIVERY_ROOT, "R_nomat")
        return "PASS" if code == 3 and not os.path.exists(ddir) else "FAIL(%s)" % code

    def case_preflight_block():
        global CHECK_PREFLIGHT
        old = CHECK_PREFLIGHT
        CHECK_PREFLIGHT = lambda root, outfile: (False, "PREFLIGHT=BLOCK（自测假预检）")
        try:
            root, st, tgt = mkenv("pffail")
            code = run(mkargs(root, st, tgt), run_id="R_pffail")
            ddir = os.path.join(DELIVERY_ROOT, "R_pffail")
            return "PASS" if code == 1 and not os.path.exists(ddir) else "FAIL(%s)" % code
        finally:
            CHECK_PREFLIGHT = old

    def case_delete_delivery_file():
        rid, code, ddir, base = full("delfile")
        os.remove(os.path.join(ddir, "成品.md"))
        vc, _ = verify(rid)
        return "PASS" if vc == 1 else "FAIL(核过=%s)" % vc

    def case_modify_byte():
        rid, code, ddir, base = full("modbyte")
        with open(os.path.join(ddir, "成品.md"), "a", encoding="utf-8") as f:
            f.write("x")
        vc, _ = verify(rid)
        return "PASS" if vc == 1 else "FAIL(核过=%s)" % vc

    def case_delete_pipeline():
        rid, code, ddir, base = full("delpipe")
        cand = sorted(glob.glob(os.path.join(base, "start", "*", "*_result.json")))
        if not cand:
            return "NOFILE"
        os.remove(cand[0])
        vc, _ = verify(rid)
        return "PASS" if vc == 1 else "FAIL(核过=%s)" % vc

    def case_staging_outside():
        root, _st, tgt = mkenv("stout")
        bad = os.path.join(d, "自己挑的地方")
        code = run(mkargs(root, bad, tgt), run_id="R_stout")
        ddir = os.path.join(DELIVERY_ROOT, "R_stout")
        return "PASS" if code == 3 and not os.path.exists(ddir) else "FAIL(%s,交付=%s)" % (
            code, os.path.exists(ddir))

    def case_run_id_reuse():
        rid, code1, ddir, base = full("reuse")
        root2, st2, tgt2 = mkenv("reuse", rid=rid)
        code2 = run(mkargs(root2, st2, tgt2), run_id=rid)
        return "PASS" if code1 == 0 and code2 == 3 else "FAIL(首跑=%s,复用=%s)" % (code1, code2)

    def case_force_no_reason():
        rid, code1, ddir, base = full("forceless")
        root2, st2, tgt2 = mkenv("forceless", rid=rid)
        code2 = run(mkargs(root2, st2, tgt2, force=True), run_id=rid)
        return "PASS" if code2 == 3 else "FAIL(无理由 force=%s)" % code2

    def case_unknown_task_type():
        root, st, tgt = mkenv("badtype")
        code = run(mkargs(root, st, tgt, task_type="随便写的"), run_id="R_badtype")
        ddir = os.path.join(DELIVERY_ROOT, "R_badtype")
        return "PASS" if code == 3 and not os.path.exists(ddir) else "FAIL(%s)" % code

    def case_no_old_delivery():
        rid, code1, ddir, base = full("keepold")
        if code1 != 0:
            return "FAIL(首跑就没成 %s)" % code1
        root2, st2, tgt2 = mkenv("keepold", subject="bad", rid=rid)
        code2 = run(mkargs(root2, st2, tgt2, force=True, force_reason="自测：故意让它失败，验旧稿不继承"),
                    run_id=rid)
        still = os.path.exists(os.path.join(ddir, "成品.md"))
        return "PASS" if code2 == 1 and not still else "FAIL(二跑=%s,旧稿还在=%s)" % (code2, still)

    def case_bind_handmade():
        good_sf = {"a.md": "a" * 64}
        good = {"files": dict(good_sf), "staging_files": dict(good_sf),
                "staging_sha256": _dict_sha(good_sf)}
        ok1, _ = _check_artifact_binding(good)
        bad_edit = dict(good, staging_files={"a.md": "b" * 64})
        ok2, _ = _check_artifact_binding(bad_edit)
        no_sf = {"files": dict(good_sf)}
        ok3, _ = _check_artifact_binding(no_sf)
        extra = {"files": {"a.md": "a" * 64, "偷偷加的.md": "c" * 64},
                 "staging_files": dict(good_sf),
                 "staging_sha256": _dict_sha(good_sf)}
        ok4, _ = _check_artifact_binding(extra)
        allok = ok1 and not ok2 and not ok3 and not ok4
        return "PASS" if allok else "FAIL(正常=%s,改草稿=%s,无草稿=%s,多文件=%s)" % (
            ok1, ok2, ok3, ok4)

    def case_bind_real_manifest():
        rid, code, ddir, base = full("bindreal")
        if code != 0:
            return "FAIL(首跑就没成 %s)" % code
        with open(os.path.join(ddir, "delivery_manifest.json"), "r", encoding="utf-8") as f:
            man = json.load(f)
        ok0, _ = _check_artifact_binding(man)
        k = sorted(man["files"])[0]
        man2 = json.loads(json.dumps(man))
        man2["files"][k] = "0" * 64
        ok1, _ = _check_artifact_binding(man2)
        man3 = json.loads(json.dumps(man))
        man3["staging_files"][k] = "1" * 64
        ok2, _ = _check_artifact_binding(man3)
        return "PASS" if ok0 and not ok1 and not ok2 else "FAIL(原件=%s,改交付=%s,改草稿=%s)" % (
            ok0, ok1, ok2)

    def _stage(rid, body="# 成品\n真的内容\n"):
        """按 run_id 建草稿区（唯一入口只认 STAGING_ROOT/<run_id>）。"""
        st = os.path.join(STAGING_ROOT, rid)
        os.makedirs(st, exist_ok=True)
        with open(os.path.join(st, "成品.md"), "w", encoding="utf-8") as f:
            f.write(body)
        return st

    def case_dup_submit():
        """一个字不改，原样再推一遍：必须拒，而且要用 4 这个码。"""
        root, _st, tgt = mkenv("dup", subject="bad", rid="R_dup1")
        c1 = run(mkargs(root, _stage("R_dup1"), tgt), run_id="R_dup1")
        c2 = run(mkargs(root, _stage("R_dup2"), tgt), run_id="R_dup2")
        return "PASS" if (c1 == 1 and c2 == 4) else "FAIL(首推=%s,二推=%s)" % (c1, c2)

    def case_changed_pass():
        """改了一个字再推：必须放行重跑，而且真能改到通过。"""
        root, _st, tgt = mkenv("chg", subject="bad", rid="R_chg1")
        c1 = run(mkargs(root, _stage("R_chg1"), tgt), run_id="R_chg1")
        with open(os.path.join(root, "subject.txt"), "w", encoding="utf-8") as f:
            f.write("good")
        c2 = run(mkargs(root, _stage("R_chg2"), tgt), run_id="R_chg2")
        return "PASS" if (c1 == 1 and c2 == 0) else "FAIL(首推=%s,改后=%s)" % (c1, c2)

    def case_lock_after_max():
        """试到上限锁死；锁死之后连改过的也不放行。"""
        root, _st, tgt = mkenv("lock", subject="bad", rid="R_lock")
        st = _stage("R_lock")
        c1 = run(mkargs(root, st, tgt, max_attempts=2), run_id="R_lock")
        with open(os.path.join(root, "subject.txt"), "w", encoding="utf-8") as f:
            f.write("bad2")
        c2 = run(mkargs(root, st, tgt, max_attempts=2), run_id="R_lock")
        with open(os.path.join(root, "subject.txt"), "w", encoding="utf-8") as f:
            f.write("good")
        c3 = run(mkargs(root, st, tgt, max_attempts=2), run_id="R_lock")
        return "PASS" if (c1 == 1 and c2 == 2 and c3 == 2) else \
            "FAIL(%s,%s,%s)" % (c1, c2, c3)

    def case_unlock_with_reason():
        """锁死之后：不带理由解不开，带理由才放行。"""
        root, _st, tgt = mkenv("unl", subject="bad", rid="R_unl")
        st = _stage("R_unl")
        c1 = run(mkargs(root, st, tgt, max_attempts=1), run_id="R_unl")
        u0 = unlock("R_unl", "")
        u1 = unlock("R_unl", "自测：已经改过盘上的东西，再给一次机会")
        with open(os.path.join(root, "subject.txt"), "w", encoding="utf-8") as f:
            f.write("good")
        c2 = run(mkargs(root, _stage("R_unl"), tgt, max_attempts=1), run_id="R_unl")
        return "PASS" if (c1 == 2 and u0 == 3 and u1 == 0 and c2 == 0) else \
            "FAIL(锁=%s,无理由=%s,有理由=%s,再跑=%s)" % (c1, u0, u1, c2)

    def case_ticket_written():
        """不通过必须留下人话待修单，不是只打印一行驳回。"""
        root, _st, tgt = mkenv("tk", subject="bad", rid="R_tk")
        c1 = run(mkargs(root, _stage("R_tk"), tgt), run_id="R_tk")
        base = os.path.join(RUNS_ROOT, "R_tk")
        md = os.path.join(base, "NEXT_MUST_FIX.md")
        js = os.path.join(base, "fix_ticket.json")
        return "PASS" if (c1 == 1 and os.path.isfile(md) and os.path.isfile(js)) else \
            "FAIL(%s,md=%s,json=%s)" % (c1, os.path.isfile(md), os.path.isfile(js))

    def case_permit_decl():
        """开工凭证：没有 / 缺字段 / 与命令行不一致 → 全拒；一致才放行。"""
        r = os.path.join(d, "permit", "root")
        os.makedirs(os.path.join(r, "任务卡"), exist_ok=True)
        pa = mkargs(r, os.path.join(STAGING_ROOT, "R_permit"),
                    os.path.join(d, "permit", "t"))

        # 凭证新契约：除类型/动库外还必须写 run_id 与 issuer。
        # 这里补的是「造数据」，判据与断言一个字没动。
        rid_t = getattr(pa, "_permit_rid", "") or getattr(pa, "run_id", "") or "R_permit"

        def write(obj):
            full = {"run_id": rid_t, "issuer": "<签名人>"}
            full.update(obj)
            with open(os.path.join(r, "任务卡", PERMIT_NAME), "w", encoding="utf-8") as f:
                json.dump(full, f, ensure_ascii=False)

        ok0 = _permit_decl(pa)[0]
        write({"touches_db": False})
        ok1 = _permit_decl(pa)[0]
        write({"task_type": "code"})
        ok2 = _permit_decl(pa)[0]
        write({"task_type": "document", "touches_db": False})
        ok3 = _permit_decl(pa)[0]
        write({"task_type": "code", "touches_db": False})
        ok4, tt4, tdb4, _w, _p = _permit_decl(pa)
        write({"task_type": "code", "touches_db": True})
        ok5 = _permit_decl(pa)[0]
        allok = (not ok0) and (not ok1) and (not ok2) and (not ok3) \
            and ok4 and tt4 == "code" and tdb4 is False and (not ok5)
        return "PASS" if allok else (
            "FAIL(无证=%s,缺类型=%s,缺动库=%s,改类型=%s,一致=%s,动库不一致=%s)"
            % (ok0, ok1, ok2, ok3, ok4, ok5))

    def case_anchor_outside():
        """外锚落在执行区里 → 拒；在项目之外 → 过。"""
        old = I.ANCHOR
        try:
            I.ANCHOR = os.path.join(DELIVERY_ROOT, "_锚", "integrity_anchor.json")
            ok1, _ = _anchor_ok(os.path.join(d, "x"))
            I.ANCHOR = os.path.join(HERE, "integrity_anchor.json")
            ok2, _ = _anchor_ok(os.path.join(d, "x"))
            I.ANCHOR = os.path.join(d, "外面", "integrity_anchor.json")
            ok3, _ = _anchor_ok(os.path.join(d, "x"))
        finally:
            I.ANCHOR = old
        return "PASS" if ((not ok1) and (not ok2) and ok3) else (
            "FAIL(交付区=%s,闸门目录=%s,区外=%s)" % (ok1, ok2, ok3))

    def case_state_broken():
        """link / 台账被删或读不了 → 停下（退出码 3），不许当成新链或空账。"""
        rid, code, ddir, base = full("stbroken")
        if code != 0:
            return "FAIL(首跑就没成 %s)" % code
        keep_sub = ""
        if os.path.isfile(SUBLEDGER):
            with open(SUBLEDGER, "r", encoding="utf-8") as f:
                keep_sub = f.read()
        os.remove(SUBLEDGER)
        root2, st2, tgt2 = mkenv("stb2", rid="R_stb2")
        try:
            c_sub = run(mkargs(root2, st2, tgt2), run_id="R_stb2")
        finally:
            with open(SUBLEDGER, "w", encoding="utf-8") as f:
                f.write(keep_sub)
        lp = _link_path(rid)
        if os.path.isfile(lp):
            os.remove(lp)
        c_link = run(mkargs(root2, os.path.join(STAGING_ROOT, rid), tgt2,
                            force=True, force_reason="自测：验 link 被删"), run_id=rid)
        return "PASS" if (c_sub == 3 and c_link == 3) else \
            "FAIL(台账删=%s,link删=%s)" % (c_sub, c_link)

    def case_deep_and_many():
        """400 文件上限与深度 3 截断取消后：第 401 个文件、第 5 层目录的改动都看得出来。"""
        root = os.path.join(d, "big", "root")
        os.makedirs(root, exist_ok=True)
        for i in range(405):
            with open(os.path.join(root, "f%03d.txt" % i), "w", encoding="utf-8") as f:
                f.write("x")
        deep = os.path.join(root, "a", "b", "c", "d", "e")
        os.makedirs(deep, exist_ok=True)
        dp = os.path.join(deep, "deep.txt")
        with open(dp, "w", encoding="utf-8") as f:
            f.write("1")
        a0 = mkargs(root, os.path.join(STAGING_ROOT, "R_big"), os.path.join(d, "big", "t"))
        fp0, _i0 = submission_fingerprint(a0)
        with open(dp, "w", encoding="utf-8") as f:
            f.write("2")
        fp1, _i1 = submission_fingerprint(a0)
        with open(os.path.join(root, "f050.txt"), "w", encoding="utf-8") as f:
            f.write("y")
        fp2, _i2 = submission_fingerprint(a0)
        return "PASS" if (fp0 != fp1 and fp1 != fp2) else \
            "FAIL(深层没变化=%s,第50个没变化=%s)" % (fp0 == fp1, fp1 == fp2)

    def case_run_dir_product():
        """运行目录里的真实产物要进指纹；workflow 自己写的待修单/报告不进。"""
        root = os.path.join(d, "rd", "root")
        rd = os.path.join(root, "run")
        os.makedirs(rd, exist_ok=True)
        with open(os.path.join(root, "subject.txt"), "w", encoding="utf-8") as f:
            f.write("bad")
        a0 = mkargs(root, os.path.join(STAGING_ROOT, "R_rd"), os.path.join(d, "rd", "t"),
                    run_dir=rd)
        fp0, _i = submission_fingerprint(a0)
        with open(os.path.join(rd, "fix_ticket.json"), "w", encoding="utf-8") as f:
            json.dump({"open_count": 1}, f)
        with open(os.path.join(rd, "repair_report.json"), "w", encoding="utf-8") as f:
            json.dump({"status": "no_change"}, f)
        fp1, _i = submission_fingerprint(a0)
        with open(os.path.join(rd, "客户补充材料.md"), "w", encoding="utf-8") as f:
            f.write("补上材料")
        fp2, _i = submission_fingerprint(a0)
        return "PASS" if (fp0 == fp1 and fp1 != fp2) else \
            "FAIL(自己产物影响了=%s,真实产物没影响=%s)" % (fp0 != fp1, fp1 == fp2)

    def case_anchor_param():
        """--anchor 要真的被用来判位置：指到项目外才过，指到项目里就拒。"""
        keep_a = (I.ANCHOR, I.ANCHOR_DIR)
        try:
            I.set_anchor(os.path.join(d, "_锚", "integrity_anchor.json"))
            ok1, _ = _anchor_ok(os.path.join(d, "proj"))
            I.set_anchor(os.path.join(d, "proj", "锚.json"))
            ok2, _ = _anchor_ok(os.path.join(d, "proj"))
        finally:
            I.ANCHOR, I.ANCHOR_DIR = keep_a
        return "PASS" if (ok1 and not ok2) else "FAIL(区外=%s,项目内=%s)" % (ok1, ok2)

    def case_trunc_hard_fail():
        """项目根文件数撞上覆盖上限 → 硬失败退出 3，不出交付、不判重。"""
        global FINGERPRINT_LIMIT
        root, st, tgt = mkenv("trunc")
        for i in range(14):
            with open(os.path.join(root, "m%02d.txt" % i), "w", encoding="utf-8") as f:
                f.write("x")
        keep_cap = FINGERPRINT_LIMIT
        FINGERPRINT_LIMIT = 5
        try:
            code = run(mkargs(root, st, tgt), run_id="R_trunc")
        finally:
            FINGERPRINT_LIMIT = keep_cap
        ddir = os.path.join(DELIVERY_ROOT, "R_trunc")
        return "PASS" if code == 3 and not os.path.exists(ddir) else "FAIL(%s)" % code

    def case_trunc_allow_override():
        """带 --allow-trunc 显式覆盖才放行（覆盖是写进报告的动作，不是默认放水）。"""
        global FINGERPRINT_LIMIT
        root, st, tgt = mkenv("trunc2")
        for i in range(14):
            with open(os.path.join(root, "m%02d.txt" % i), "w", encoding="utf-8") as f:
                f.write("x")
        keep_cap = FINGERPRINT_LIMIT
        FINGERPRINT_LIMIT = 5
        try:
            code = run(mkargs(root, st, tgt, allow_trunc=True), run_id="R_trunc2")
        finally:
            FINGERPRINT_LIMIT = keep_cap
        doc = {}
        try:
            with open(os.path.join(RUNS_ROOT, "R_trunc2", "workflow_result.json"),
                      "r", encoding="utf-8") as f:
                doc = json.load(f)
        except Exception:
            doc = {}
        noted = (doc.get("fingerprint_truncated") is True) and bool(doc.get("trunc_note"))
        return "PASS" if (code == 0 and noted) else \
            "FAIL(%s,覆盖没写进结果文件=%s)" % (code, not noted)

    def case_ledger_deleted():
        """交付台账被删 → 退出 3，不当成空账（外锚记着它还有条目）。"""
        rid, code, ddir, base = full("lgdel")
        if code != 0:
            return "SETUP_FAIL(%s)" % code
        with open(LEDGER, "rb") as f:
            backup = f.read()
        os.remove(LEDGER)
        root, st, tgt = mkenv("lgdel2")
        try:
            code2 = run(mkargs(root, st, tgt), run_id="R_lgdel2")
        finally:
            # 还原台账，后面的用例还要接着用它（这里测的是「删了就停」，不是「删了就废」）
            with open(LEDGER, "wb") as f:
                f.write(backup)
        return "PASS" if code2 == 3 else "FAIL(%s)" % code2

    def case_merged_anchor_head():
        """合并外锚里的台账链头被改 → verify 判不过（链头这一层真在核）。"""
        rid, code, ddir, base = full("anchh")
        if code != 0:
            return "SETUP_FAIL(%s)" % code
        dd = AS.load(I.ANCHOR)
        rec = (dd.get("ledgers") or {}).get(AS.key_of(LEDGER))
        if not isinstance(rec, dict):
            return "NOREC"
        rec["head"] = "0" * 64
        with open(I.ANCHOR, "w", encoding="utf-8") as f:
            json.dump(dd, f, ensure_ascii=False, indent=2)
        vc, _why = verify(rid)
        return "PASS" if vc == 1 else "FAIL(核过=%s)" % vc

    def case_verify_stable_outside_pipeline():
        """verify 结果不能写进已封存 pipeline；连续两次 verify 的文件哈希必须不变。"""
        rid, code, ddir, base = full("verstable")
        if code != 0:
            return "SETUP_FAIL(%s)" % code
        wr = os.path.join(base, "workflow_result.json")
        vp = os.path.join(VERIFY_ROOT, rid, "verify_result.json")
        if not os.path.isfile(wr) or not os.path.isfile(vp):
            return "MISSING_RESULT"
        if os.path.exists(os.path.join(base, "verify_result.json")):
            return "VERIFY_INSIDE_PIPELINE"
        wr0, vp0 = _sha(wr), _sha(vp)
        c1, _ = verify(rid)
        wr1, vp1 = _sha(wr), _sha(vp)
        c2, _ = verify(rid)
        wr2, vp2 = _sha(wr), _sha(vp)
        with open(os.path.join(ddir, "delivery_manifest.json"), "r", encoding="utf-8") as f:
            man = json.load(f)
        bound = (man.get("pipeline") or {}).get("workflow_result.json") == wr0
        good = (c1 == 0 and c2 == 0 and wr0 == wr1 == wr2
                and vp0 == vp1 == vp2 and bound)
        return "PASS" if good else (
            "FAIL(exit=%s/%s,wr=%s,vp=%s,bound=%s)"
            % (c1, c2, wr0 == wr1 == wr2, vp0 == vp1 == vp2, bound))

    def case_verify_write_failure_nonzero():
        """verify 结论写不进去时必须返回非零，不能只打印后仍报 PASS。"""
        global VERIFY_ROOT
        rid, code, _ddir, _base = full("vfwrite")
        if code != 0:
            return "SETUP_FAIL(%s)" % code
        old = VERIFY_ROOT
        blocker = os.path.join(d, "verify-root-is-a-file")
        with open(blocker, "w", encoding="utf-8") as f:
            f.write("block")
        try:
            VERIFY_ROOT = blocker
            vc, _detail = verify(rid)
        finally:
            VERIFY_ROOT = old
        return "PASS" if vc == 3 else "FAIL(without_write=%s)" % vc

    def case_g7_skip_wording():
        """code/touches_db=false 才能对 G7 写 SKIP，汇总只能说七闸 PASS、G7 不适用。"""
        rid, code, _ddir, base = full("g7wording")
        if code != 0:
            return "SETUP_FAIL(%s)" % code
        with open(os.path.join(base, "workflow_result.json"), "r", encoding="utf-8") as f:
            doc = json.load(f)
        g7 = [r for r in (doc.get("results") or []) if r.get("gate") == "g7_data"]
        want = "七个必过闸 PASS；G7 不适用（task_type=code、touches_db=false）"
        good = (doc.get("task_type") == "code" and doc.get("touches_db") is False
                and len(g7) == 1 and g7[0].get("verdict") == L.SKIP
                and doc.get("gate_summary") == want)
        return "PASS" if good else "FAIL(summary=%r,g7=%r)" % (
            doc.get("gate_summary"), g7)

    def case_code_store_isolated():
        """上面所有 run() 的落版只进临时仓：临时仓有版本，真实版本仓索引字节不变。"""
        tmp_index = os.path.join(tmp_store, "gates", "index.json")
        n_tmp = 0
        try:
            with open(tmp_index, "r", encoding="utf-8") as f:
                n_tmp = len(json.load(f).get("versions") or [])
        except Exception:
            n_tmp = 0
        real_sha1 = _sha(real_index) if os.path.isfile(real_index) else None
        good = (_CODE_STORE == tmp_store and n_tmp > 0 and real_sha1 == real_sha0)
        return "PASS" if good else "FAIL(落版指向临时=%s,临时仓版本=%d,真实索引被改=%s)" % (
            _CODE_STORE == tmp_store, n_tmp, real_sha1 != real_sha0)

    # ---------- G21-1 返工续跑：--resume 只沿用失败点之前的可信前缀 ----------
    rg_calls = []

    def _rg_gate(fail_set=(), ns_set=()):
        """按门名定点判结果的替身闸：只写一份 gate_result.json，形状与真闸一致。"""
        def fn(gate, a, outdir):
            rg_calls.append(gate)
            os.makedirs(outdir, exist_ok=True)
            if gate in ns_set:
                v, ec = L.NOT_SETUP, 1
            elif gate in fail_set:
                v, ec = L.FAIL, 1
            else:
                v, ec = L.PASS, 0
            with open(os.path.join(outdir, "gate_result.json"), "w", encoding="utf-8") as f:
                json.dump({"verdict": v, "exit_code": ec}, f)
            return {"gate": gate, "verdict": v,
                    "reasons": [] if v == L.PASS else ["自测：%s 定点判 %s" % (gate, v)],
                    "rc": 0 if ec == 0 else 1, "file_verdict": v, "exit_code": ec}
        return fn

    def _fix(tgt, body="补上材料"):
        with open(os.path.join(tgt, "fix.txt"), "w", encoding="utf-8") as f:
            f.write(body)

    def _state_of(rid):
        with open(os.path.join(RUNS_ROOT, rid, "state.json"), "r", encoding="utf-8") as f:
            return json.load(f)

    def _save_state(rid, doc):
        doc["state_sha256"] = _state_sha(doc)
        with open(os.path.join(RUNS_ROOT, rid, "state.json"), "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)

    def case_resume_pass_fail_fix():
        """G21-1①：PASS→FAIL→修材料→--resume：门1不重跑，门2重判 PASS，后续自动跑完。"""
        global RUN_GATE
        rid = "R_G21a"
        rg_calls.clear()
        RUN_GATE = _rg_gate({"g5_flow"})
        try:
            root, st, tgt = mkenv("g21a", rid=rid)
            c1 = run(mkargs(root, st, tgt), run_id=rid)
            _fix(tgt)
            rg_calls.clear()
            RUN_GATE = _rg_gate()
            c2 = run(mkargs(root, st, tgt, resume=True), run_id=rid)
        finally:
            RUN_GATE = _fake_gate
        ddir = os.path.join(DELIVERY_ROOT, rid)
        doc = _state_of(rid)
        good = (c1 == 1 and c2 == 0 and "g2_repo" not in rg_calls
                and rg_calls[:2] == ["g5_flow", "g1_start"]
                and doc.get("status") == "DONE"
                and os.path.isfile(os.path.join(ddir, "delivery_manifest.json")))
        return "PASS" if good else "FAIL(c1=%s,c2=%s,calls=%s,state=%s,交付=%s)" % (
            c1, c2, rg_calls, doc.get("status"), os.path.exists(ddir))

    def case_resume_pass_not_setup_fix():
        """G21-1②：PASS→NOT_SETUP→补材料→--resume：PASS 前缀保留，NOT_SETUP 门重判。"""
        global RUN_GATE
        rid = "R_G21b"
        rg_calls.clear()
        RUN_GATE = _rg_gate(ns_set={"g5_flow"})
        try:
            root, st, tgt = mkenv("g21b", rid=rid)
            c1 = run(mkargs(root, st, tgt), run_id=rid)
            _fix(tgt)
            rg_calls.clear()
            RUN_GATE = _rg_gate()
            c2 = run(mkargs(root, st, tgt, resume=True), run_id=rid)
        finally:
            RUN_GATE = _fake_gate
        ddir = os.path.join(DELIVERY_ROOT, rid)
        doc = _state_of(rid)
        good = (c1 == 8 and c2 == 0 and "g2_repo" not in rg_calls
                and rg_calls[:2] == ["g5_flow", "g1_start"]
                and doc.get("status") == "DONE"
                and os.path.isfile(os.path.join(ddir, "delivery_manifest.json")))
        return "PASS" if good else "FAIL(c1=%s,c2=%s,calls=%s,state=%s,交付=%s)" % (
            c1, c2, rg_calls, doc.get("status"), os.path.exists(ddir))

    def case_resume_ignores_pass_after_fail():
        """G21-1③：FAIL 点后面人为塞一条 PASS，也不许越过失败点沿用。"""
        global RUN_GATE
        rid = "R_G21c"
        rg_calls.clear()
        RUN_GATE = _rg_gate({"g5_flow"})
        try:
            root, st, tgt = mkenv("g21c", rid=rid)
            c1 = run(mkargs(root, st, tgt), run_id=rid)
            doc = _state_of(rid)
            doc["entries"].append({
                "key": "start::g1_start",
                "result": {"gate": "g1_start", "verdict": L.PASS, "reasons": [],
                           "rc": 0, "file_verdict": L.PASS, "exit_code": 0},
                "evidence": {"relpath": "", "sha256": "", "verdict": L.PASS, "exit_code": 0}})
            _save_state(rid, doc)
            _fix(tgt)
            rg_calls.clear()
            RUN_GATE = _rg_gate()
            c2 = run(mkargs(root, st, tgt, resume=True), run_id=rid)
        finally:
            RUN_GATE = _fake_gate
        ddir = os.path.join(DELIVERY_ROOT, rid)
        doc2 = _state_of(rid)
        keys = [e.get("key") for e in (doc2.get("entries") or [])]
        good = (c1 == 1 and c2 == 0 and rg_calls[:2] == ["g5_flow", "g1_start"]
                and keys.count("start::g1_start") == 1
                and os.path.isfile(os.path.join(ddir, "delivery_manifest.json")))
        return "PASS" if good else "FAIL(c1=%s,c2=%s,calls=%s,keys=%s)" % (c1, c2, rg_calls, keys)

    def case_resume_tamper_prefix_untrusted():
        """G21-1④：篡改 FAIL 之前的 PASS 证据 → 仍 RESUME=UNTRUSTED，退出 7，不出交付。"""
        global RUN_GATE
        rid = "R_G21d"
        rg_calls.clear()
        RUN_GATE = _rg_gate({"g5_flow"})
        try:
            root, st, tgt = mkenv("g21d", rid=rid)
            c1 = run(mkargs(root, st, tgt), run_id=rid)
            doc = _state_of(rid)
            e = [x for x in doc.get("entries") or [] if x.get("key") == "start::g2_repo"][0]
            p = os.path.join(RUNS_ROOT, rid,
                             (e["evidence"]["relpath"] or "").replace("/", os.sep))
            with open(p, "w", encoding="utf-8") as f:
                f.write('{"verdict": "FAIL", "exit_code": 1}')
            _fix(tgt)
            rg_calls.clear()
            RUN_GATE = _rg_gate()
            c2 = run(mkargs(root, st, tgt, resume=True), run_id=rid)
        finally:
            RUN_GATE = _fake_gate
        ddir = os.path.join(DELIVERY_ROOT, rid)
        good = (c1 == 1 and c2 == 7 and rg_calls == [] and not os.path.exists(ddir))
        return "PASS" if good else "FAIL(c1=%s,c2=%s,calls=%s,交付=%s)" % (
            c1, c2, rg_calls, os.path.exists(ddir))

    def case_resume_skip_prefix():
        """G21-1⑤：document 类型的 g3a_commit 是合法 SKIP：前缀保留不重跑。"""
        global RUN_GATE
        rid = "R_G21e"
        rg_calls.clear()
        RUN_GATE = _rg_gate({"g3b_ref"})
        try:
            root, st, tgt = mkenv("g21e", rid=rid)
            c1 = run(mkargs(root, st, tgt, task_type="document"), run_id=rid)
            doc1 = _state_of(rid)
            k1 = [e.get("key") for e in (doc1.get("entries") or [])]
            _fix(tgt)
            rg_calls.clear()
            RUN_GATE = _rg_gate()
            c2 = run(mkargs(root, st, tgt, task_type="document", resume=True), run_id=rid)
        finally:
            RUN_GATE = _fake_gate
        ddir = os.path.join(DELIVERY_ROOT, rid)
        doc2 = _state_of(rid)
        skip_e = [e for e in (doc2.get("entries") or [])
                  if e.get("key") == "submit::g3a_commit"]
        good = (c1 == 1 and c2 == 0
                and "submit::g3a_commit" in k1
                and "g3a_commit" not in rg_calls
                and rg_calls[:2] == ["g3b_ref", "g4_current"]
                and len(skip_e) == 1 and (skip_e[0].get("result") or {}).get("verdict") == L.SKIP
                and os.path.isfile(os.path.join(ddir, "delivery_manifest.json")))
        return "PASS" if good else "FAIL(c1=%s,c2=%s,keys1=%s,calls=%s,skip=%s)" % (
            c1, c2, k1, rg_calls, [(e.get("result") or {}).get("verdict") for e in skip_e])

    def case_resume_rejects_bad_skip_prefix():
        """必过闸被写成 SKIP 不算合法跳过：裁剪时判不合法 → RESUME=UNTRUSTED 退出 7。"""
        rid = "R_G21f"
        r_skip = {"gate": "g2_repo", "verdict": L.SKIP, "reasons": [], "rc": 0,
                  "file_verdict": L.SKIP, "exit_code": 0}
        ev = {"relpath": "start/02_g2_repo/gate_result.json", "sha256": "0" * 64,
              "verdict": L.SKIP, "exit_code": 0}
        state = {"spec": "workflow-state/1", "run_id": rid, "root": "x", "status": "RUNNING",
                 "entries": [{"key": "start::g2_repo", "result": r_skip, "evidence": ev}],
                 "binding": {}}
        trimmed, info = _trim_resume_to_trusted_prefix(state, ["g2_repo", "g5_flow"])
        ok = (bool(info["bad"]) and trimmed is None)
        return "PASS" if ok else "FAIL(bad=%s,trimmed=%s)" % (info["bad"], bool(trimmed))

    cases = [
        ("手工造清单：缺草稿区 / 改草稿栏 / 交付偷加文件 → 全拦", "PASS", case_bind_handmade),
        ("真清单：改交付文件哈希、改草稿栏哈希 → 全拦", "PASS", case_bind_real_manifest),
        ("料齐、四段全过 → 交付目录生成且自核通过", "PASS", case_full_pass),
        ("某一块闸不 PASS → 不出交付目录", "PASS", case_gate_fail),
        ("缺 target → 断料退出 3，不出交付目录", "PASS", case_missing_target),
        ("preflight 拦 → 不出交付目录", "PASS", case_preflight_block),
        ("交付区删一个文件 → 核不过", "PASS", case_delete_delivery_file),
        ("交付区改一个字节 → 核不过", "PASS", case_modify_byte),
        ("删掉阶段结果文件 → 核不过", "PASS", case_delete_pipeline),
        ("草稿区自己挑位置 → 拒（退出码 3，不出交付）", "PASS", case_staging_outside),
        ("run_id 复用 → 拒（退出码 3）", "PASS", case_run_id_reuse),
        ("--force 不给理由 → 拒（退出码 3）", "PASS", case_force_no_reason),
        ("任务类型乱写 → 拒（退出码 3，不出交付）", "PASS", case_unknown_task_type),
        ("重做但这次失败 → 旧交付不被继承", "PASS", case_no_old_delivery),
        ("一个字不改原样再推 → 同指纹拒（退出码 4）", "PASS", case_dup_submit),
        ("盘上真改了一个字 → 放行，且能改到通过", "PASS", case_changed_pass),
        ("试到上限 → 锁死；锁死后连改过的也不放行", "PASS", case_lock_after_max),
        ("锁死后解锁：无理由被拒、有理由才放行", "PASS", case_unlock_with_reason),
        ("不通过留下人话待修单（md + json 都在）", "PASS", case_ticket_written),
        ("开工凭证：没有 / 缺字段 / 与命令行不一致 → 全拒，一致才放行", "PASS", case_permit_decl),
        ("外锚落在交付区或闸门目录 → 拒；在项目之外 → 过", "PASS", case_anchor_outside),
        ("link 或防重推台账被删 → 停下（退出码 3），不当成新链/空账", "PASS", case_state_broken),
        ("401 个文件 + 第 5 层目录的改动都能进指纹（不再静默截断）", "PASS", case_deep_and_many),
        ("run_dir 内真实产物改变指纹、workflow 自己的产物不改变", "PASS", case_run_dir_product),
        ("--anchor 指到项目外才放行，指到项目里就拒", "PASS", case_anchor_param),
        ("指纹撞上覆盖上限 → 硬失败退出 3，不出交付", "PASS", case_trunc_hard_fail),
        ("带 --allow-trunc 显式覆盖才放行", "PASS", case_trunc_allow_override),
        ("交付台账被删 → 退出 3，不当成空账", "PASS", case_ledger_deleted),
        ("合并外锚链头被改 → verify 判不过", "PASS", case_merged_anchor_head),
        ("verify 结果在 pipeline 外，连跑两次哈希不变", "PASS", case_verify_stable_outside_pipeline),
        ("verify 结果写失败 → 返回非零，不只打印", "PASS", case_verify_write_failure_nonzero),
        ("code/touches_db=false：七闸 PASS，G7 写不适用而不是八闸全 PASS", "PASS", case_g7_skip_wording),
        ("自测落版只进临时版本仓：真实版本仓索引字节不变", "PASS", case_code_store_isolated),
        ("G21-1①：PASS→FAIL→修材料→--resume：门1不重跑、门2重判 PASS、后续跑完", "PASS", case_resume_pass_fail_fix),
        ("G21-1②：PASS→NOT_SETUP→补材料→--resume：前缀保留、该门重判", "PASS", case_resume_pass_not_setup_fix),
        ("G21-1③：FAIL 点后面人为塞 PASS 也不沿用，必须从 FAIL 门重跑", "PASS", case_resume_ignores_pass_after_fail),
        ("G21-1④：篡改 FAIL 之前的 PASS 证据 → RESUME=UNTRUSTED 退出 7", "PASS", case_resume_tamper_prefix_untrusted),
        ("G21-1⑤：document 的合法 SKIP 前缀保留；必过闸写 SKIP 判不合法", "PASS", case_resume_skip_prefix),
        ("G21-1⑥：必过闸被写成 SKIP 不算合法跳过 → 裁剪判不合法", "PASS", case_resume_rejects_bad_skip_prefix),
    ]

    print("=" * 74)
    print("WORKFLOW %s 自测：唯一入口 + 交付封条" % WORKFLOW_VERSION)
    print("=" * 74)
    ok = 0
    try:
        for name, want, fn in cases:
            try:
                got = fn()
            except Exception as e:
                got = "EXCEPTION:%s" % e
            good = (got == want)
            ok += 1 if good else 0
            print("[%s] %s（期望 %s，实得 %s）" % ("OK  " if good else "判错!", name, want, got))
    finally:
        RUN_GATE, CHECK_PREFLIGHT, CHECK_INTEGRITY, LOAD_PERMIT,\
            DELIVERY_ROOT, STAGING_ROOT, RUNS_ROOT, VERIFY_ROOT, LEDGER,\
            SUBLEDGER, LINK_ROOT, LEDGER_ANCHOR, FINGERPRINT_LIMIT,\
            I.ANCHOR, I.ANCHOR_DIR, LC.MERGED_ANCHOR, _CODE_STORE = keep
    restored = (_CODE_STORE == real_store)
    real_sha1 = _sha(real_index) if os.path.isfile(real_index) else None
    real_same = (real_sha1 == real_sha0)
    print("CODE_STORE_TMP=%s" % tmp_store)
    print("CODE_STORE_RESTORED=%s" % ("YES" if restored else "NO"))
    print("REAL_INDEX_SHA256=%s" % (real_sha1 or "(无)"))
    print("REAL_INDEX_UNCHANGED=%s" % ("YES" if real_same else "NO"))
    allok = (ok == len(cases)) and restored and real_same
    print("-" * 74)
    print("WORKFLOW_SELFTEST=%d/%d" % (ok, len(cases)))
    print("SELFTEST=%d/%d" % (ok, len(cases)))
    print("SELFTEST_RESULT=%s" % ("PASS" if allok else "FAIL"))
    return 0 if allok else 1


REPAIR_NESTED_ENV = "GATE_REPAIR_NESTED"


def _handoff_repair(a, rc):
    """判不过就把这一单交给返工循环：它叫人改、改完重判、到顶锁死。

    递归防护只有一条：返工循环起的子进程继承 GATE_REPAIR_NESTED=1，
    本函数见到这个标记立刻收手。所以套娃深度恒为 1，不会自我繁殖。
    """
    if os.environ.get(REPAIR_NESTED_ENV):
        print("已经在一层返工循环里跑，不再往下交（防递归）")
        return rc
    try:
        import repair_loop as RL
    except Exception as e:
        print("返工循环起不来（%s: %s）—— 这单停在待修单，人工接手"
              % (type(e).__name__, e))
        return rc
    print("这一轮判不过（退出码 %d），交给返工循环：执行体改完自动重判" % rc)
    rns = argparse.Namespace(
        root=a.root, run_id=a.run_id or "", run_dir=a.run_dir, task=a.task,
        target=a.target or [], receipt=a.receipt, doc=a.doc, repo=a.repo,
        cards_manifest=a.cards_manifest, card_root=a.card_root,
        db=a.db or [], task_type=a.task_type, touches_db=a.touches_db,
        max_attempts=a.max_attempts, max_rounds=3, timeout=1800,
        allow="", agent_cmd="", dry=bool(os.environ.get("GATE_REPAIR_DRY")),
        runs_root="", wf="", anchor=getattr(a, "anchor", "") or "", staging="")
    os.environ[REPAIR_NESTED_ENV] = "1"
    try:
        return RL.repair_run(rns)
    finally:
        os.environ.pop(REPAIR_NESTED_ENV, None)


def main():
    ap = argparse.ArgumentParser(description="唯一工作流入口：preflight→start→handoff→submit→close")
    ap.add_argument("cmd", choices=["run", "verify", "selftest", "unlock", "status"])
    ap.add_argument("--root", default=None)
    ap.add_argument("--run-dir", default=None)
    ap.add_argument("--permit", default=None,
                    help="开工凭证文件；给了就只认它"
                         "（默认 ROOT\\03_发送区\\<run_id>\\start_permission.json）")
    ap.add_argument("--task", default=None)
    ap.add_argument("--repo", default=None)
    ap.add_argument("--receipt", default=None)
    ap.add_argument("--doc", default=None)
    ap.add_argument("--card-root", default=None)
    ap.add_argument("--cards-manifest", default=None)
    ap.add_argument("--target", action="append", default=[])
    ap.add_argument("--db", action="append", default=[], help="收口要核的数据库文件")
    ap.add_argument("--staging", default=None)
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--task-type", default=None,
                    help="任务类型（开工时预先声明）：%s" % "、".join(TT.ALL_TYPES))
    ap.add_argument("--touches-db", action="store_true",
                    help="这次动到数据库/记忆：code 类型下 G7 也跟着必过")
    ap.add_argument("--force", action="store_true", help="重做：必须同时给 --force-reason")
    ap.add_argument("--force-reason", default="", help="为什么重做（记进台账，删不掉）")
    ap.add_argument("--resume", action="store_true",
                    help="从 state.json 断点接着跑（按停之后用）；"
                         "已完成且 PASS 的闸不重跑")
    ap.add_argument("--max-attempts", type=int, default=3,
                    help="这条链最多试几次，到上限锁死（默认 3）")
    ap.add_argument("--why", default="", help="unlock 时必须写：为什么这次能过")
    ap.add_argument("--anchor", default="",
                    help="外锚文件路径；副本目录必须指定，否则按相对路径算会算偏")
    ap.add_argument("--allow-trunc", dest="allow_trunc", action="store_true",
                    help="项目根文件数撞上指纹覆盖上限时，仍放行（默认硬失败退出 3）")
    ap.add_argument("--no-repair", dest="no_repair", action="store_true",
                    help="判一次就返回，不起返工循环（返工循环的子进程自动带这个）")
    a = ap.parse_args()
    if getattr(a, "anchor", ""):
        I.set_anchor(a.anchor)

    if a.cmd == "selftest":
        return selftest()

    if a.cmd == "status":
        return status(a.run_id)

    if a.cmd == "unlock":
        if not a.run_id:
            print("unlock 要 --run-id")
            return 3
        return unlock(a.run_id, a.why)

    if a.cmd == "verify":
        if not a.run_id:
            print("verify 要 --run-id")
            return 3
        code, detail = verify(a.run_id)
        print(detail)
        print("VERIFY=%s" % ("PASS" if code == 0 else "FAIL"))
        return code

    if not a.root:
        print("缺 --root")
        return 3
    if not a.task_type:
        print("缺 --task-type（%s）—— 任务类型必须在开工时预先声明" % "、".join(TT.ALL_TYPES))
        return 3
    a.require_target = True
    rc = run(a)
    if rc == 0 or a.no_repair:
        return rc
    return _handoff_repair(a, rc)


if __name__ == "__main__":
    import _lib as L
    sys.exit(L.main_guard(main, "workflow"))
