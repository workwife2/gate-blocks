# -*- coding: utf-8 -*-
"""verstore.py —— 闸门版本仓：每过一次闸门落一版，出错能按时间戳回退。

为什么要有它
    闸门能判「这一版过不过」，但判不过之后想回到「上一次过的样子」，
    盘上没有这条退路。anchor_store 只管「有没有被人换过」，管不了「换回去」。
    findstr rollback / restore / prev / 回退 全 gates 目录只命中一处
    （agent_adapter.py:84 的 agent 工件快照），没有一个是闸门版本。

记什么
    每次 record() 落一版，存三样：
      1. 版本号（只增不减，从 1 开始）
      2. 时间戳（本机时间，精确到毫秒，字符串可直接比大小）
       只到秒的话，同一秒内连着落两版就分不出先后，按时间戳回退会退错版
      3. 被追踪文件的内容副本 —— 不是只有哈希，只有哈希就回不去

怎么回
    rollback(key, to=2)                          回到第 2 版
    rollback(key, at="2026-12-13 20:00:00")      回到那一刻及之前最近的一版
    默认只演练（dry-run），apply=True 才真把文件写回盘。

边界（说清，不假装）
    - 它不判断哪一版是对的，只负责「记下来」和「照你说的退回去」。
      哪一版算好，由闸门的 verdict 说了算，这里只原样存。
    - 退之前会比对：现在盘上的样子，和「最后一次记录」是否一致。
      不一致说明最后一次记录之后有人动过手，而那次改动没被记下来 ——
      这时默认拒绝（会盖掉别人没提交的活），要 force=True 才继续。
    - 它挡不住有人绕过程序直接改文件；能挡的是「改了却查不出改了什么」。
"""
import datetime as dt
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time

SPEC = "gate-version/1"

# 等锁最多等这么久；等不到就直接报错，绝不「先写着再说」
LOCK_TIMEOUT = 60.0

# 换名被读者挡住时退避重试：约 100 次、合计两秒多
_REPLACE_TRIES = 100
_REPLACE_WAIT = 0.008


class LockTimeout(RuntimeError):
    """等不到跨进程锁。宁可失败，也不要绕过锁去写索引。"""


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _GENERIC_READ = 0x80000000
    _SHARE_READ_WRITE_DELETE = 0x1 | 0x2 | 0x4
    _OPEN_EXISTING = 3
    _ATTR_NORMAL = 0x80
    _K32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _K32.CreateFileW.restype = wintypes.HANDLE
    _K32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                 ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                 wintypes.HANDLE]
    _K32.ReadFile.restype = wintypes.BOOL
    _K32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                              ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    _K32.CloseHandle.restype = wintypes.BOOL
    _K32.CloseHandle.argtypes = [wintypes.HANDLE]


def _read_bytes(p):
    """整份读一个文件，读的时候给别的进程留着替换它的余地。

    Windows 上普通 open 不给别人删除权限：正读着的时候那边 os.replace 会被拒
    （WinError 5）。索引正是靠 os.replace 换的，一个一直在读的进程就能把写者
    永远挡在外面。所以这里按 FILE_SHARE_DELETE 打开。
    """
    if os.name != "nt":
        with open(p, "rb") as f:
            return f.read()
    h = _K32.CreateFileW(p, _GENERIC_READ, _SHARE_READ_WRITE_DELETE, None,
                         _OPEN_EXISTING, _ATTR_NORMAL, None)
    if not h or h == wintypes.HANDLE(-1).value:
        err = ctypes.get_last_error()
        if err == 2:
            raise FileNotFoundError(2, "找不到这个文件", p)
        raise ctypes.WinError(err)
    try:
        buf = ctypes.create_string_buffer(262144)
        got = wintypes.DWORD(0)
        out = []
        while True:
            if not _K32.ReadFile(h, buf, len(buf), ctypes.byref(got), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if got.value == 0:
                break
            out.append(buf.raw[:got.value])
        return b"".join(out)
    finally:
        _K32.CloseHandle(h)


def _now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _sha(p):
    h = hashlib.sha256()
    try:
        with open(p, "rb") as f:
            for b in iter(lambda: f.read(65536), b""):
                h.update(b)
    except Exception:
        return ""
    return h.hexdigest()


def _safe(key):
    s = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in str(key))
    return s or "_"


def _kdir(base, key):
    return os.path.join(base, _safe(key))


def _vdir(base, key, v):
    return os.path.join(_kdir(base, key), "v%04d" % int(v))


def _ipath(base, key):
    return os.path.join(_kdir(base, key), "index.json")


def empty(key=""):
    return {"spec": SPEC, "key": str(key), "versions": [], "current": 0}


def _load(base, key):
    p = _ipath(base, key)
    if not os.path.isfile(p):
        return empty(key)
    try:
        d = json.loads(_read_bytes(p).decode("utf-8"))
    except Exception as e:
        raise ValueError("版本索引读不了：%s（%s）" % (p, e))
    if not isinstance(d, dict) or not isinstance(d.get("versions"), list):
        raise ValueError("版本索引结构不对：%s" % p)
    return d


def _lockpath(base, key):
    return os.path.join(_kdir(base, key), ".index.lock")


def _try_lock(fd):
    """试一次非阻塞加锁。拿到返回 True，被别人占着返回 False。"""
    if os.name == "nt":
        import msvcrt
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(fd):
    if os.name == "nt":
        import msvcrt
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


class IndexLock:
    """保护整个 record 事务的跨进程互斥锁。

    为什么不用 threading.Lock：那种锁只管同一个进程里的线程。两个进程各自
    记得自己 current=575，就会同时往 v0576 里写，谁后落谁赢，先落的那版凭空消失。
    这里用的是操作系统级的文件锁，进程死了由系统自动释放，不会留下僵尸锁。
    """

    def __init__(self, path, timeout=LOCK_TIMEOUT):
        self.path = path
        self.timeout = float(timeout)
        self.fd = None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        if os.fstat(self.fd).st_size < 1:
            # msvcrt.locking 锁的是文件里真实存在的一段字节，空文件先垫一个字节
            os.write(self.fd, b"\0")
        deadline = time.time() + self.timeout
        while True:
            if _try_lock(self.fd):
                return self
            if time.time() >= deadline:
                os.close(self.fd)
                self.fd = None
                raise LockTimeout(
                    "等了 %.1f 秒还没拿到版本索引的锁，这次不写：%s" % (self.timeout, self.path))
            time.sleep(0.01)

    def __exit__(self, et, ev, tb):
        if self.fd is not None:
            _unlock(self.fd)
            os.close(self.fd)
            self.fd = None
        return False


def _replace_retry(src, dst):
    """把 src 原子换成 dst，目标文件正被别人读着时退避重试。

    实测（阶段18 探针）：Windows 上 os.replace 覆盖一个正被别的进程读着的
    index.json，失败率 91%，WinError 5。读者是「打开-读-关」的短循环，退避
    重试总能等到空檔；重试耗尽就把错误抛出去，绝不当成成功。
    """
    last = None
    for i in range(_REPLACE_TRIES):
        try:
            os.replace(src, dst)
            return
        except PermissionError as e:
            last = e
            if os.name != "nt":
                raise
            time.sleep(_REPLACE_WAIT + (i % 5) * 0.004)
    raise last


def _save(base, key, idx):
    """把索引写回盘：唯一临时文件 → fsync → 回读校验 → 原子换名。

    临时文件名每写一次都是新的（tempfile.mkstemp）。以前所有写者共用
    index.json.tmp，两个进程同时写就会互相把对方的半份内容换进正式文件。
    """
    p = _ipath(base, key)
    d = os.path.dirname(p)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix="index.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(idx, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        # 换名之前先把这个临时文件读回来，坏的就别拿去盖好文件
        with open(tmp, "r", encoding="utf-8") as f:
            back = json.load(f)
        if not isinstance(back, dict) or not isinstance(back.get("versions"), list):
            raise ValueError("临时索引回读结构不对：%s" % tmp)
        if int(back.get("current") or 0) != int(idx.get("current") or 0):
            raise ValueError("临时索引回读 current 不一致：%s != %s"
                             % (back.get("current"), idx.get("current")))
        _replace_retry(tmp, p)
        tmp = None
        return p
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _restore_index(p, raw):
    if raw is None:
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass
        return
    d = os.path.dirname(p)
    fd, tmp = tempfile.mkstemp(dir=d, prefix="index.restore.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        _replace_retry(tmp, p)
        tmp = None
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def record(base, key, paths, verdict="", note="", lock_timeout=LOCK_TIMEOUT):
    """落一版。paths 是文件路径列表。返回版本号。

    读索引、分配版本号、建快照、复制文件、追加索引、写回、回读核验，
    全部在同一把跨进程锁里做完。写之前把原索引整份留在内存里当退路：
    换名之后核验不过就把它写回去，绝不留下半份新索引，也不返回假成功的版本号。
    """
    ip = _ipath(base, key)
    with IndexLock(_lockpath(base, key), lock_timeout):
        old_raw = None
        if os.path.isfile(ip):
            old_raw = _read_bytes(ip)
        idx = _load(base, key)
        v = int(idx.get("current") or 0) + 1
        vd = _vdir(base, key, v)
        if os.path.isdir(vd):
            # 目录还在但索引里没有这版：上一轮没落完，或索引被退回过。
            # 往里写就是销毁那一版的历史，所以直接停，不覆盖。
            raise RuntimeError("v%04d 的目录已经存在，索引和盘上对不上，这次不覆盖：%s" % (v, vd))
        made = False
        try:
            os.makedirs(vd, exist_ok=False)
            made = True
            files = {}
            used = set()
            for p in (paths or []):
                p = os.path.abspath(p)
                name = os.path.basename(p)
                if name in used:
                    name = "%d_%s" % (len(used), name)
                used.add(name)
                if not os.path.isfile(p):
                    files[name] = {"sha": "", "state": "missing", "src": p}
                    continue
                shutil.copy2(p, os.path.join(vd, name))
                files[name] = {"sha": _sha(p), "state": "file", "src": p}
            idx["versions"].append({
                "v": v, "at": _now(), "verdict": verdict, "note": note, "files": files,
            })
            idx["current"] = v
            want = len(idx["versions"])
            _save(base, key, idx)
            # 换名之后重新从盘上读一份，确认这次真的落地了；不对就把原索引写回去
            try:
                back = _load(base, key)
            except Exception as e:
                _restore_index(ip, old_raw)
                raise RuntimeError("换名之后索引读不回来，已把原索引写回：%s（%s）" % (e, ip))
            bad = []
            if int(back.get("current") or 0) != v:
                bad.append("current=%s 应为 %d" % (back.get("current"), v))
            if len(back.get("versions") or []) != want:
                bad.append("versions=%d 应为 %d" % (len(back.get("versions")), want))
            tail = (back.get("versions") or [])[-1] if back.get("versions") else {}
            if int(tail.get("v") or 0) != v:
                bad.append("最新记录 v=%s 应为 %d" % (tail.get("v"), v))
            if len(tail.get("files") or {}) != len(files):
                bad.append("最新记录 files=%d 应为 %d"
                           % (len(tail.get("files") or {}), len(files)))
            if bad:
                _restore_index(ip, old_raw)
                raise RuntimeError("换名之后核验不过，已把原索引写回；不返回版本号："
                                   + "；".join(bad))
        except Exception:
            if made:
                shutil.rmtree(vd, ignore_errors=True)
            raise
        return v


def versions(base, key):
    return _load(base, key).get("versions") or []


def _pick(idx, to=None, at=None):
    vs = idx.get("versions") or []
    if not vs:
        return None
    if to is not None:
        for r in vs:
            if int(r.get("v") or 0) == int(to):
                return r
        return None
    if at:
        cand = [r for r in vs if str(r.get("at") or "") <= str(at)]
        return cand[-1] if cand else None
    return vs[-1]


def drift(base, key):
    """现在盘上，和最后一次记录比，有没有被改过。返回被改的文件名列表。"""
    idx = _load(base, key)
    head = _pick(idx, to=idx.get("current"))
    if not head:
        return []
    bad = []
    for name, meta in (head.get("files") or {}).items():
        dst = meta.get("src") or ""
        if not dst:
            continue
        cur = _sha(dst) if os.path.isfile(dst) else ""
        if cur != (meta.get("sha") or ""):
            bad.append(name)
    return bad


def _plan_for(tgt):
    plan = []
    for name, meta in (tgt.get("files") or {}).items():
        dst = meta.get("src") or ""
        if not dst:
            plan.append({"file": name, "act": "跳过（当初没记到路径）"})
            continue
        plan.append({
            "file": dst,
            "act": "还原到 v%d（记录哈希 %s）" % (int(tgt["v"]), (meta.get("sha") or "")[:12]),
        })
    return plan


def rollback(base, key, to=None, at=None, apply=False, force=False, lock_timeout=LOCK_TIMEOUT):
    """按版本号或时间戳回退。返回 (能不能, 一句话说明, 计划列表)。

    演练只读，不拿锁。真回退整段写盘在同一把跨进程锁里，索引和 drift 都在锁
    内重取：锁外刚看过「没被改过」，到动手之间别人可能又落了一版，那时按旧判断
    往下写就会把新版本的内容盖掉。
    """
    if not apply:
        tgt = _pick(_load(base, key), to=to, at=at)
        if not tgt:
            return (False, "没有找到要回退的版本（to=%s at=%s）" % (to, at), [])
        return (True, "演练：还没动盘，会退到 v%d（%s）" % (int(tgt["v"]), tgt.get("at")),
                _plan_for(tgt))
    with IndexLock(_lockpath(base, key), lock_timeout):
        tgt = _pick(_load(base, key), to=to, at=at)
        if not tgt:
            return (False, "没有找到要回退的版本（to=%s at=%s）" % (to, at), [])
        plan = _plan_for(tgt)
        dirty = drift(base, key)
        if dirty and not force:
            return (False, "最后一次记录之后这些被改过：%s —— 加 force=True 才继续"
                    % "、".join(dirty), plan)
        for name, meta in (tgt.get("files") or {}).items():
            dst = meta.get("src") or ""
            if not dst or meta.get("state") != "file":
                continue
            src = os.path.join(_vdir(base, key, tgt["v"]), name)
            if not os.path.isfile(src):
                return (False, "版本副本不见了：%s" % src, plan)
            os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
            shutil.copy2(src, dst)
        return (True, "已回退到 v%d（%s）" % (int(tgt["v"]), tgt.get("at")), plan)


def show(base, key):
    vs = versions(base, key)
    if not vs:
        print("（还没有任何版本：%s）" % key)
        return
    print("共 %d 版，当前 v%d" % (len(vs), int(vs[-1]["v"])))
    for r in vs:
        print("  v%04d  %-19s  %-6s  %s" % (int(r["v"]), r.get("at", ""),
                                           r.get("verdict", "") or "-", r.get("note", "") or ""))


# ---------------------------------------------------------------- 自测
def selftest():
    n = 0
    ok = 0

    def chk(cond, why):
        nonlocal n, ok
        n += 1
        if cond:
            ok += 1
        else:
            print("  FAIL %s" % why)

    base = tempfile.mkdtemp(prefix="vs_base_")
    d = tempfile.mkdtemp(prefix="vs_data_")
    f = os.path.join(d, "a.txt")

    def put(s):
        with open(f, "w", encoding="utf-8") as fh:
            fh.write(s)

    def get():
        with open(f, "r", encoding="utf-8") as fh:
            return fh.read()

    # 1 落三版
    put("v1")
    chk(record(base, "g5", [f], "PASS", "第一次") == 1, "第一版号应为 1")
    put("v2")
    chk(record(base, "g5", [f], "FAIL", "第二次") == 2, "第二版号应为 2")
    put("v3")
    chk(record(base, "g5", [f], "PASS", "第三次") == 3, "第三版号应为 3")
    vs = versions(base, "g5")
    chk(len(vs) == 3, "应该有 3 版，实得 %d" % len(vs))
    chk([r["verdict"] for r in vs] == ["PASS", "FAIL", "PASS"], "结论没按原样存下")

    # 2 演练不动盘
    okx, msg, plan = rollback(base, "g5", to=2, apply=False)
    chk(okx and get() == "v3", "演练不该动盘，实得内容 %s" % get())
    chk(len(plan) == 1, "计划应列出 1 个文件")

    # 3 真回退到第 2 版
    okx, msg, plan = rollback(base, "g5", to=2, apply=True)
    chk(okx, "回退到 v2 应成功，实得：%s" % msg)
    chk(get() == "v2", "回退后内容应为 v2，实得 %s" % get())

    # 4 记录之后有人手改 -> 默认拒绝
    put("v9")
    okx, msg, plan = rollback(base, "g5", to=1, apply=True)
    chk((not okx) and ("被改过" in msg), "手改过应拒绝，实得：%s" % msg)
    chk(get() == "v9", "被拒绝时不该动盘，实得 %s" % get())

    # 5 force 才继续
    okx, msg, plan = rollback(base, "g5", to=1, apply=True, force=True)
    chk(okx, "force 应允许，实得：%s" % msg)
    chk(get() == "v1", "force 回退后应为 v1，实得 %s" % get())

    # 6 按时间戳回退
    put("v1")
    record(base, "g5", [f], "PASS", "重新落一版")
    vs = versions(base, "g5")
    t2 = vs[1]["at"]
    okx, msg, plan = rollback(base, "g5", at=t2, apply=True, force=True)
    chk(okx, "按时间戳回退应成功，实得：%s" % msg)
    chk(get() == "v2", "按时间戳应回到 v2 内容，实得 %s" % get())

    # 7 找不到的版本
    okx, msg, plan = rollback(base, "g5", to=99, apply=True)
    chk(not okx, "不存在的版本号应拒绝")

    # 8 没记过的 key
    chk(versions(base, "从没记过") == [], "没记过的 key 应返回空")
    okx, msg, plan = rollback(base, "从没记过", apply=True)
    chk(not okx, "没记过的 key 回退应拒绝")

    # 9 缺文件也照记
    miss = os.path.join(d, "不存在.json")
    v = record(base, "g5", [f, miss], "PASS", "带一个缺的")
    allfiles = versions(base, "g5")[-1]["files"]
    chk(any(m.get("state") == "missing" for m in allfiles.values()), "缺文件应记成 missing")

    # 10 索引重读一致
    chk(versions(base, "g5") == _load(base, "g5")["versions"], "重读索引应与内存一致")

    # 11 回退写盘也要拿锁：锁被占着时明确失败，盘一个字不动
    put("v1")
    held = IndexLock(_lockpath(base, "g5"), 5)
    held.__enter__()
    raised = False
    try:
        rollback(base, "g5", to=3, apply=True, force=True, lock_timeout=0.3)
    except LockTimeout:
        raised = True
    finally:
        held.__exit__(None, None, None)
    chk(raised, "锁被占着时回退应抛 LockTimeout")
    chk(get() == "v1", "锁被占着时不该动盘，实得 %s" % get())

    # 12 锁放掉之后同一件回退能成
    okx, msg, plan = rollback(base, "g5", to=3, apply=True, force=True)
    chk(okx, "锁放掉后回退应成功，实得：%s" % msg)
    chk(get() == "v3", "回退到 v3 后内容应为 v3，实得 %s" % get())

    # 13 演练不拿锁：锁被占着也照样能给计划
    held = IndexLock(_lockpath(base, "g5"), 5)
    held.__enter__()
    try:
        okx, msg, plan = rollback(base, "g5", to=1, apply=False, lock_timeout=0.2)
    finally:
        held.__exit__(None, None, None)
    chk(okx and len(plan) == 1, "演练不该被锁挡住，实得：%s" % msg)

    print("verstore selftest: %d/%d" % (ok, n))
    return 0 if ok == n else 1


def main():
    import argparse
    ap = argparse.ArgumentParser(description="闸门版本仓")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("record", help="落一版")
    p.add_argument("--base", required=True)
    p.add_argument("--key", required=True)
    p.add_argument("--file", action="append", default=[])
    p.add_argument("--verdict", default="")
    p.add_argument("--note", default="")
    p = sub.add_parser("show", help="列出版本")
    p.add_argument("--base", required=True)
    p.add_argument("--key", required=True)
    p = sub.add_parser("rollback", help="回退")
    p.add_argument("--base", required=True)
    p.add_argument("--key", required=True)
    p.add_argument("--to", type=int)
    p.add_argument("--at")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("drift", help="查最后一次记录之后有没有被改过")
    p.add_argument("--base", required=True)
    p.add_argument("--key", required=True)
    sub.add_parser("selftest", help="自测")
    a = ap.parse_args()

    if a.cmd == "selftest":
        return selftest()
    if a.cmd == "record":
        v = record(a.base, a.key, a.file, a.verdict, a.note)
        print("已落 v%04d" % v)
        return 0
    if a.cmd == "show":
        show(a.base, a.key)
        return 0
    if a.cmd == "drift":
        bad = drift(a.base, a.key)
        print("被改过：%s" % ("、".join(bad) if bad else "无"))
        return 0 if not bad else 1
    if a.cmd == "rollback":
        okx, msg, plan = rollback(a.base, a.key, to=a.to, at=a.at,
                                  apply=a.apply, force=a.force)
        for it in plan:
            print("  %s  %s" % (it["act"], it["file"]))
        print(msg)
        return 0 if okx else 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
