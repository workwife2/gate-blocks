# -*- coding: utf-8 -*-
"""issue.py —— 给闸门“发证”。闸门只核真假，这里负责把真的事签成凭证。

没有发证器，闸门会永远停在“未接入”：没人愿意手写一串 SHA-256，
写错了还查不出来。所以每类凭证都由这里算哈希、写字段，
发完立刻回调对应闸门核一遍——发证和核证在一条命令里闭环。

四种证：
  start    开工凭证     → <run-dir>/start_permission.json   （g1_start 核）
  flow     现行流程登记 → <root>/05_自动化/active_flow.json  （g5_flow 核）
  handoff  交接并搬运   → <out-dir>/handoffs/0001_<id>.json  （g6_handoff 核事件链）
  current  当前版本指针 → <文件所在目录>/CURRENT.json        （g4_current 核）

用法：
  python issue.py start   --root D:\\... --task F2-04A --card 任务卡.md --decision 裁决.md
  python issue.py flow    --root D:\\... --file 流程手册.md
  python issue.py handoff --root D:\\... --source 回执.md --dest to\\回执.md --from S3 --to S4
  python issue.py current --root D:\\... --card F2-04A --file 回执_v3.md
"""
import argparse
import glob
import json
import os
import subprocess
import sys
sys.dont_write_bytecode = True

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib as L

HERE = os.path.dirname(os.path.abspath(__file__))


class ChainError(Exception):
    """事件链本身不成立：坏文件、序号重复、链断、或者被改过。"""


def scan_chain(chain_dir):
    """扫事件链，返回 (下一个序号, 链头哈希)。

    坏文件、序号重复、prev 断开、event_sha256 对不上，一律抛。
    原来这几种都是 continue 跳过去：跳过一个坏文件，后面每一环的 prev
    就都对不上它，链其实已经断了 —— 只是没人知道，还照样往后发新证。
    """
    from g6_handoff import event_digest

    files = sorted(glob.glob(os.path.join(chain_dir, "*.json")))
    seq, prev = 1, ""
    seen = {}
    for ep in files:
        name = os.path.basename(ep)
        try:
            with open(ep, "r", encoding="utf-8-sig") as f:
                d = json.load(f)
        except Exception as e:
            raise ChainError("handoff 事件读不了：%s（%s）。链里有读不出的文件就不能再往后写，"
                             "否则新事件的 prev 会接在一个谁也读不出来的东西上。" % (name, e))
        if not isinstance(d, dict):
            raise ChainError("handoff 事件不是对象（是 %s）：%s"
                             % (type(d).__name__, name))
        try:
            s_ = int(d.get("sequence") or 0)
        except Exception:
            raise ChainError("handoff 事件的 sequence 不是整数：%s（原值 %r）"
                             % (name, d.get("sequence")))
        if s_ <= 0:
            raise ChainError("handoff 事件的 sequence 不是正数：%s（原值 %r）"
                             % (name, d.get("sequence")))
        if s_ in seen:
            raise ChainError("handoff 序号重复：%s 和 %s 都写着 sequence=%d"
                             % (seen[s_], name, s_))
        seen[s_] = name
        want = d.get("prev_event_sha256") or ""
        if want != prev:
            raise ChainError("handoff 链在这一环断了：%s 的 prev 是 %r，"
                             "可是上一环的 event_sha256 是 %r。两者不一样说明中间少过一份，"
                             "或者有一份被改过。" % (name, want[:12], prev[:12]))
        got = d.get("event_sha256") or ""
        calc = event_digest(d)
        if got != calc:
            raise ChainError("handoff 事件被改过：%s 自己写的 event_sha256 是 %r，"
                             "按内容重算是 %r" % (name, got[:12], calc[:12]))
        if s_ >= seq:
            seq, prev = s_ + 1, got
    return seq, prev


def _full(root, p):
    return p if os.path.isabs(p) else os.path.join(root, p)


def _must(p, what):
    if not p or not os.path.exists(p):
        raise SystemExit("发证失败：%s 不存在：%s" % (what, p))
    return p


def _write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    print("ISSUED=%s" % path)


def _verify(gate, args):
    """发完就核，别让自己发的证自己都过不了。"""
    script = os.path.join(HERE, gate + ".py")
    cmd = [sys.executable, script, "check"] + args
    r = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=300)
    out = (r.stdout or "") + (r.stderr or "")
    v = ""
    for line in out.splitlines():
        if line.startswith("VERDICT="):
            v = line.split("=", 1)[1].strip()
        elif line.startswith("REASON="):
            print("  " + line)
    print("VERIFY_%s=%s" % (gate, v or "ERROR"))
    return v == L.PASS


# ---------------------------------------------------------------- 四种证
def do_start(a):
    if not a.task:
        raise SystemExit("发证失败：start 必须给 --task（卡号/任务号），不允许自动用默认卡号发证")
    root = a.root
    card = _must(_full(root, a.card), "卡文件")
    dec = _must(_full(root, a.decision), "裁决文件")
    run_dir = _full(root, a.run_dir or a.task or ".")
    os.makedirs(run_dir, exist_ok=True)
    obj = {
        "card_id": a.task,
        "card_version": a.card_version,
        "card_path": os.path.relpath(card, root),
        "card_sha256": L.sha256_file(card),
        "decision_id": a.decision_id or ("DEC-" + L.now_str().replace("-", "").replace(":", "").replace(" ", "")),
        "decision_path": os.path.relpath(dec, root),
        "decision_sha256": L.sha256_file(dec),
        "repo_root": L.norm(root),
        "action": "START",
        "result": "PASS",
        "issued_at": L.now_str(),
        "issuer": a.decider,
    }
    out = os.path.join(run_dir, "start_permission.json")
    _write(out, obj)
    return _verify("g1_start", ["--root", root, "--run-dir", run_dir])


def do_flow(a):
    root = a.root
    flow = _must(_full(root, a.file), "现行流程文件")
    out = os.path.join(root, a.out_dir or os.path.join("05_自动化"), "active_flow.json")
    obj = {
        "flow_id": a.flow_id or ("FLOW-" + (a.version or "")),
        "version": a.version,
        "file": os.path.relpath(flow, root),
        "file_sha256": L.sha256_file(flow),
        "effective_at": L.now_str(),
        "registered_by": a.decider,
    }
    _write(out, obj)
    return _verify("g5_flow", ["--root", root])


def do_handoff(a):
    """真的搬：复制到临时文件 → 双端算哈希 → 一致才原子替换 → 事件链记一环。

    只核两份已存在的文件不叫交接。这里由发证器完成搬运本身，
    搬丢、搬坏在搬的那一刻就发生不了，而不是事后才发现找不到。
    """
    import glob
    import shutil

    root = a.root
    src = _must(_full(root, a.source), "源文件")
    # --run-dir 不只是给闸门看的：不给 --dest 时，目的文件默认落到 <run-dir>\handoff\
    run_dir = _full(root, a.run_dir) if a.run_dir else None
    if not a.dest:
        if not run_dir:
            raise SystemExit("发证失败：handoff 必须给 --dest（目的文件）；或给 --run-dir，"
                             "会自动落到 <run-dir>\\handoff\\<源文件名>")
        dst = os.path.join(run_dir, "handoff", os.path.basename(src))
    else:
        dst = _full(root, a.dest)
    if L.norm(src) == L.norm(dst):
        raise SystemExit("发证失败：源和目的是同一个文件：%s" % src)

    ddir = os.path.dirname(dst) or root
    os.makedirs(ddir, exist_ok=True)

    # 1-5：复制到临时文件，刷盘、双端算哈希，一致才原子替换
    tmp = dst + ".~handoff.tmp"
    shutil.copyfile(src, tmp)
    # 持久化不能当硬失败点：哈希已经核过，而 "rb" 句柄在 Windows 上没有写权限，
    # fsync 会抛 Bad file descriptor，把交接卡在“临时文件已建、目的端还没落”的中间态
    try:
        with open(tmp, "rb+") as f:
            f.flush()
            os.fsync(f.fileno())
    except OSError as exc:
        print("提示：刷盘失败（%s），继续按哈希核对落盘" % exc)
    s_sha, t_sha = L.sha256_file(src), L.sha256_file(tmp)
    if s_sha != t_sha:
        os.remove(tmp)
        raise SystemExit("搬运失败：临时文件和源哈希不一样（%s… ≠ %s…），拒绝落盘"
                         % (s_sha[:12], t_sha[:12]))
    os.replace(tmp, dst)
    d_sha = L.sha256_file(dst)
    if d_sha != s_sha:
        raise SystemExit("搬运失败：落盘后哈希变了（%s… ≠ %s…）" % (d_sha[:12], s_sha[:12]))

    # 6-7：事件链，一环一份文件，互不覆盖
    # 事件链落点：--out-dir 明确指定优先；其次 --run-dir（闸门扫的就是 <run-dir>\handoffs\）；
    # 都没有才退回目的文件所在目录。原来漏了 --run-dir，导致留痕和闸门扫描点错开一层。
    if a.out_dir:
        out_dir = _full(root, a.out_dir)
    elif run_dir:
        out_dir = run_dir
    else:
        out_dir = ddir
    chain = os.path.join(out_dir, "handoffs")
    os.makedirs(chain, exist_ok=True)
    seq, prev = scan_chain(chain)

    hid = "H-" + L.now_str().replace("-", "").replace(":", "").replace(" ", "") + "-%04d" % seq
    obj = {
        "sequence": seq,
        "handoff_id": hid,
        "from_stage": a.from_stage,
        "to_stage": a.to_stage,
        "actor": a.actor,
        "source_path": os.path.relpath(src, root),
        "source_sha256": s_sha,
        "source_size": os.path.getsize(src),
        "dest_path": os.path.relpath(dst, root),
        "dest_sha256": d_sha,
        "dest_size": os.path.getsize(dst),
        "at": L.now_str(),
        "prev_event_sha256": prev,
    }
    sys.path.insert(0, HERE)
    from g6_handoff import event_digest
    obj["event_sha256"] = event_digest(obj)
    out = os.path.join(chain, "%04d_%s.json" % (seq, hid))
    _write(out, obj)
    print("COPIED=%s -> %s（%d 字节，%s…）"
          % (os.path.relpath(src, root), os.path.relpath(dst, root),
             obj["dest_size"], d_sha[:12]))
    return _verify("g6_handoff", ["--root", root, "--run-dir", out_dir])


def do_current(a):
    root = a.root
    f = _must(_full(root, a.file), "当前版本文件")
    obj = {
        "card_id": a.card,
        "current_file": os.path.basename(f),
        "file_sha256": L.sha256_file(f),
        "updated_at": L.now_str(),
        "updated_by": a.updater,
    }
    out = os.path.join(os.path.dirname(f), "CURRENT.json")
    _write(out, obj)
    return _verify("g4_current", ["--root", root])


def main():
    ap = argparse.ArgumentParser(description="闸门发证器")
    ap.add_argument("kind", choices=["start", "flow", "handoff", "current"])
    ap.add_argument("--root", required=True)
    ap.add_argument("--task", default=None)
    ap.add_argument("--card", default=None)
    ap.add_argument("--card-version", default="v1")
    ap.add_argument("--decision", default=None)
    ap.add_argument("--decision-id", default=None)
    ap.add_argument("--decider", default="R2")
    ap.add_argument("--flow-id", default=None)
    ap.add_argument("--version", default="4.0")
    ap.add_argument("--file", default=None)
    ap.add_argument("--source", default=None)
    ap.add_argument("--dest", default=None)
    ap.add_argument("--from", dest="from_stage", default="S3_EXEC")
    ap.add_argument("--to", dest="to_stage", default="S4_AUDIT")
    ap.add_argument("--actor", default="alita")
    ap.add_argument("--prev", default="")
    ap.add_argument("--updater", default="alita")
    ap.add_argument("--run-dir", default=None)
    ap.add_argument("--out-dir", default=None)
    a = ap.parse_args()

    if not os.path.isdir(a.root):
        print("发证失败：--root 不存在：%s" % a.root)
        return 3

    fn = {"start": do_start, "flow": do_flow,
          "handoff": do_handoff, "current": do_current}[a.kind]
    try:
        ok = fn(a)
    except SystemExit as e:
        print(e)
        return 3
    return 0 if ok else 1


if __name__ == "__main__":
    import _lib as L
    sys.exit(L.main_guard(main, "issue"))
