# -*- coding: utf-8 -*-
"""watchdog.py —— 监察零件。它不判断对错，只负责"掐断"。

为什么需要它单独存在：
  闸门会判错，自愈会决定要不要再试，但这两者都跑在同一个进程里。
  一旦那个进程自己卡住（死等输入、无限重试、死循环打印），
  里面的任何"我最多试三次"的代码都不会被执行到——因为它根本没走到那一行。

  所以防死循环不能只写在被防的人身上，必须有一个人在外面看着它。
  这就是这个文件：它在外面，不会跟着里面一起卡。

三根硬线（任何一根碰到就 kill 进程树，不给它讲道理的机会）：
  A 总时长：超过 --max-sec 秒还在跑 → 掐
  B 同错循环：同一个失败指纹出现超过 --max-loop 次 → 掐
  C 心跳停跳：--stall-sec 秒没有任何新输出 → 掐（死等输入就是这种）

它们在"外面"执行：主线程自己计时，不依赖子进程配合。
所以哪怕子进程是别人写的死循环脚本，一样掐得断。

用法（透明包装，被包的程序不知道自己被盯）：
  python watchdog.py run --max-sec 300 --max-loop 3 -- python stack.py run --root D:\\项目
它把被包程序的输出原样转出来，退出码：0 正常结束 / 2 被我自己掐的 / 其余透传
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "_results", "watchdog")

DEFAULT_MAX_SEC = 300
DEFAULT_MAX_LOOP = 3
DEFAULT_STALL_SEC = 90


def fingerprint(line):
    """把一行失败输出折成指纹。取 FAIL/NOT_SETUP 那行去掉时间戳后的内容。"""
    s = (line or "").strip()
    if not s:
        return None
    key = ("FAIL" in s) or ("NOT_SETUP" in s) or s.startswith("REASON=")
    if not key:
        return None
    s = " ".join(s.split())
    return hashlib.sha1(s.encode("utf-8", "replace")).hexdigest()[:10]


def kill_tree(pid):
    """杀整棵进程树。子进程再去开孙进程也一样收干净。"""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=15)
        else:
            os.killpg(os.getpgid(pid), 9)
        return True
    except Exception:
        try:
            os.kill(pid, 9)
            return True
        except Exception:
            return False


def guard(argv, max_sec, max_loop, stall_sec, log=print):
    """在外面盯着 argv 这个命令。返回 (verdict, exit_code, detail)。"""
    started = time.time()
    t0 = started

    # 必须让被包的 python 行缓冲：否则它的输出会攒到退出才吐出来，
    # 外面这一圈在它跑的过程中一行都看不到，"同错循环"这条硬线就形同虚设。
    child_env = dict(os.environ)
    child_env["PYTHONUNBUFFERED"] = "1"
    child_env["PYTHONIOENCODING"] = "utf-8"

    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", bufsize=1,
                            env=child_env,
                            creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP
                                           if os.name == "nt" else 0))

    lines = []
    seen = {}
    lock = threading.Lock()
    last_line_at = [time.time()]

    def reader():
        # 后台读线程：管道被关、子进程被杀都会让 for 抛出来。
        # 这里不能冒到主线程，否则看门狗自己先挂；但要留一行原因。
        try:
            for ln in proc.stdout:
                with lock:
                    lines.append(ln.rstrip("\n"))
                    last_line_at[0] = time.time()
                    fp = fingerprint(ln)
                    if fp:
                        seen[fp] = seen.get(fp, 0) + 1
        except Exception as e:
            with lock:
                lines.append("[WATCHDOG_READER_STOPPED] %s: %s"
                             % (type(e).__name__, e))

    th = threading.Thread(target=reader, daemon=True)
    th.start()

    verdict = "RUNNING"
    exit_code = None
    hit = ""

    while True:
        if proc.poll() is not None:
            verdict, exit_code = "FINISHED", proc.returncode
            break

        el = time.time() - started

        # A 总时长
        if el > max_sec:
            verdict, hit = "KILLED_TIMEOUT", "跑了 %.0f 秒超过上限 %d 秒" % (el, max_sec)
            kill_tree(proc.pid)
            exit_code = 2
            break

        # C 心跳停跳
        with lock:
            idle = time.time() - last_line_at[0]
        if idle > stall_sec:
            verdict, hit = "KILLED_STALL", "%.0f 秒没有任何新输出（像是卡在等输入）" % idle
            kill_tree(proc.pid)
            exit_code = 2
            break

        # B 同错循环
        with lock:
            worst = max(seen.items(), key=lambda kv: kv[1]) if seen else (None, 0)
        if worst[1] > max_loop:
            verdict, hit = "KILLED_LOOP", "同一个错误出现 %d 次（上限 %d），已掐断" % (
                worst[1], max_loop)
            kill_tree(proc.pid)
            exit_code = 2
            break

        time.sleep(0.25)

    th.join(timeout=3)
    for ln in lines:
        log(ln)

    detail = {
        "argv": argv, "verdict": verdict, "exit": exit_code, "hit": hit,
        "seconds": round(time.time() - t0, 2),
        "max_sec": max_sec, "max_loop": max_loop, "stall_sec": stall_sec,
        "distinct_fingerprints": len(seen),
        "lines": len(lines),
    }
    return verdict, exit_code, detail


# ---------------------------------------------------------------- 自测
def selftest():
    """三条硬线各自造一个真场景撞它。不许只看代码说"应该能拦住"。"""
    py = sys.executable
    cases = []

    def case_normal():
        v, c, d = guard([py, "-c", "print('hello'); print('VERDICT=PASS')"],
                        30, 3, 20, log=lambda *a: None)
        return "PASS" if (v == "FINISHED" and c == 0) else "FAIL(%s/%s)" % (v, c)

    def case_timeout():
        # 真跑 20 秒的进程，上限给 2 秒，必须被掐
        v, c, d = guard([py, "-c", "import time; time.sleep(20)"],
                        2, 3, 20, log=lambda *a: None)
        return "PASS" if (v == "KILLED_TIMEOUT" and c == 2) else "FAIL(%s/%s)" % (v, c)

    def case_loop():
        # 同一条失败刷 10 次，上限 3，必须被掐
        code = ("import time\n"
                "for i in range(50):\n"
                "    print('VERDICT=FAIL 目标路径不是 git 仓库')\n"
                "    time.sleep(0.05)\n")
        v, c, d = guard([py, "-c", code], 60, 3, 20, log=lambda *a: None)
        return "PASS" if (v == "KILLED_LOOP" and c == 2) else "FAIL(%s/%s/%s)" % (v, c, d.get("distinct_fingerprints"))

    def case_stall():
        # 完全不出声地睡着，心跳停跳必须能被发现
        v, c, d = guard([py, "-c", "import time; time.sleep(30)"],
                        60, 3, 2, log=lambda *a: None)
        return "PASS" if (v == "KILLED_STALL" and c == 2) else "FAIL(%s/%s)" % (v, c)

    def case_pass_through_exitcode():
        # 被包的程序自己报错，退出码要原样透传，不能被吞成 0
        v, c, d = guard([py, "-c", "import sys; print('boom'); sys.exit(7)"],
                        30, 3, 20, log=lambda *a: None)
        return "PASS" if (v == "FINISHED" and c == 7) else "FAIL(%s/%s)" % (v, c)

    def case_diff_errors_not_loop():
        # 真跑出错但错各不相同 —— 不该被当成死循环掐掉（防误杀）
        code = ("for i in range(8):\n"
                "    print('VERDICT=FAIL 第%d类问题' % i)\n")
        v, c, d = guard([py, "-c", code], 60, 3, 20, log=lambda *a: None)
        return "PASS" if v == "FINISHED" else "FAIL(%s)" % v

    cases = [
        ("正常跑完，退出码 0", "PASS", case_normal),
        ("超时：真跑 20 秒，上限 2 秒 → 掐断", "PASS", case_timeout),
        ("死循环：同一个错刷 10 次 → 掐断", "PASS", case_loop),
        ("卡死：一声不出睡 30 秒 → 掐断", "PASS", case_stall),
        ("被包程序报错，退出码原样透传", "PASS", case_pass_through_exitcode),
        ("八种不同的错，不许被误当成死循环", "PASS", case_diff_errors_not_loop),
    ]

    print("=" * 64)
    print("WATCHDOG 自测：每条硬线造一个真场景去撞（真起进程，真 kill）")
    print("=" * 64)
    ok = total = 0
    for name, want, fn in cases:
        total += 1
        try:
            got = fn()
        except Exception as e:
            got = "EXCEPTION:%s" % e
        good = got == want
        ok += 1 if good else 0
        print("[%s] %s" % ("OK  " if good else "判错!", name))
        if not good:
            print("        实得 %s" % got)
    print("-" * 64)
    print("SELFTEST=%d/%d" % (ok, total))
    print("WATCHDOG_SELFTEST=%s" % ("PASS" if ok == total else "FAIL"))
    return 0 if ok == total else 1


def main():
    ap = argparse.ArgumentParser(description="监察零件：在外面盯着，碰到硬线就掐断")
    ap.add_argument("cmd", choices=["run", "selftest"])
    ap.add_argument("--max-sec", type=int, default=DEFAULT_MAX_SEC)
    ap.add_argument("--max-loop", type=int, default=DEFAULT_MAX_LOOP)
    ap.add_argument("--stall-sec", type=int, default=DEFAULT_STALL_SEC)
    ap.add_argument("--label", default="watchdog")
    # 不能用 nargs=REMAINDER：它会抢在选项之前把 --max-sec 一起吞进位置参数，
    # 实测后果是 --max-sec 永远取默认值、而要盯的命令变成 "--max-sec" 开头直接崩。
    # 所以手工按 "--" 切：前半段给 argparse，后半段原样当命令。
    raw = sys.argv[1:]
    if "--" in raw:
        cut = raw.index("--")
        head, argv = raw[:cut], raw[cut + 1:]
    else:
        head, argv = raw, []
    a = ap.parse_args(head)

    if a.cmd == "selftest":
        return selftest()
    if not argv:
        print("没给要盯的命令。用法：python watchdog.py run -- python stack.py run --root ...")
        print("WATCHDOG_VERDICT=NO_COMMAND")
        return 2

    print("=" * 64)
    print("监察零件在盯：%s" % " ".join(argv[:4]) + (" ..." if len(argv) > 4 else ""))
    print("硬线：总时长 %d 秒 / 同错 %d 次 / 停跳 %d 秒" % (a.max_sec, a.max_loop, a.stall_sec))
    print("=" * 64)

    verdict, code, detail = guard(argv, a.max_sec, a.max_loop, a.stall_sec)

    sid = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, sid + ".json")
    detail["session"] = sid
    detail["label"] = a.label
    detail["at"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(detail, f, ensure_ascii=False, indent=2)

    print("-" * 64)
    print("WATCHDOG_VERDICT=%s" % verdict)
    print("WATCHDOG_HIT=%s" % (detail["hit"] or "无"))
    print("WATCHDOG_SECONDS=%s" % detail["seconds"])
    print("WATCHDOG_REPORT=%s" % path)
    return code


if __name__ == "__main__":
    import _lib as L
    sys.exit(L.main_guard(main, "watchdog"))
