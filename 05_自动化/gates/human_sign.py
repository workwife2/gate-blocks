# -*- coding: utf-8 -*-
"""人签入口：由你亲手执行，AI 不代签。
双击 我签闸门变更.cmd 即可，或：python human_sign.py [--anchor 绝对路径]
"""
import argparse
import os
import subprocess
import sys

GATES = os.path.dirname(os.path.abspath(__file__))
if GATES not in sys.path:
    sys.path.insert(0, GATES)
import anchor_store as AS
SPEC_ANCHOR = AS.DEFAULT


def resolve_anchor(arg):
    """定死这次签的是哪一份锚，返回 (绝对路径, 错误)。

    闸门读的永远是固定那一份；签的时候指了另一个文件，签完闸门去原位验
    一样验不过 —— 白签一场，还留下「已经签过」的错觉。
    """
    spec = os.path.abspath(SPEC_ANCHOR)
    if arg is None or not str(arg).strip():
        return spec, None
    raw = str(arg).strip()
    if not os.path.isabs(raw):
        return None, ("--anchor 必须是绝对路径，给的是 %r。"
                      "相对路径会跟着当前目录变成另一个文件，"
                      "签出来的锚和闸门读的不是同一份。" % raw)
    got = os.path.abspath(raw)
    if os.path.normcase(got) != os.path.normcase(spec):
        return None, ("--anchor 和规范锚不一致，拒签：\n"
                      "  你给的：%s\n  闸门读：%s\n"
                      "两处不是同一个文件时，签了也白签。" % (got, spec))
    return got, None


def line(s="-", n=64):
    print(s * n)


def main(argv=None):
    ap = argparse.ArgumentParser(description="闸门变更人签")
    ap.add_argument("--anchor", default=None,
                    help="锚的绝对路径；不给就用规范那一份")
    a = ap.parse_args(argv)

    anchor, aerr = resolve_anchor(a.anchor)
    if aerr:
        print("\n[STOP] " + aerr)
        return 4

    line("=")
    print("闸门变更签名")
    print("这一步只有你能做：签字的人必须是你自己动手。")
    print("AI 代签 = 自己给自己发通行证，整条闸门链就白搭了。")
    line("=")
    print("最终锚路径：%s" % anchor)

    who = input("\n你的名字（打什么都行，只要是你自己在打）：").strip()
    if not who:
        print("\n没输名字，什么都没改。")
        return 2

    why = input("一句话理由（可留空，直接回车）：").strip()
    if not why:
        why = "确认本轮闸门变更"

    print()
    line()
    print("签名人：", who)
    print("理由：", why)
    print("锚：", anchor)
    print("范围：gates 下全部受签文件，外加更新项目外锚")
    line()
    ok = input("确认？输入 y 再回车（其它键取消）：").strip().lower()
    if ok not in ("y", "yes", "是", "确认"):
        print("\n取消了，盘上什么都没动。")
        return 3

    cmd = [sys.executable, "integrity.py", "sign",
           "--by", who, "--reason", why, "--anchor", anchor]
    print("\n开始签名……\n")
    r = subprocess.run(cmd, cwd=GATES, capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    if r.stdout:
        print(r.stdout)
    if r.stderr:
        print(r.stderr)
    print("退出码", r.returncode)
    print("锚文件：%s" % anchor)
    if r.returncode == 0:
        print("\n签好了。回到对话说一句，让 ALITA 复核一次。")
    else:
        print("\n没签成，把上面的报错原样贴回对话。")
    return r.returncode


if __name__ == "__main__":
    import _lib as L
    sys.exit(L.main_guard(main, "human_sign"))
