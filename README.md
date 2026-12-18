# 自组织 4.0 · 八闸门工作流（Gate Blocks）

> 一扇门 = 一张条件卡 + 一段不判事的调度代码。
> 判据全写在卡里，改条件只改卡，代码不动；八扇门共用同一块判事引擎。

## 1. 这是什么

一套本地运行的「质量闸门」工作流引擎，用 8 扇门把「一次任务从开工到收口」管成一条不能乱走的链：

先证明**位置和授权**正确 → 再证明**真的搬过去了** → 再证明**说的都是真的** → 最后证明**记住了**。

一句话：**每道门只认盘上的事实**——文件在不在、哈希对不对、提交找不找得到、引用的原文有没有——不认「我都做完了」。

- 判据在卡里，不在代码的 `if` 里。改条件 = 改 JSON 卡，不用改 Python。
- 所有门共用一个判事引擎（`gates/_lib.py` + `gates/cond_engine.py`）：读卡、取值、比条件、出统一结果。
- 一扇门的结果带 `verdict / failed_conditions / skipped_ids / conds / cond_card_sha256`，前端只照它画，不自己算。
- `SKIPPED`（前提不满足所以没判）单独一色，不算 PASS。
- 改过闸门代码要人工签名；`integrity.py check` 一个字节不对就 FAIL。
- 每个版本落进版本仓（`verstore.py`），带哈希链，可回溯。

## 2. 为什么做这个

和 AI 一起干活，最常撞见的不是「不会做」，是「说做完了，但盘上看不到」：文件不在说在、引用的那一行找不到原文、改完一版不知道哪个才是当前版本、「通过了」只有一句口头话、过两天换个 AI 接手又开始信口开河。

这些事人盯不住，也不该靠盯。办法是把每一次「算不算过关」写成一张**条件卡**：这关管什么、有什么才能过、有什么就直接拒、不过了会怎样、谁验、证据落在哪个文件。代码只管读卡、比条件、出结果，不在代码里藏私货判断。

于是有了这套东西：**判据外置、一扇门一张卡、八扇门排成一条链、结果只认盘上证据。**

## 3. 八扇门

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

## 4. 目录结构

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
│   │   ├─ integrity_manifest.json   签名清单（已脱敏，见第 9 节）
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

## 5. 怎么用

### 5.1 环境

- Python **3.12**（实测 3.12.10）；Windows 下命令都用 `python -B`（`-B` 不生成 `.pyc` —— 闸门目录里有 pyc 时签名台不让签）
- 无需第三方依赖

### 5.2 自测

```
cd 05_自动化\gates
python -B _run_all_selftest.py
```

本仓库 20 个套件里 **19 个过、1 个不过**：`red_p3` 的 C1 用例要 `05_自动化\worker_cred\run_worker.py`，
那份凭证相关代码没有开源（见第 9 节）。

### 5.3 第一次用先签一次

```
cd 05_自动化\gates
python -B integrity.py check        # 先看现在是什么状态
python -B integrity.py sign --by <你的名字> --reason <为什么>
python -B integrity.py check        # 必须 INTEGRITY=PASS，exit 0
```

> clone 下来直接 `check` 会是 FAIL：清单里记的是上游 45 个受签文件的哈希，其中 3 个做过脱敏（见第 9 节），
> 且外锚（`anchor_store` 的锚文件）不在仓库里。第一次用在你自己的目录里重新签一份即可。

### 5.4 跑一次

```
cd 05_自动化\gates
python -B workflow.py run --root <项目根> --run-id <任务号> --run-dir <任务目录> ^
  --task-type document --target <相对路径> --receipt <回执路径> --repo <项目根> ^
  --cards-manifest <卡清单> --staging <暂存目录>
```

- 按 `blocks.json` 里的顺序跑；前一门 FAIL，后面全 SKIP，不写交付。
- 八门一次出总结果用 `stack.py run --root <项目根> --run-id <任务号>`。
- 全部通过后结果落 `_results/`，前端用 `view_flow.py` 渲染。

### 5.5 断点续跑

```
python -B workflow.py run … --resume
```

只沿用**失败点之前**的可信 PASS 前缀：按原始执行顺序扫，遇到第一条 FAIL / NOT_SETUP 就从那里重跑；
前缀里证据被改过就整次 `RESUME=UNTRUSTED`（exit 7），不替它续。

### 5.6 改完闸门代码要签名

```
cd 05_自动化\gates
python -B integrity.py check     # 核清单，FAIL 就停下
python -B integrity.py sign --by <你的名字> --reason <为什么>
```

签名只能人来填（`human_sign.py` / 签名台）。

### 5.7 和 16 步工作模式怎么接

这套闸门可以和「工作模式」的 16 步（A 沟通 → B 定规格 → C 验证先行 → D 收尾）配合用，插在四个位置：

| 环节 | 什么时候 | 命令 |
|---|---|---|
| 开工前 | 沟通、定规格做完，动手之前 | `python -B runner.py run --root <项目根> --phase start`（G2 → G5 → G1） |
| 交接 | 交接做完 | `--phase handoff`（G6） |
| 交卷 | 产物落盘之后 | `--phase submit`（G3A → G3B） |
| 收口 | 收尾阶段 | `--phase close`（G4 → G7） |

只用闸门、不用工作模式也行：直接按 5.3～5.5 跑。

## 6. 四条铁律

1. 判据只放卡里，代码里不写业务 `if`。
2. 改条件只改卡；改代码必须重新人签。
3. `SKIPPED` 不是 `PASS`；缺证据不许判过。
4. 没门可绕：必经的门跳过就判 FAIL（`bypass` 一条都不许有）。

## 7. 来源与归属：哪些是我们做的，哪些不是

### 7.1 这个仓库里，是我们自己做的

| 东西 | 在哪 | 说明 |
|---|---|---|
| 八扇门的划分与顺序 | `gates/blocks.json`、`g1_start.py … g7_data.py` | 哪八扇门、各管什么、先走哪扇后走哪扇，是我们定的 |
| 条件卡外置 | `00_流程状态/AUDIT-A-20261213/*.cond.json` | 判据从代码搬到卡里，改条件不用改代码 |
| 判事引擎 | `gates/_lib.py`、`gates/cond_engine.py` | 读卡、取值、比条件、统一格式出结果 |
| 完整性与签名 | `gates/integrity.py`、`integrity_manifest.json`、`anchor_store.py`、`ledger_chain.py`、`human_sign.py` | 改闸门必须人签；一个字节不对就 FAIL；外锚 + 哈希链 |
| 版本仓 | `05_自动化/verstore.py` | 落版、哈希链、并发锁 |
| 断点续跑 | `gates/workflow.py --resume` | 只沿用失败点之前的可信前缀；前缀被改过就 `RESUME=UNTRUSTED`（exit 7） |
| 返工闭环 | `gates/repair_loop.py`、`fixloop.py`、`preflight.py` | 被拦后出待修单，同一份答案不许重复推，到顶锁死 |
| 攻击样例与红灯测试 | `gates/attack_suite.py`、`red_p*.py`、`red_stop_resume.py` | 故意用反例看闸门会不会放过 |
| 前端渲染 | `gates/view_flow.py` | 只照 run 结果画，不读卡、不算判据 |
| 闸门台 | `gates/闸门台.pyw`、`open_panel.cmd` 等 | 本机面板：看流程、签名 |

### 7.2 从土豆姐和另一位博主（Matt Pocock）那里知道的信息

除了闸门，我们还有一条 16 步「工作模式」。它用到的技能和提示词，出自两位博主公开分享的 skill 包。**它们不在这个仓库里**（本仓库只放闸门代码），但该交代的出处要交代清楚：

| 来源 | 拿到的 | 用在工作模式的哪一步 |
|---|---|---|
| **土豆姐**（pstack；技能在 `cursor/plugins` 仓库的 `pstack/skills/`） | `in-your-own-words`（复述确认）、`create-verification-skill`（先造验证尺子）；另有 5 段没装原版、照原文抄成提示词的：sharpen 磨具体、correct + no-prose 用检查搭环境、principle-prove-it-works 证明、bro 说人话、no-prose 删空话 | A4、C1；提示词：A3、C3、C4、D2、D3 |
| **Matt Pocock**（`mattpocock/skills`） | `grilling`（追问）、`to-spec`（压规格）、`to-tickets`（拆票）、`tdd`（先红后绿）、`retro`（复盘）、`handoff`（交接）、`improve-codebase-architecture`（改架构） | A1、B1、B2、C2、C5、D1、D4 |
| `anthropics/skills` | `webapp-testing` | C2 |
| 一个讲 AI 工作流 skill 的视频 | 「16 步」的先后顺序：A 沟通 → B 定规格 → C 验证先行 → D 收尾 | 整条工作模式 |

- 这些 skill 的原文版权归原作者，我们只引用；把它们串成 16 步顺序、配账本（`flow_state.py`）、配自组织技能，是我们做的。
- 「自组织」那几个技能（`自组织__沟通 / reframe / 验证先行 / 下一步 / 工作模式 / 全流程`）是按上面这些做法写的，和闸门是两套东西。

### 7.3 参考过的同类开源项目

只参考了理念，没有用它们的代码：

| 项目 | 做法 | 我们借了什么 |
|---|---|---|
| Airflow | DAG、task 状态 success / failed / upstream_failed / skipped、重试 | 上游失败 → 下游 SKIPPED；重试 |
| Temporal | Durable Execution，保存每步进度，失败从断点续跑 | `--resume` 断点续跑 |
| GitHub Actions | job `needs` 依赖、Environment 人工审批 | 显式依赖、人工签名 |
| LangGraph | `interrupt()` 暂停 + checkpointer + 恢复 | 中断 → 存状态 → 恢复 |
| Prefect | 开源编排、可观测 | 可观测性 |
| SonarQube Quality Gate | 一组质量条件全满足才 PASS | 「全条件过才 PASS」的思路；我们把条件写进外置卡里 |

## 8. 能力边界：它能证明什么，不能证明什么

### 8.1 它能证明的（都是盘上事实）

- **授权与凭证**（G1）：任务卡、裁决、签发凭证都在，哈希对得上
- **位置**（G2）：约定的目录结构在
- **提交**（G3A）：说的那个提交能在 git 里找到
- **引用**（G3B）：说的每一行引用在盘上找得到原文
- **唯一当前版本**（G4）
- **流程**（G5）：本次的流程记录完整、顺序对
- **搬运**（G6）：成品进了交付区，搬运本身留了证据
- **数据**（G7）：收口后台账 / 权重真的动过
- **闸门代码没被改过**（`integrity.py`）：改代码必须有人签

### 8.2 它不能证明的（边界）

- **不判语义。** 「这一行原文找得到」不等于「这行原文支持你的结论」；「有提交」不等于「代码写对了」。闸门只管事实在不在，不管话对不对。
- **不管该不该做。** 需求对不对、方案好不好、值不值得，闸门都不判。
- **防不住存心绕过。** 不走 `workflow.py` 直接手写文件，闸门拦不到；谁把签名也一并重签，这道防线也就失效了。签名和外锚防的是流程里「不是故意骗人」的出错，不是防攻击。
- **物理约束的前提**：所有执行都走同一个控制器；绕的门一多，闸门就只是一份报告。
- **`SKIPPED` 不是 `PASS`**：前提不满足时那扇门没判，不算通过。
- **只在 Windows + Python 3.12.10 实测过**，没有在其它环境验证。
- **自测 19/20 是预期结果**：`red_p3` 有一条要没开源的 `worker_cred\run_worker.py`，所以那一条过不了，不是引擎坏了。
- **第一次用要先人签一次**：clone 下来直接 `integrity.py check` 会 FAIL（3 个文件脱敏过，外锚不在仓库里），在你自己的目录里重签即可。

## 9. 开源状态、脱敏与存证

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
