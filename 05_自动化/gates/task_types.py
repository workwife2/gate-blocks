# -*- coding: utf-8 -*-
"""task_types.py —— 任务类型与各类型必过闸清单（2026-12-10）

为什么要有：
  同一套闸门用在"改代码"和"写文档"上，要求的证据根本不一样。
  改代码没有提交号、没有引用文档；写文档没有改动文件清单。
  以前靠运行时看缺什么就跳什么，等于给"临时豁免"留了门。
  现在把类型钉死在开工凭证里，类型定了，必过清单就定了，运行时不许改。

规则：类型必须在凭证里预先声明；不在表里的类型直接拒。
"""

TYPES = {
    "code": {
        "label": "改代码",
        "desc": "改源码、跑测试、提交。G3A 核提交与改动文件，G3B 核引用，G6 由控制器搬运。",
        "must": ["g1_start", "g2_repo", "g5_flow", "g6_handoff",
                 "g3a_commit", "g3b_ref", "g4_current"],
        "g7": "only_if_db",          # 只有触及数据库/记忆时才要求
    },
    "document": {
        "label": "写文档",
        "desc": "产文档、交引用。不算提交号，G3A 不适用。",
        "must": ["g1_start", "g2_repo", "g5_flow", "g6_handoff",
                 "g3b_ref", "g4_current"],
        "g7": "no",
    },
    "memory_experiment": {
        "label": "记忆实验",
        "desc": "动数据库、动记忆。八块全必过，G7 必须真学到东西。",
        "must": ["g1_start", "g2_repo", "g5_flow", "g6_handoff",
                 "g3a_commit", "g3b_ref", "g4_current"],
        "g7": "yes",
    },
}

ALL_TYPES = sorted(TYPES)


def required_for(task_type, touches_db=False):
    """这一类型必过的闸清单。touches_db 只在 code 类型下决定 G7 要不要加。"""
    t = TYPES.get(task_type)
    if not t:
        return None, "未知任务类型：%r（只认 %s）" % (task_type, "、".join(ALL_TYPES))
    must = list(t["must"])
    g7 = t.get("g7")
    if g7 == "yes" or (g7 == "only_if_db" and touches_db):
        must.append("g7_data")
    return must, ""


def not_required_for(task_type, touches_db=False):
    """这一类型明确不需要的闸——写进凭证，事后查"当初凭什么跳"。"""
    must, err = required_for(task_type, touches_db)
    if err:
        return [], err
    every = ["g1_start", "g2_repo", "g3a_commit", "g3b_ref",
             "g4_current", "g5_flow", "g6_handoff", "g7_data"]
    return [g for g in every if g not in must], ""


def validate(decl):
    """校验凭证里的任务类型声明。返回 (ok, 说明)。"""
    if not isinstance(decl, dict):
        return False, "凭证里没有任务类型声明（task_type）"
    tt = decl.get("task_type")
    if tt not in TYPES:
        return False, "任务类型 %r 不在允许清单里（%s）" % (tt, "、".join(ALL_TYPES))
    must, err = required_for(tt, bool(decl.get("touches_db")))
    if err:
        return False, err
    return True, "%s（%s）必过 %d 块：%s" % (
        tt, TYPES[tt]["label"], len(must), "、".join(must))


def _cli():
    """把类型表打出来。只是查询用，不改任何东西。"""
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "show":
        for k in ALL_TYPES:
            must, _ = required_for(k, True)
            print("%-18s %-8s 必过 %d 块：%s" % (k, TYPES[k]["label"], len(must), "、".join(must)))
        return 0
    print("/".join(ALL_TYPES))
    return 0


if __name__ == "__main__":
    import _lib as L
    sys.exit(L.main_guard(_cli, "task_types"))
