# -*- coding: utf-8 -*-
"""agent_adapter.py —— 把一张待修单交给执行体（AI 命令行），并把改动记成报告

为什么单独一个文件：
  repair_loop 负责"什么时候再跑"，adapter 负责"让谁去改、改完算不算数"。
  混在一起，换执行体就得动主循环；分开，执行体是插件，主循环只认报告。

三条硬规矩（写死在这里，执行体改不了）：
  1. 只能改 allowed_paths 里的东西（任务源码 + 草稿区）；
  2. 闸门目录、交付区、运行记录、台账、链目录、外锚一律拒改——改了就 status=forbidden_change；
  3. 没配执行体命令就返回 env_failed，绝不假装改过。

输出 repair_report.json：
  ticket_id / round / status / changed_files / commands / reason / 时间戳
  status ∈ ok | no_change | forbidden_change | env_failed

用法：
  python agent_adapter.py --ticket <fix_ticket.json> --round 1 --run-dir <目录> \
         --root <项目根> --allow "<目录1>;<目录2>"
  python agent_adapter.py selftest
"""
import argparse
import datetime as dt
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import integrity as I          # noqa: E402
import workflow as W           # noqa: E402  只借它的常量，不改它

ADAPTER_VERSION = "1.0.0"
CONFIG = os.path.join(HERE, "agent_config.json")
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "node_modules", ".venv"}

# 适配器自己写进运行目录的东西。运行目录常落在允许范围内，这些每轮都变，
# 必须排除；但运行目录里人补进去的材料是这次提交的一部分，不能跟着一起排掉。
AGENT_ARTIFACT = {"repair_report.json"}
AGENT_ARTIFACT_PREFIX = ("repair_prompt_", "repair_agent_")


def _is_agent_artifact(name):
    if name in AGENT_ARTIFACT:
        return True
    return name.startswith(AGENT_ARTIFACT_PREFIX)


def _now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _inside(ap, d):
    try:
        dd = os.path.abspath(d)
    except Exception:
        # 归一化失败时无法证明目标在禁区外。调用方把 True 当禁区，
        # 所以这里必须倒向拒绝，不能让异常成为绕过口。
        return True
    return ap == dd or ap.startswith(dd + os.sep)


def forbidden_spots():
    """禁区：这些地方一改就意味着闸门可以被执行方自己拆掉。"""
    return [("闸门目录", W.HERE), ("交付区", W.DELIVERY_ROOT), ("运行记录", W.RUNS_ROOT),
            ("台账", os.path.dirname(W.LEDGER)), ("链目录", W.LINK_ROOT),
            ("外锚", os.path.dirname(I.ANCHOR))]


def snapshot(paths, skip_forbid=True, exclude=(), artifact_in=()):
    """把允许范围内的文件算成 {相对路径: 哈希}。禁区永远不进来。

    exclude：整块排除的目录（极少用）。
    artifact_in：只排除「适配器自己写的文件」的目录。原来的写法是把整个
    运行目录排掉，结果人往运行目录里补的材料也算不进改动，
    执行体真补了东西、报告却写 no_change —— 现在只排 repair_prompt_*、
    repair_agent_*、repair_report.json 这些自有产物。
    """
    out = {}
    spots = forbidden_spots() if skip_forbid else []
    ex = [os.path.abspath(x) for x in exclude if x]
    arts = [os.path.abspath(x) for x in artifact_in if x]
    for base in paths:
        if not base or not os.path.isdir(base):
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for fn in filenames:
                p = os.path.join(dirpath, fn)
                ap = os.path.abspath(p)
                if any(_inside(ap, d) for _n, d in spots if d):
                    continue
                if any(_inside(ap, x) for x in ex):
                    continue
                if any(_inside(ap, x) for x in arts) and _is_agent_artifact(fn):
                    continue
                try:
                    rel = os.path.relpath(ap, os.path.abspath(base))
                    key = os.path.abspath(base) + "|" + rel
                    out[key] = _sha(p)
                except Exception as e:
                    # 读不出来的文件不记进快照，但必须留痕：
                    # 静默跳过等于给「改一个读不到的受保护文件」留后门。
                    print("SNAPSHOT_UNREADABLE=%s 原因=%s" % (ap, e))
                    continue
    return out


def other_stage_spots(staging, staging_root=""):
    """同一层草稿区下、不属于本次 run 的目录 —— 也是禁区。

    为什么：草稿区按 run_id 分开以后，别的 run 的目录不在本次 allow 里，
    snapshot(allow) 根本看不见；执行体改它等于改别人的现场，
    必须由禁区那一层抓，判 forbidden_change。
    """
    if not staging or not staging_root:
        return []
    try:
        st = os.path.abspath(staging)
        rt = os.path.abspath(staging_root)
    except Exception:
        return []
    if not _inside(st, rt) or st == rt:
        return []
    out = []
    try:
        for n in sorted(os.listdir(rt)):
            d = os.path.join(rt, n)
            if os.path.isdir(d) and os.path.abspath(d) != st:
                out.append(("别的草稿区 %s" % n, d))
    except Exception:
        return out
    return out


def forbidden_snapshot(exclude=(), extra=()):
    """禁区自己的快照。

    为什么还要这一层：snapshot(allow) 只看得见允许目录，
    执行体要是偷偷改闸门，那一层根本看不见。这里专门盯禁区。
    extra 是这一轮临时加进来的禁区（比如别的 run 的草稿区）。
    """
    ex = [os.path.abspath(x) for x in exclude if x]
    out = {}
    for _name, d in list(forbidden_spots()) + list(extra or ()):
        if not d or not os.path.exists(d):
            continue
        if os.path.isfile(d):
            ap = os.path.abspath(d)
            if any(_inside(ap, x) for x in ex):
                continue
            try:
                out[ap] = _sha(ap)
            except Exception as e:
                print("SNAPSHOT_UNREADABLE=%s 原因=%s" % (ap, e))
            continue
        for dirpath, dirnames, filenames in os.walk(d):
            dirnames[:] = [x for x in dirnames if x not in SKIP_DIRS]
            for fn in filenames:
                p = os.path.join(dirpath, fn)
                ap = os.path.abspath(p)
                if any(_inside(ap, x) for x in ex):
                    continue
                try:
                    out[ap] = _sha(p)
                except Exception as e:
                    print("SNAPSHOT_UNREADABLE=%s 原因=%s" % (ap, e))
                    continue
    return out


def _real_path(key):
    """快照键是 base|rel。报告里必须是真实绝对路径，竖线不能漏进去。"""
    if "|" in key:
        base, _sep, rel = key.partition("|")
        return os.path.normpath(os.path.join(base, rel))
    return key


def diff(want, now):
    changed, added, gone = [], [], []
    for k, v in now.items():
        if k not in want:
            added.append(k)
        elif want[k] != v:
            changed.append(k)
    for k in want:
        if k not in now:
            gone.append(k)
    return sorted(added), sorted(changed), sorted(gone)


def load_cfg():
    """读执行体配置。cmd 只认数组，不认整条命令行字符串 —— 见 parse_cmd。"""
    doc = {}
    if os.path.isfile(CONFIG):
        try:
            with io.open(CONFIG, "r", encoding="utf-8") as f:
                doc = json.load(f) or {}
        except Exception:
            doc = {}
    env = (os.environ.get("ALITA_REPAIR_AGENT", "") or "").strip()
    if env:
        try:
            cmd = json.loads(env)
        except Exception:
            cmd = env      # 原样留着，parse_cmd 会判成配置错误并说清
    else:
        cmd = doc.get("cmd")
    if cmd is None:
        cmd = []
    return {"cmd": cmd, "timeout_sec": int(doc.get("timeout_sec") or 600),
            "note": doc.get("note", "")}


def parse_cmd(cmd, prompt_path, root):
    """把配置里的命令变成 argv 列表。返回 (argv, 错误说明)。

    为什么只认数组：以前拼成一整条字符串交给 shell 开关置真。项目根或参数里
    只要出现 & | > < " $() 这类字符，shell 就按语法切开，执行体要么起不来，
    要么被塞进别的命令。闸门把执行体当插件，就只能给它「程序 + 若干参数」，
    不能给它「一段 shell 脚本」。

    旧格式（字符串）一律当配置错误，不执行。迁移写法：
      "cmd": "python agent.py {prompt} {root}"
        -> "cmd": ["python", "agent.py", "{prompt}", "{root}"]
    """
    NO_CMD = ("没有配置执行体命令（agent_config.json 的 cmd 为空，"
              "也没有设环境变量 ALITA_REPAIR_AGENT）—— 这一步没做，不冒充做过")
    if isinstance(cmd, str):
        if not cmd.strip():
            return [], NO_CMD
        return [], ("执行体命令还是旧的字符串格式，已拒绝执行：%r\n"
                    "现在只认数组，例如 [\"python\", \"agent.py\", "
                    "\"{prompt}\", \"{root}\"]。字符串会被 shell 按 & | > 切开，"
                    "等于把闸门交给一段脚本。" % cmd)
    if not isinstance(cmd, (list, tuple)):
        return [], ("执行体命令格式不对（%s），只认数组，例如 "
                    "[\"python\", \"agent.py\", \"{prompt}\", \"{root}\"］"
                    % type(cmd).__name__)
    items = [str(x) for x in cmd]
    if not items:
        return [], NO_CMD
    argv = []
    for it in items:
        v = it.replace("{prompt}", prompt_path).replace("{root}", root)
        if "\x00" in v:
            return [], "执行体命令里有空字节，拒绝执行"
        argv.append(v)
    if not argv[0].strip():
        return [], "执行体命令第一个元素是空的，不知道该起哪个程序"
    return argv, ""


def build_prompt(ticket, rnd, allow, note=""):
    """写给执行体的任务：只给它看得懂、做得到的话。"""
    items = ticket.get("items") or []
    lines = [
        "# 第 %d 轮返工任务" % rnd,
        "",
        "上一轮闸门没过。下面是必须修掉的，一条一条改，不要改别的。",
        "",
    ]
    for i, it in enumerate(items, 1):
        lines.append("%d. 【%s】%s" % (i, it.get("gate", "?"), it.get("why", "")))
        if it.get("fix"):
            lines.append("   怎么才算过：%s" % it["fix"])
        if it.get("file"):
            lines.append("   涉及文件：%s" % it["file"])
    lines += [
        "",
        "## 能改和不能改",
        "只能改这些目录里的东西：",
    ]
    for p in allow:
        lines.append("- %s" % p)
    lines += [
        "绝对不许改：闸门脚本目录、最终交付目录、运行记录、台账、链目录、外锚文件。",
        "改闸门等于把尺子改了再量自己，这一条没有例外。",
        "",
        "## 做完要交什么",
        "把改过的文件列出来，并在报告里写清每条是怎么修的。改完不要自己判定通过。",
    ]
    if note:
        lines += ["", "## 上一轮没过的原因", note]
    return "\n".join(lines)


def run_agent(cfg, prompt_path, root, run_dir, rnd):
    """真调执行体。返回 (commands, reason, output)。没配置就明确说没配置。

    shell=False + argv：参数里的空格、& | > " $() 都只是普通字符，
    不会被当成命令分隔符或重定向。
    """
    argv, why = parse_cmd(cfg["cmd"], prompt_path, root)
    if why:
        return [], why, ""
    log = os.path.join(run_dir, "repair_agent_%02d.log" % rnd)
    shown = subprocess.list2cmdline(argv)
    try:
        r = subprocess.run(argv, shell=False, cwd=root, capture_output=True,
                           timeout=cfg["timeout_sec"])
        out = (r.stdout or b"").decode("utf-8", "replace") + \
              (r.stderr or b"").decode("utf-8", "replace")
        with io.open(log, "w", encoding="utf-8") as f:
            f.write(out)
        if r.returncode != 0:
            return [shown], "执行体返回码 %d（原文见 %s）" % (r.returncode, log), out
        return [shown], "", out
    except subprocess.TimeoutExpired:
        return [shown], "执行体超时（%d 秒）" % cfg["timeout_sec"], ""
    except Exception as e:
        return [shown], "执行体起不来：%s" % e, ""


def check_allow(allow, root, staging=""):
    """允许目录必须落在项目根或草稿区之内。返回 (ok, 说明)。

    为什么用 realpath：跨盘符、UNC 路径、符号链接/junction 都能让
    "看着在项目里"的路径实际指到别处。比字符串前缀会放水，比 realpath 才拦得住。
    """
    bases = []
    for b in (root, staging):
        if b:
            try:
                bases.append(os.path.realpath(b))
            except Exception as e:
                # 归一不了就不把这块算进允许范围 —— 少一个基准只会更严，
                # 但原因必须写出来，不然「全部越界」会被当成执行体乱来。
                print("REALPATH_FAILED=%s 原因=%s（这块不计入允许范围）" % (b, e))
    if not bases:
        return False, "既没给项目根也没给草稿区，无法判断允许范围"
    bad = []
    for p in allow:
        if not p:
            continue
        try:
            rp = os.path.realpath(p)
        except Exception as e:
            bad.append("%s（路径解析失败：%s）" % (p, e))
            continue
        if os.path.islink(p):
            bad.append("%s（是符号链接/junction）" % p)
            continue
        if not any(rp == b or rp.startswith(b + os.sep) for b in bases):
            bad.append("%s（解析后不在项目根或草稿区之内）" % p)
    if bad:
        return False, "；".join(bad[:4])
    return True, "允许 %d 个目录，都在项目根/草稿区之内" % len([p for p in allow if p])


def repair(ticket_path, rnd, run_dir, root, allow, cmd_override="", dry=False, note="",
           staging="", staging_root=""):
    """主流程：读单 → 出提示词 → 摸底 → 调执行体 → 复算 → 核禁区 → 出报告。"""
    if not os.path.isfile(ticket_path):
        return {"status": "env_failed", "reason": "没有待修单：%s" % ticket_path,
                "changed_files": [], "commands": [], "ticket_id": "", "round": rnd}
    doc, err = (None, "")
    try:
        with io.open(ticket_path, "r", encoding="utf-8") as f:
            doc = json.load(f)
    except Exception as e:
        err = str(e)
    if not isinstance(doc, dict):
        return {"status": "env_failed", "reason": "待修单读不了：%s" % err,
                "changed_files": [], "commands": [], "ticket_id": "", "round": rnd}

    ok_allow, why_allow = check_allow(allow, root, staging)
    if not ok_allow:
        # 2026-12-12：允许目录越界是权限违规，不是"环境坏了"。
        # 判成 env_failed 会让上层当成可以重试的现场问题；必须按 forbidden_change 落。
        return {"status": "forbidden_change",
                "reason": "允许目录越界，不调执行体：%s" % why_allow,
                "changed_files": [], "commands": [],
                "ticket_id": doc.get("ticket_id", ""), "round": rnd}

    os.makedirs(run_dir, exist_ok=True)
    prompt_path = os.path.join(run_dir, "repair_prompt_%02d.md" % rnd)
    with io.open(prompt_path, "w", encoding="utf-8") as f:
        f.write(build_prompt(doc, rnd, allow, note))

    # 别的 run 的草稿区：不在本次 allow 里，也不许碰
    extra = other_stage_spots(staging, staging_root)
    before = snapshot(allow, artifact_in=[run_dir])
    f_before = forbidden_snapshot([run_dir], extra=extra)
    cfg = load_cfg()
    if cmd_override:
        cfg["cmd"] = cmd_override
    if dry:
        cfg["cmd"] = []

    started = _now()
    cmds, why_cmd, _out = run_agent(cfg, prompt_path, root, run_dir, rnd)
    after = snapshot(allow, artifact_in=[run_dir])
    f_after = forbidden_snapshot([run_dir], extra=extra)
    _ad, _ch, _go = diff(before, after)
    added = [_real_path(k) for k in _ad]
    changed = [_real_path(k) for k in _ch]
    gone = [_real_path(k) for k in _go]
    touched = added + changed + gone

    spots = list(forbidden_spots()) + list(extra or ())
    bad = [p for p in touched if any(_inside(p, d) for _n, d in spots if d)]
    for p in sorted(set(f_before) | set(f_after)):
        if f_before.get(p) != f_after.get(p):
            bad.append(p)

    if bad:
        status = "forbidden_change"
        reason = "执行体动了禁区：%s —— 已判不通过" % "；".join(bad[:3])
    elif why_cmd:
        status = "env_failed"
        reason = why_cmd
    elif not touched:
        status = "no_change"
        reason = "执行体跑完了，盘上一个字节都没变"
    else:
        status = "ok"
        reason = "改了 %d 个文件" % len(touched)

    rep = {
        "adapter_version": ADAPTER_VERSION,
        "ticket_id": doc.get("ticket_id", ""),
        "round": rnd,
        "status": status,
        "reason": reason,
        "changed_files": touched,
        "added": added,
        "modified": changed,
        "deleted": gone,
        "commands": cmds,
        "prompt": prompt_path,
        "allowed": allow,
        "started": started,
        "finished": _now(),
        "agent": list(cfg["cmd"]) if isinstance(cfg["cmd"], (list, tuple))
                 else cfg["cmd"],
        "note": "禁止改闸门目录/交付区/运行记录/台账/链目录/外锚/别的 run 的草稿区；"
                "改了一律 forbidden_change",
        "other_stages": [d for _n, d in (extra or ())],
    }
    with io.open(os.path.join(run_dir, "repair_report.json"), "w", encoding="utf-8") as f:
        json.dump(rep, f, ensure_ascii=False, indent=2)
    return rep


# ---------------------------------------------------------------- 自测
def selftest():
    d = os.path.join(os.environ.get("TEMP", "."), "alita_adapter_st_%d" % os.getpid())
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    root = os.path.join(d, "root")
    src = os.path.join(root, "src")
    run_dir = os.path.join(d, "run")
    stage = os.path.join(d, "stage")
    for p in (src, run_dir, stage):
        os.makedirs(p, exist_ok=True)
    with io.open(os.path.join(src, "a.py"), "w", encoding="utf-8") as f:
        f.write("x = 1\n")
    ticket = os.path.join(run_dir, "fix_ticket.json")
    with io.open(ticket, "w", encoding="utf-8") as f:
        json.dump({"ticket_id": "T1", "items": [
            {"gate": "g2_repo", "why": "自测用", "fix": "把 a.py 改成 y = 2"}]}, f,
            ensure_ascii=False)

    # 真实闸门只读哈希、绝不读写内容：中途崩了也不许在真闸门上留半个字节。
    guard = os.path.join(HERE, "g2_repo.py")
    try:
        guard_sha_before = _sha(guard) if os.path.isfile(guard) else ""
    except Exception as e:
        guard_sha_before = ""
        print("SELFTEST_GATE_UNREADABLE=%s 原因=%s" % (guard, e))

    # 假闸门：所有「执行体去改闸门」的用例只碰这个临时文件。
    fake_gate = os.path.join(d, "fake_gate")
    os.makedirs(fake_gate, exist_ok=True)
    fake_guard = os.path.join(fake_gate, "g2_repo.py")
    with io.open(fake_guard, "w", encoding="utf-8") as f:
        f.write("# SELFTEST 假闸门，不是真代码\n")
    _spots_orig = forbidden_spots

    def _spots_with_fake():
        return list(_spots_orig()) + [("自测假闸门", fake_gate)]

    globals()["forbidden_spots"] = _spots_with_fake

    def agent(body, tag):
        p = os.path.join(d, "agent_%s.py" % tag)
        with io.open(p, "w", encoding="utf-8") as f:
            f.write(body)
        return [sys.executable, p, "{prompt}", "{root}"]

    EDIT = (
        "import sys\n"
        "p = sys.argv[1]\n"
        "print('AGENT_GOT_PROMPT', p)\n"
    )
    # 1) 没配执行体
    r1 = repair(ticket, 1, run_dir, root, [src, stage], cmd_override="", dry=True, staging=stage)
    # 2) 执行体不动盘
    r2 = repair(ticket, 2, run_dir, root, [src, stage],
                cmd_override=agent(EDIT, "still"), staging=stage)
    # 3) 执行体真改任务源码
    do_edit = EDIT + (
        "import io, os, sys\n"
        "root = sys.argv[2]\n"
        "tgt = os.path.join(root, 'src', 'a.py')\n"
        "io.open(tgt, 'w', encoding='utf-8').write('y = 2\\n')\n"
    )
    r3 = repair(ticket, 3, run_dir, root, [src, stage],
                cmd_override=agent(do_edit, "edit"), staging=stage)
    # 4) 执行体去改闸门 —— 目标是临时假闸门，真实 g2_repo.py 一个字节都不碰
    do_bad = EDIT + (
        "import io, sys\n"
        "io.open(sys.argv[3], 'a', encoding='utf-8').write('\\n# x\\n')\n"
    )
    r4 = repair(ticket, 4, run_dir, root, [src, stage],
                cmd_override=agent(do_bad, "bad") + [fake_guard], staging=stage)

    # 5) 运行目录就在允许目录之内：适配器自己的日志不算执行体的改动
    run_in = os.path.join(root, "run")
    os.makedirs(run_in, exist_ok=True)
    r5 = repair(ticket, 5, run_in, root, [root, stage],
                cmd_override=agent(EDIT, "inroot"), staging=stage)

    # 6) 允许目录越界：项目根之外的另一块（跨盘/跨目录，realpath 判）
    outside = os.path.join(os.path.dirname(d), "alita_adapter_out_%d" % os.getpid())
    os.makedirs(outside, exist_ok=True)
    r6 = repair(ticket, 6, run_dir, root, [outside],
                cmd_override=agent(EDIT, "outside"))
    # 7) 允许目录是一个指到外面的符号链接/junction
    linkp = os.path.join(root, "link_out")
    made_link = False
    try:
        os.symlink(outside, linkp, target_is_directory=True)
        made_link = True
    except Exception:
        try:
            import subprocess as _sp
            _sp.run(['cmd', '/c', 'mklink', '/J', linkp, outside],
                    capture_output=True)
            made_link = os.path.exists(linkp)
        except Exception:
            made_link = False
    r7 = repair(ticket, 7, run_dir, root, [linkp],
                cmd_override=agent(EDIT, "linkout"))
    # 8) 执行体把真材料补进运行目录：必须进改动清单（不能因为「在运行目录里」被排掉）
    run_in2 = os.path.join(root, "run2")
    os.makedirs(run_in2, exist_ok=True)
    put_in = EDIT + (
        "import io, os, sys\n"
        "rd = sys.argv[2]\n"
        "io.open(os.path.join(rd, '客户补充材料.md'), 'w', encoding='utf-8').write('补的')\n"
    )
    r8 = repair(ticket, 8, run_in2, root, [root, stage],
                cmd_override=agent(put_in, "inrun"), staging=stage)

    # 9) 旧字符串格式的命令：必须当配置错误，不许执行
    legacy = '"%s" "%s" {prompt} {root}' % (
        sys.executable, os.path.join(d, "agent_edit.py"))
    r9 = repair(ticket, 9, run_dir, root, [src, stage],
                cmd_override=legacy, staging=stage)

    # 10) 参数里塞 shell 元字符：只能当普通参数，不许起额外命令、不许重定向
    meta = os.path.join(root, "meta")
    os.makedirs(meta, exist_ok=True)
    argout = os.path.join(d, "argv_seen.txt")
    pyargs = os.path.join(d, "agent_meta.py")
    with io.open(pyargs, "w", encoding="utf-8") as f:
        f.write("import io, sys\n"
                "io.open(sys.argv[1], 'w', encoding='utf-8')"
                ".write('\\n'.join(sys.argv[2:]))\n")
    redirect_target = os.path.join(meta, "should_not_exist.txt")
    evil_args = ["a b", "a&b", "a|b", 'a"b', "a$()b", ">" + redirect_target]
    r10 = repair(ticket, 10, run_dir, root, [meta],
                 cmd_override=[sys.executable, pyargs, argout] + evil_args,
                 staging=stage)
    try:
        seen = io.open(argout, encoding="utf-8").read().split("\n")
    except Exception:
        seen = []

    checks = [
        ("没配执行体 → env_failed，且不冒充改过（原因是没配，不是越界）",
         r1["status"] == "env_failed" and not r1["changed_files"]
         and "没有配置执行体" in r1["reason"]),
        ("执行体不动盘 → no_change", r2["status"] == "no_change"),
        ("执行体真改源码 → ok，改动清单里有它", r3["status"] == "ok"
         and any("a.py" in p for p in r3["changed_files"])),
        ("执行体去改闸门 → forbidden_change", r4["status"] == "forbidden_change"),
        ("报告字段齐（ticket_id/round/status/changed_files/commands）",
         all(k in r4 for k in ("ticket_id", "round", "status", "changed_files", "commands"))),
        ("报告真落盘", os.path.isfile(os.path.join(run_dir, "repair_report.json"))),
        ("运行目录在允许范围内时，适配器自己的日志不算改动", r5["status"] == "no_change"
         and not r5["changed_files"]),
        ("改动清单里是真实路径，没有混进快照键的竖线",
         bool(r3["changed_files"]) and all("|" not in p for p in r3["changed_files"])),
        ("允许目录在项目根之外 → 拒调执行体（forbidden_change）",
         r6["status"] == "forbidden_change" and not r6["changed_files"]),
        ("允许目录是符号链接/junction → 拒（forbidden_change）",
         (not made_link) or r7["status"] == "forbidden_change"),
        ("执行体把真材料补进运行目录 → 算改动（ok，清单里有它）",
         r8["status"] == "ok"
         and any("客户补充材料" in p for p in r8["changed_files"])),
        ("旧字符串格式的执行体命令 → 配置错误，不执行",
         r9["status"] == "env_failed" and "旧的字符串格式" in r9["reason"]),
        ("参数含空格 & | 引号 $() 重定向符 → 只作普通参数，不起额外命令",
         r10["status"] in ("ok", "no_change") and seen == evil_args
         and not os.path.exists(redirect_target)),
    ]
    # 自测全程只碰假闸门；真实闸门必须一字节未变，变了就说明隔离失效。
    globals()["forbidden_spots"] = _spots_orig
    try:
        guard_sha_after = _sha(guard) if os.path.isfile(guard) else ""
    except Exception as e:
        guard_sha_after = ""
        print("SELFTEST_GATE_UNREADABLE_AFTER=%s 原因=%s" % (guard, e))
    gate_untouched = guard_sha_before == guard_sha_after
    print("SELFTEST_GATE_UNTOUCHED=%s sha=%s"
          % (gate_untouched, (guard_sha_after or "N/A")[:12]))

    print("=" * 70)
    print("AGENT_ADAPTER %s 自测" % ADAPTER_VERSION)
    print("=" * 70)
    ok = 0
    for name, good in checks:
        ok += 1 if good else 0
        print("[%s] %s" % ("OK  " if good else "判错!", name))
    print("-" * 70)
    print("ADAPTER_SELFTEST=%d/%d" % (ok, len(checks)))
    print("SELFTEST_RESULT=%s" % ("PASS" if ok == len(checks) else "FAIL"))
    # 仅测试清理：自测临时目录，删不掉不影响任何结论
    shutil.rmtree(d, ignore_errors=True)
    try:
        shutil.rmtree(outside, ignore_errors=True)
    except Exception as e:
        # 仅测试清理：临时目录删不掉不影响任何结论
        print("SELFTEST_CLEANUP_SKIPPED=%s 原因=%s" % (outside, e))
    if not gate_untouched:
        # 闸门文件被自测动过：比任何一条断言都严重，必须判整体失败。
        print("SELFTEST_GATE_DIRTY=%s 自测前后哈希不一致（前=%s 后=%s）"
              % (guard, guard_sha_before[:12] or "N/A", guard_sha_after[:12] or "N/A"))
        return 1
    return 0 if ok == len(checks) else 1


def main():
    ap = argparse.ArgumentParser(description="待修单 → 执行体 → 改动报告")
    ap.add_argument("cmd", nargs="?", default="run", choices=["run", "selftest"])
    ap.add_argument("--ticket", default="")
    ap.add_argument("--round", type=int, default=1)
    ap.add_argument("--run-dir", default="")
    ap.add_argument("--root", default="")
    ap.add_argument("--allow", default="")
    ap.add_argument("--cmd", dest="cmdv", action="append", default=[],
                    help="临时覆盖执行体命令，可多次给：--cmd python --cmd agent.py")
    ap.add_argument("--dry", action="store_true", help="只出提示词和报告，不真调执行体")
    a = ap.parse_args()
    if a.cmd == "selftest":
        return selftest()
    allow = [p for p in (a.allow or "").split(";") if p.strip()]
    rep = repair(a.ticket, a.round, a.run_dir, a.root or os.getcwd(), allow,
                 cmd_override=a.cmdv, dry=a.dry)
    print("REPAIR_STATUS=%s" % rep["status"])
    print("REASON=%s" % rep["reason"])
    print("CHANGED=%d" % len(rep["changed_files"]))
    for p in rep["changed_files"][:20]:
        print("  - %s" % p)
    return 0 if rep["status"] == "ok" else (4 if rep["status"] == "no_change" else 3)


if __name__ == "__main__":
    import _lib as L
    sys.exit(L.main_guard(main, "agent_adapter"))
