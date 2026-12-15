# -*- coding: utf-8 -*-
"""g3a_commit.py —— 闸3A · 提交真实性（和“引用真实性”拆开，这是两件不同的物理事实）

证据：14 份执行回执里写「提交状态」的是 0 份；
F2-03D 第 72 行仍写「尚未提交」，而 f2602b1 实际存在于 3.0 仓库。
F2-03D 回执 89 行，通篇找不到“提交状态”这个字段。

判据（只认 git 对象库和盘上文字）：
  1. 回执文件必须存在（没有 = NOT_SETUP）
  2. 回执必须有「提交状态」这一行（W-14）
  3. 回执里的提交号必须是 40 位十六进制，而且：
       git cat-file -e <sha>^{commit} 必须成功（对象真的存在）
       git merge-base --is-ancestor <sha> HEAD 必须成功（真的在这条历史上）
  4. 回执如果写「尚未提交 / 未提交 / 被权限拒绝」，而仓库里其实已经有提交，
     判定回执过期未改（W-13）
  5. 回执说的仓库路径必须存在且是 git 仓库

用法：
  python g3a_commit.py check --root D:\\... --repo D:\\...\\自组织_skills_3.0 --receipt 执行回执.md
  python g3a_commit.py selftest
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib as L
import cond_engine as CE

GATE_ID = "G3A_COMMIT"
VERSION = "1.2.1"

SHA40 = re.compile(r"\b([0-9a-f]{40})\b")
UNSUBMITTED = re.compile(r"(尚未提交|还未提交|没有提交|未提交|被权限拒绝|提交被拒)")
FIELD = "提交状态"
CHANGED = "改动文件"


def _find_receipt(a):
    cand = []
    if a.receipt:
        cand.append(a.receipt if os.path.isabs(a.receipt) else os.path.join(a.root, a.receipt))
    if a.run_dir:
        for name in ("执行回执.md", "exec.md"):
            cand.append(os.path.join(a.run_dir, name))
    return next((p for p in cand if os.path.exists(p)), "")


def _repo_of(a, receipt_path):
    if a.repo:
        return a.repo
    if a.run_dir:
        return a.run_dir
    return os.path.dirname(receipt_path) if receipt_path else (a.root or "")


def _legacy_check(a):
    reasons = []
    inputs = {}
    measured = {}

    receipt = _find_receipt(a)
    if not receipt:
        return L.NOT_SETUP, [
            "这一步没有执行回执，或者回执里没有提交状态可核",
            "接入办法：交卷时交执行回执，必须有一行「提交状态：已提交 <40位提交号>」",
        ], {}, measured

    inputs[os.path.basename(receipt)] = L.sha256_file(receipt)
    body = L.read_text(receipt)
    measured["receipt"] = os.path.basename(receipt)

    if FIELD not in body:
        reasons.append("回执里没有「%s」这一行（W-14：事后没法核到底提交了没有）" % FIELD)

    repo = _repo_of(a, receipt)
    measured["repo"] = repo
    if not repo or not os.path.isdir(repo):
        return L.FAIL, reasons + ["仓库路径不存在：%s" % repo], inputs, measured

    code, out = L.git(repo, "rev-parse", "--show-toplevel")
    if code != 0:
        return L.FAIL, reasons + ["这不是一个 git 仓库：%s" % repo], inputs, measured
    measured["repo_top"] = out.splitlines()[-1] if out.splitlines() else ""

    # 回执说没提交，但仓库里有提交 → 回执过期（W-13）
    if UNSUBMITTED.search(body):
        code, log = L.git(repo, "log", "--oneline", "-3")
        if code == 0 and log.strip():
            reasons.append("回执写「尚未提交/被拒绝」，但仓库已有提交（%s）—— 回执过期没改"
                           % log.splitlines()[0][:50])

    # 提交号：以「提交状态」那一行为准，找不到就全篇找
    lines = [l for l in body.splitlines() if FIELD in l]
    scope = "\n".join(lines) if lines else body

    # 先把 40 位都拿出来；回执里可能有多个，全都要能核到
    shas = list(dict.fromkeys(SHA40.findall(scope))) or list(dict.fromkeys(SHA40.findall(body)))
    measured["shas"] = shas

    if not shas:
        reasons.append("回执里找不到 40 位提交号，提交这件事不可核")
    else:
        for sha in shas:
            c1, _ = L.git(repo, "cat-file", "-e", sha + "^{commit}")
            if c1 != 0:
                reasons.append("提交号 %s 在这个仓库里不存在（git cat-file 找不到）" % sha[:12])
                continue
            c2, _ = L.git(repo, "merge-base", "--is-ancestor", sha, "HEAD")
            if c2 != 0:
                reasons.append("提交 %s 不是 HEAD 的祖先（它不在当前这条历史上）" % sha[:12])
                continue
            c3, who = L.git(repo, "log", "-1", "--format=%h %ad %s", "--date=short", sha)
            measured["sha_ok_%s" % sha[:8]] = who[:70]

    # 这次提交到底改了哪些文件，得由 git 说，不能由回执自己说
    declared = []
    if [l for l in body.splitlines() if CHANGED in l]:
        for l in [l for l in body.splitlines() if CHANGED in l]:
            seg = l.split(CHANGED, 1)[1].lstrip("：: ")
            for part in re.split(r"[、，,;；\s]+", seg):
                part = part.strip().strip("`\"'")
                if part and ("." in part or "/" in part or "\\" in part):
                    declared.append(part)
    declared = list(dict.fromkeys(declared))
    measured["changed_declared"] = declared[:10]

    if not declared:
        reasons.append("回执没登记「改动文件」：查不出这次提交到底改了哪些文件")
    else:
        actual = set()
        for sha in shas[:3]:
            # --root 必须有：首次提交（root commit）不加它对不上任何文件，
            # 会让“提交是真的、文件也对”被误判成造假
            c, listing = L.git(repo, "diff-tree", "--root", "--no-commit-id",
                               "--name-only", "-r", sha)
            if c == 0:
                for f_ in listing.splitlines():
                    key = f_.strip().replace("\\", "/").lstrip("./")
                    if key:
                        actual.add(key)
        measured["changed_actual"] = sorted(actual)[:10]
        for d_ in declared:
            key = d_.replace("\\", "/").lstrip("./")
            if key not in actual:
                reasons.append("回执说这次改了 %s，但这个提交里没有这个文件" % d_)

    if reasons:
        return L.FAIL, reasons, inputs, measured
    return L.PASS, ["回执里的 %d 个提交号都在这个仓库的历史上" % len(shas)], inputs, measured


# ---------------------------------------------------------------- 按条件卡判
CARD_ENV = "G3A_COND_CARD"
CARD_AUDIT_REL = os.path.join("00_流程状态", "AUDIT-A-20261213", "G3A_COMMIT.cond.json")


def card_paths():
    here = os.path.dirname(os.path.abspath(__file__))
    up2 = os.path.dirname(os.path.dirname(here))
    out = []
    if os.environ.get(CARD_ENV):
        out.append(os.environ[CARD_ENV])
    out.append(os.path.join(up2, CARD_AUDIT_REL))
    return out


def load_cond_card():
    """读条件卡。找不到或读坏了返回 (None, "")，由调用方退回写死的判据并明说。"""
    for cp in card_paths():
        if os.path.exists(cp):
            data, _err, sha = L.read_json_with_sha(cp)
            if data is not None and isinstance(data, dict) and data.get("conds"):
                data["_raw_sha256"] = sha
                return data, cp
    return None, ""


def _gather_commit_facts(a, receipt, body):
    """只取事实，不判。

    返回 (facts, tagged, inputs, measured)：
      facts  —— 交给条件卡比的值，键名跟卡里 {{extra.名字}} 对齐；
      tagged —— [(条件 id, 原因文本)]；
    这里的循环顺序是物理依赖（仓库不是 git，就谈不上提交号在不在库里），
    不是判据；过不过由卡上的 range 说了算。
    """
    facts = {}
    tagged = []
    inputs = {}
    measured = {}

    field_lines = [l for l in body.splitlines() if FIELD in l]
    measured["field_lines"] = len(field_lines)

    repo = _repo_of(a, receipt)
    measured["repo"] = repo

    repo_exists = bool(repo) and os.path.isdir(repo)
    is_repo = False
    if repo_exists:
        code, out = L.git(repo, "rev-parse", "--show-toplevel")
        is_repo = (code == 0)
        lines = [x for x in (out or "").splitlines() if x.strip()]
        if is_repo and lines:
            measured["repo_top"] = lines[-1]

    # 回执写「尚未提交/被拒绝」，但仓库里已经有提交 → 回执过期
    unsent = []
    if is_repo and UNSUBMITTED.search(body):
        code, log = L.git(repo, "log", "--oneline", "-3")
        if code == 0 and log.strip():
            t = ("回执写「尚未提交/被拒绝」，但仓库已有提交（%s）—— 回执过期没改"
                 % log.splitlines()[0][:50])
            unsent.append(t)
            tagged.append(("C7", t))

    # 提交号：以「提交状态」那一行为准，找不到就全篇找
    scope = "\n".join(field_lines) if field_lines else body
    shas = list(dict.fromkeys(SHA40.findall(scope))) or list(dict.fromkeys(SHA40.findall(body)))
    measured["shas"] = shas

    not_in_obj, not_anc = [], []
    if is_repo:
        for sha in shas:
            c1, _ = L.git(repo, "cat-file", "-e", sha + "^{commit}")
            if c1 != 0:
                t = "提交号 %s 在这个仓库里不存在（git cat-file 找不到）" % sha[:12]
                not_in_obj.append(t)
                tagged.append(("C3", t))
                continue
            c2, _ = L.git(repo, "merge-base", "--is-ancestor", sha, "HEAD")
            if c2 != 0:
                t = "提交 %s 不是 HEAD 的祖先（它不在当前这条历史上）" % sha[:12]
                not_anc.append(t)
                tagged.append(("C4", t))
                continue
            c3, who = L.git(repo, "log", "-1", "--format=%h %ad %s", "--date=short", sha)
            measured["sha_ok_%s" % sha[:8]] = who[:70]

    # 这次提交到底改了哪些文件，得由 git 说，不能由回执自己说
    declared = []
    for l in body.splitlines():
        if CHANGED in l:
            seg = l.split(CHANGED, 1)[1].lstrip("：: ")
            for part in re.split(r"[、，,;；\s]+", seg):
                part = part.strip().strip("`\"'")
                if part and ("." in part or "/" in part or "\\" in part):
                    declared.append(part)
    declared = list(dict.fromkeys(declared))
    measured["changed_declared"] = declared[:10]

    miss = []
    if is_repo and declared:
        actual = set()
        for sha in shas[:3]:
            # --root 必须有：首次提交（root commit）不加它对不上任何文件
            c, listing = L.git(repo, "diff-tree", "--root", "--no-commit-id",
                               "--name-only", "-r", sha)
            if c == 0:
                for f_ in listing.splitlines():
                    key = f_.strip().replace("\\", "/").lstrip("./")
                    if key:
                        actual.add(key)
        measured["changed_actual"] = sorted(actual)[:10]
        for d_ in declared:
            key = d_.replace("\\", "/").lstrip("./")
            if key not in actual:
                t = "回执说这次改了 %s，但这个提交里没有这个文件" % d_
                miss.append(t)
                tagged.append(("C9", t))

    facts["提交状态行数"] = len(field_lines)
    facts["提交号个数"] = len(shas)
    facts["对象库里没有"] = " | ".join(not_in_obj)
    facts["不在当前历史上"] = " | ".join(not_anc)
    facts["仓库不存在"] = "" if repo_exists else ("仓库路径不存在：%s" % repo)
    facts["不是git仓库"] = "" if (not repo_exists or is_repo) else ("这不是一个 git 仓库：%s" % repo)
    facts["回执说未提交但仓库有提交"] = " | ".join(unsent)
    facts["改动文件条数"] = len(declared)
    facts["声明文件不在提交里"] = " | ".join(miss)
    facts["能核提交号"] = is_repo
    return facts, tagged, inputs, measured


def check(a):
    """v1.2.0 起按条件卡判：9 条判据全在卡里，这里只负责把盘上的事实交给引擎去比。

    卡不在才退回 _legacy_check，并在 reasons 里明说退回了 —— 不许悄悄退回。
    """
    receipt = _find_receipt(a)
    if not receipt:
        return L.NOT_SETUP, [
            "这一步没有执行回执，或者回执里没有提交状态可核",
            "接入办法：交卷时交执行回执，必须有一行「提交状态：已提交 <40位提交号>」",
        ], {}, {}

    body = L.read_text(receipt)
    base_inputs = {os.path.basename(receipt): L.sha256_file(receipt)}
    base_measured = {"receipt": os.path.basename(receipt)}

    card, card_file = load_cond_card()
    if card is None:
        verdict, reasons, inputs, m = _legacy_check(a)
        return verdict, list(reasons) + [
            "条件卡没找到（找过：%s），这一轮退回写死的判据" % "；".join(card_paths())], inputs, m

    facts, tagged, inputs, measured = _gather_commit_facts(a, receipt, body)
    measured.update(base_measured)

    ctx = CE.Ctx({}, a.root or "", extra=facts)
    rows = CE.evaluate(card, ctx)
    passed, bad = CE.judge(card, rows)
    bad_ids = set(r["id"] for r in bad)

    explained = set(cid for cid, _t in tagged)
    reasons = [t for cid, t in tagged if cid in bad_ids]
    reasons += [CE.row_reason(r) for r in bad if r["id"] not in explained]
    reasons += CE.warn_reasons(rows)

    ctx.inputs.update(base_inputs)
    ctx.inputs.update(inputs)

    measured.update(L.cond_card_meta(card, card_file))
    measured["conds"] = CE.summary(rows)
    measured["failed"] = [r["id"] for r in bad]
    measured["skipped"] = [r["id"] for r in rows if r["state"] == "skip"]

    if os.environ.get("G3A_SHADOW"):
        lv, lr, _li, _lm = _legacy_check(a)
        now = L.PASS if passed else L.FAIL
        print("SHADOW_LEGACY=%s" % lv)
        print("SHADOW_CARD=%s" % now)
        print("SHADOW_SAME=%s" % ("YES" if lv == now else "NO"))
        if lv != now:
            print("SHADOW_LEGACY_REASONS=%s" % " | ".join(lr))

    if passed:
        return L.PASS, ["回执里的 %d 个提交号都在这个仓库的历史上，声明的 %d 个改动文件都在对应提交里"
                        % (facts.get("提交号个数", 0), facts.get("改动文件条数", 0))], ctx.inputs, measured
    return L.FAIL, reasons, ctx.inputs, measured


# ---------------------------------------------------------------- 自测
def selftest():
    import subprocess
    import tempfile

    def mk_repo():
        d = tempfile.mkdtemp(prefix="g3a_")
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        subprocess.run(["git", "init"], cwd=d, capture_output=True, env=env)
        open(os.path.join(d, "a.txt"), "w", encoding="utf-8").write("1\n")
        subprocess.run(["git", "add", "."], cwd=d, capture_output=True, env=env)
        subprocess.run(["git", "commit", "-m", "first"], cwd=d, capture_output=True, env=env)
        _, sha = L.git(d, "rev-parse", "HEAD")
        return d, sha.strip(), env

    def A(root, repo=None, receipt=None, run_dir=None):
        return type("A", (), {"root": root, "repo": repo, "receipt": receipt, "run_dir": run_dir})

    def case_none():
        return check(A(tempfile.mkdtemp(prefix="g3a_")))[0]

    def case_good():
        d, sha, _ = mk_repo()
        r = os.path.join(d, "执行回执.md")
        open(r, "w", encoding="utf-8").write(
            "# 执行回执\n提交状态：已提交 %s\n改动文件：a.txt\n" % sha)
        return check(A(d, repo=d, receipt=r))[0]

    def case_no_field():
        d, sha, _ = mk_repo()
        r = os.path.join(d, "执行回执.md")
        open(r, "w", encoding="utf-8").write("# 执行回执\n三件事都做了。\n")
        return check(A(d, repo=d, receipt=r))[0]

    def case_fake_sha():
        d, _, _ = mk_repo()
        r = os.path.join(d, "执行回执.md")
        open(r, "w", encoding="utf-8").write("# 执行回执\n提交状态：已提交 %s\n" % ("a" * 40))
        return check(A(d, repo=d, receipt=r))[0]

    def case_unsent_but_committed():
        d, _, _ = mk_repo()
        r = os.path.join(d, "执行回执.md")
        open(r, "w", encoding="utf-8").write("# 执行回执\n提交状态：尚未提交，被权限拒绝\n")
        return check(A(d, repo=d, receipt=r))[0]

    def case_not_ancestor():
        d, first, env = mk_repo()
        _, cur = L.git(d, "branch", "--show-current")
        main = cur.strip() or "master"
        # 另起一条无关分支做提交，做完切回主分支
        subprocess.run(["git", "checkout", "--orphan", "side"], cwd=d, capture_output=True, env=env)
        open(os.path.join(d, "b.txt"), "w", encoding="utf-8").write("2\n")
        subprocess.run(["git", "add", "."], cwd=d, capture_output=True, env=env)
        subprocess.run(["git", "commit", "-m", "side"], cwd=d, capture_output=True, env=env)
        _, side = L.git(d, "rev-parse", "HEAD")
        # 切回主分支：此刻 HEAD 不在 side 上，才算真的“不在历史上”
        subprocess.run(["git", "checkout", main], cwd=d, capture_output=True, env=env)
        r = os.path.join(d, "执行回执.md")
        open(r, "w", encoding="utf-8").write("# 执行回执\n提交状态：已提交 %s\n" % side.strip())
        return check(A(d, repo=d, receipt=r))[0]

    def case_not_a_repo():
        d = tempfile.mkdtemp(prefix="g3a_")
        r = os.path.join(d, "执行回执.md")
        open(r, "w", encoding="utf-8").write("# 执行回执\n提交状态：已提交 %s\n" % ("b" * 40))
        return check(A(d, repo=d, receipt=r))[0]

    def case_changed_not_in_commit():
        d, sha, _ = mk_repo()
        r = os.path.join(d, "执行回执.md")
        open(r, "w", encoding="utf-8").write(
            "# 执行回执\n提交状态：已提交 %s\n改动文件：不存在的文件.py\n" % sha)
        return check(A(d, repo=d, receipt=r))[0]

    cases = [
        ("没有执行回执（现状）", L.NOT_SETUP, case_none),
        ("回执写明已提交、提交号真在历史上", L.PASS, case_good),
        ("回执没有提交状态这一行", L.FAIL, case_no_field),
        ("提交号是编的", L.FAIL, case_fake_sha),
        ("回执说尚未提交但仓库已有提交", L.FAIL, case_unsent_but_committed),
        ("提交不在 HEAD 历史上", L.FAIL, case_not_ancestor),
        ("给的目录不是 git 仓库", L.FAIL, case_not_a_repo),
        ("提交存在但不含声明文件", L.FAIL, case_changed_not_in_commit),
    ]
    return L.selftest_suite(GATE_ID, VERSION, cases)


if __name__ == "__main__":
    sys.exit(L.main_guard(
        lambda: L.main_gate(GATE_ID, VERSION, "提交真实性", check, selftest),
        "g3a_commit"))
