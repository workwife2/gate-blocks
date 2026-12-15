# 自组织 4.0 · 八闸门工作流（Gate Blocks）

> 一扇门 = 一张条件卡 + 一段不判事的调度代码。
> 判据全写在卡里，改条件只改卡，代码不动；八扇门共用同一块判事引擎。

## 1. 这是什么

一套本地运行的「质量闸门」工作流引擎，用 8 扇门把「一次任务从开工到收口」管成一条不能乱走的链：

先证明**位置和授权**正确 → 再证明**真的搬过去了** → 再证明**说的都是真的** → 最后证明**记住了**。

- 判据在卡里，不在代码的 `if` 里。改条件 = 改 JSON 卡，不用改 Python。
- 所有门共用一个判事引擎（`gates/_lib.py` + `gates/cond_engine.py`）：读卡、取值、比条件、出统一结果。
- 一扇门的结果带 `verdict / failed_conditions / skipped_ids / conds / cond_card_sha256`，
  前端只照它画，不自己算。
- `SKIPPED`（前提不满足所以没判）单独一色，不算 PASS。
- 改过闸门代码要人工签名；`integrity.py check` 一个字节不对就 FAIL。
- 每个版本落进版本仓（`verstore.py`），带哈希链，可回溯。

## 2. 八扇门

| 门 | 管什么 | 通过要看 |
|---|---|---|
| G1_START | 开工授权 | 任务卡、裁决、签发凭证都在且哈希对得上 |
| G2_REPO | 位置 | 项目根目录与约定的目录结构都在 |
| G3A_COMMIT | 提交落点 | 说的提交在 git 里找得到 |
| G3B_REF | 引用 | 说的每一行引用在盘上找得到原文 |
| G4_CURRENT | 当前版本 | 只有一个当前版本，版本仓一致 |
| G5_FLOW | 流程 | 本次任务的流程记录完整、顺序对 |
| G6_HANDOFF | 搬运 | 成品确实进了交付区，搬运本身留证据 |
| G7_DATA | 数据 | 收口后权重/台账真的动过 |

八扇门分四段：`start`（G2 → G5 → G1）→ `handoff`（G6）→ `submit`（G3A → G3B）→ `close`（G4 → G7）。

## 3. 目录结构

```
gate-blocks/                      ← 仓库根 = 项目根
├─ 05_自动化/
│   ├─ gates/            50 个文件
│   │   ├─ _lib.py           判事引擎骨架（读卡、取值、统一结果 emit）
│   │   ├─ cond_engine.py    条件求值器（条件语法、算子）
│   │   ├─ task_types.py     任务类型定义
│   │   ├─ blocks.json       八扇门在流程里的编排名单
│   │   ├─ g1_start.py … g7_data.py   八扇门（薄调度，不写判据）
│   │   ├─ workflow.py       按 blocks.json 编排一次 run（--resume 断点续跑）
│   │   ├─ stack.py          八门一次跑完 + 统一 run 结果
│   │   ├─ runner.py         单门运行器
│   │   ├─ view_flow.py      把 run 结果渲染成前端页面（不读卡、不算判据）
│   │   ├─ issue.py          造任务卡 / 签发凭证
│   │   ├─ integrity.py      签名与校验（配 anchor_store.py / ledger_chain.py）
│   │   ├─ human_sign.py     命令行签名（人填名字和理由）
│   │   ├─ integrity_manifest.json   签名清单（已脱敏，见第 7 节）
│   │   ├─ repair_loop.py / fixloop.py / preflight.py / attack_suite.py
│   │   ├─ agent_adapter.py / hub.py / reviewer.py / supervise.py / watchdog.py
│   │   ├─ red_p0_failopen.py / red_p1.py / red_p2.py / red_p3.py / red_stop_resume.py   红灯测试
│   │   └─ _run_all_selftest.py   全量自测入口
│   └─ verstore.py       版本仓（落版、哈希链、并发锁）
├─ 00_流程状态/
│   └─ AUDIT-A-20261213/   8 张条件卡（G1_START.cond.json … G7_DATA.cond.json）
├─ 怎么用.md              上手步骤（五分钟跑通）
├─ LICENSE               MIT
└─ README.md
```

条件卡必须放在 `00_流程状态/AUDIT-A-20261213/`：代码会从 `gates` 往上两级找这个目录
（环境变量 `G1_COND_CARD` 等可以覆盖）。仓库就是这个布局，直接把两级目录整个拷走即可。

## 4. 怎么跑

### 4.1 环境

- Python **3.12**（实测 3.12.10）；Windows 下命令都用 `python -B`（`-B` 不生成 `.pyc` —— 闸门目录里有 pyc 时签名台不让签）
- 无需第三方依赖

### 4.2 自测

```
cd 05_自动化\gates
python -B _run_all_selftest.py
```

本仓库 20 个套件里 **19 个过、1 个不过**：`red_p3` 的 C1 用例要 `05_自动化\worker_cred\run_worker.py`，
那份凭证相关代码没有开源（见第 7 节）。

### 4.3 第一次用先签一次

```
cd 05_自动化\gates
python -B integrity.py check        # 先看现在是什么状态
python -B integrity.py sign --by <你的名字> --reason <为什么>
python -B integrity.py check        # 必须 INTEGRITY=PASS，exit 0
```

> clone 下来直接 `check` 会是 FAIL：清单里记的是上游 45 个受签文件的哈希，其中 3 个做过脱敏（见第 7 节），
> 且外锚（`anchor_store` 的锚文件）不在仓库里。第一次用在你自己的目录里重新签一份即可。

### 4.4 跑一次

```
cd 05_自动化\gates
python -B workflow.py run --root <项目根> --run-id <任务号> --run-dir <任务目录> ^
  --task-type document --target <相对路径> --receipt <回执路径> --repo <项目根> ^
  --cards-manifest <卡清单> --staging <暂存目录>
```

- 按 `blocks.json` 里的顺序跑；前一门 FAIL，后面全 SKIP，不写交付。
- 八门一次出总结果用 `stack.py run --root <项目根> --run-id <任务号>`。
- 全部通过后结果落 `_results/`，前端用 `view_flow.py` 渲染。

### 4.5 断点续跑

```
python -B workflow.py run … --resume
```

只沿用**失败点之前**的可信 PASS 前缀：按原始执行顺序扫，遇到第一条 FAIL / NOT_SETUP 就从那里重跑；
前缀里证据被改过就整次 `RESUME=UNTRUSTED`（exit 7），不替它续。

### 4.6 改完闸门代码要签名

```
cd 05_自动化\gates
python -B integrity.py check     # 核清单，FAIL 就停下
python -B integrity.py sign --by <你的名字> --reason <为什么>
```

签名只能人来填（`human_sign.py` / 签名台）。

## 5. 四条铁律

1. 判据只放卡里，代码里不写业务 `if`。
2. 改条件只改卡；改代码必须重新人签。
3. `SKIPPED` 不是 `PASS`；缺证据不许判过。
4. 没门可绕：必经的门跳过就判 FAIL（`bypass` 一条都不许有）。

## 6. 参考的同类项目

| 项目 | 做法 | 我们借了什么 |
|---|---|---|
| Airflow | DAG、task 状态 success / failed / upstream_failed / skipped、重试 | 上游失败 → 下游 SKIPPED；重试 |
| Temporal | Durable Execution，保存每步进度，失败从断点续跑 | `--resume` 断点续跑 |
| GitHub Actions | job `needs` 依赖、Environment 人工审批 | 显式依赖、人工签名 |
| LangGraph | `interrupt()` 暂停 + checkpointer + 恢复 | 中断 → 存状态 → 恢复 |
| Prefect | 开源编排、可观测 | 可观测性 |
| SonarQube Quality Gate | 一组质量条件全满足才 PASS | 「全条件过才 PASS」的思路；我们把条件写进外置卡里 |

不一样的地方：判据外置到条件卡（改卡不改码）、签名只能人做、一个字节不对完整性校验就 FAIL、
版本仓与签名清单外锚（防止把清单整个重签）。

## 7. 开源状态、脱敏与存证

- 核心 36 文件已做上链存证（打包 SHA-256 `0f44a8fb9e3ec64fd7fb69792c1d304626a49cc46f151aa16cd50944a5ab1555`，2026-12-15）。
- 本仓库是在那 36 文件基础上补齐了依赖后的**可运行版**（`05_自动化/gates` 50 个文件 + `verstore.py` + 8 张卡）。
  比原包多出来的（`anchor_store.py`、`repair_loop.py`、`fixloop.py`、`agent_adapter.py`、`hub.py` 等）
  都是跑自测 / 跑 workflow 必需的代码。
- **脱敏 6 个文件**：
  - `gates/g1_start.py`（4 处）、`gates/workflow.py`（1 处）：测试里的署名示例 → `<签名人>`
  - `gates/integrity_manifest.json`：`by` → `<签名人>`、`gates_dir` → `<项目根>\05_自动化\gates`，并按原规则重算清单 `sha`
  - `gates/anchor_store.py`、`gates/human_sign.py`、`gates/ledger_chain.py`：外锚目录原来写死为本机绝对路径，改成按仓库位置向上四级推出 `_工作流外锚`，可用环境变量 `GATE_ANCHOR_DIR` 覆盖
  - 所以这几个文件与存证包里的同名文件**哈希不同**，这是有意的。
- 原包里的 `怎么用.md` 是一份与本仓库无关的旧文档，本仓库换成了新写的八闸门版 `怎么用.md`。
- **没开源的东西**（不在仓库里）：`05_自动化/worker_cred/`（worker 凭证相关，含本机用户名）、
  `_results/`、证据目录、台账、外锚、`code_versions`（真实版本数据）、`05_自动化` 里其它不属于闸门的脚本（bus / orchestrator / errgate 等）。
- 因此 `python -B _run_all_selftest.py` 在仓库里是 **19/20**，唯一不过的是 `red_p3` 的 C1「run_worker 存在」——它要的正是没开源的 `worker_cred\run_worker.py`。
- 许可：**MIT**（见 `LICENSE`）。
