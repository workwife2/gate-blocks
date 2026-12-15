# -*- coding: utf-8 -*-
r"""闸门台 —— 独立桌面窗口。

双击即开，有任务栏图标、有标题栏、右上角能关；关掉即退出，不起服务器、不开端口。
页面每 10 秒自己重载，读的是盘上最新那份；窗口打开时会先在后台重画一次。

日志写在 _results\panel\panel.log，出问题看那里。
"""
import os
import sys
import time
import subprocess
import threading
from pathlib import Path

BASE = Path(__file__).resolve().parent
ROOT = BASE.parent.parent
HTML = BASE / "闸门流程.html"
LOG_DIR = BASE / "_results" / "panel"
LOG = LOG_DIR / "panel.log"


def log(msg):
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def pyw_exe():
    """用 pythonw 跑子进程，不弹黑窗。"""
    cur = Path(sys.executable)
    cand = cur.with_name("pythonw.exe")
    return str(cand if cand.exists() else cur)


def redraw():
    """重画一次页面，不阻塞窗口。"""
    script = BASE / "view_flow.py"
    if not script.exists():
        log("view_flow.py 不存在，跳过重画")
        return
    try:
        r = subprocess.run(
            [pyw_exe(), str(script)],
            cwd=str(BASE),
            timeout=180,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        log("redraw exit=%s %s" % (r.returncode, (r.stderr or b"")[:300]))
    except Exception as e:
        log("redraw 失败：%r" % (e,))


def screen_size():
    """拿屏幕尺寸；拿不到就给个保守值。"""
    try:
        import ctypes
        u = ctypes.windll.user32
        u.SetProcessDPIAware()
        return u.GetSystemMetrics(0), u.GetSystemMetrics(1)
    except Exception as e:
        log("取屏幕尺寸失败：%r" % (e,))
        return 1600, 1000


def main():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log("=== 启动，BASE=%s ===" % BASE)

    try:
        import webview
    except Exception as e:
        log("导入 webview 失败：%r" % (e,))
        _fallback_message("窗口组件没装好：%s" % e)
        return

    if not HTML.exists():
        log("页面不存在，先重画一次")
        redraw()

    if not HTML.exists():
        _fallback_message("页面还没生成：\n%s" % HTML)
        return

    sw, sh = screen_size()
    w = max(900, min(1340, sw - 80))
    h = max(600, min(920, sh - 120))
    log("屏幕 %sx%s，窗口 %sx%s" % (sw, sh, w, h))

    url = HTML.as_uri()
    log("窗口地址 %s" % url)

    window = webview.create_window(
        "闸门台",
        url=url,
        width=w,
        height=h,
        min_size=(800, 520),
        text_select=True,
        easy_drag=False,
    )
    log("窗口已创建，准备进入消息循环")

    threading.Thread(target=redraw, daemon=True).start()

    log("webview.start() 开始")
    webview.start(debug=False)
    log("=== webview.start() 返回，窗口已关闭 ===")


def _fallback_message(msg):
    """窗口库不可用时，用系统自己弹一个框，不静默失败。"""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, msg, "闸门台打不开", 0x10)
    except Exception:
        pass


if __name__ == "__main__":
    main()
