# Agent Team Workflow

> **让 Codex、Claude、DeepSeek、Qoder 像一支真正的跨学科专业团队那样——背靠背独立提案、匿名盲评互挑毛病、事前验尸防趋同、双层门把关、四方 SHA-256 签收。**

纯 Python 标准库编写（核心引擎 ~8,700 行，**零第三方依赖**、**零外部框架**），通过 macOS 原生后台服务隔离拉起多家不同厂商的命令行 AI，帮你把关键架构选型、业务规则、经营核算和复杂方案**真正辩清楚、把漏洞堵死**，再交给编码 Agent 去写代码。

- **263 项**自动化单元与端到端模拟测试全通过（~78 秒跑完）
- **V2-Core `deliberate` 真实四厂商 CLI 端到端实测**：`281.4s` 完成 14/14 次调用、17/17 项质量检查全过、四方 SHA-256 校验一致
- **开箱即用的跨客户端 Skill**：一次克隆，即可接入 **Claude Code / Codex / Antigravity / Qoder / DeepSeek**

---

## 为什么市面上已经有那么多 Multi-Agent，还要做这一套？

现在主流的多智能体框架（重型工程施工类、并行改代码类）主要解决的是“**单个会话改几十个文件容易烂尾**”的问题，本质是同生态内的“重型施工队”。

但把它们直接拿来做**方案拍板、架构选型、规则审校或经营核算**时，会暴露三个很具体的痛点：

1. **同源模型商业互吹**：哪怕拆出规划者、执行者、审查者五六个角色，只要底层跑的是同一家厂商的同源模型，训练语料和思考盲区高度重合，很容易演变成客客气气的互相点赞（Sycophancy / Groupthink）。
2. **上下文滚雪球与结论锚定**：把讨论、改稿、复核全塞进同一条会话，不仅越聊越慢越贵；复核人先看到了作者洋洋洒洒的初稿，也很容易顺着作者的逻辑点头，跳不出来挑致命漏项。
3. **绑定单一客户端 & 权限边界不清**：绑死在某个 IDE 窗口里，切工具就用不了、关窗口就断；而且审敏感方案时，你其实并不想让模型随便碰你的本地文件或联网乱查。

`agent-team-workflow` 专门补上“**上游异构多模型独立评审与决策**”这一环：

| 对比维度 | 重型工程 Multi-Agent | 并行编码 Swarm | `agent-team-workflow` |
|---|---|---|---|
| **核心定位** | 跨小时到数天的多里程碑代码施工 | 分钟到小时级的并行改文件/分块调研 | **分钟级的跨厂商异构决策、核算与独立评审** |
| **底层模型** | 同平台生态内多角色 | 同平台生态内命名工人 | **跨厂商原生隔离 CLI**（Codex + Claude + DeepSeek + Qoder） |
| **权限边界** | 完整文件读写与终端实测权限 | 可读写仓库或工作树副本 | **物理级只读沙箱**（禁文件读写、禁联网、禁执行命令） |
| **核心防线** | 里程碑拆分 + 跑测试验收 | 共享留言板 + Diff 复核 | **盲算防锚定 + 匿名盲评 + Steelman + 事前验尸 + SHA-256 签收** |
| **典型交付** | 可运行代码与测试报告 | 代码改动与进度记录 | **`discussion.md`（完整交锋实录）+ `report.md`（签收终稿/ADR）** |

> 最佳实践：重大任务先用 `agent-team-workflow` 把方案辩透、把逻辑漏洞和边界条件钉死，再把签收后的终稿/ADR 交给你的编码 Agent 去写代码，两条线刚好拼成上下游。

---

## 快速接入（30 秒上手）

### 1. 环境要求
- **系统**：macOS（后台托管基于系统自带 `launchd`）
- **Python**：Python 3.10+（仅标准库，**无需 `pip install`**）
- **AI CLI**：本机已登录至少 2–3 款支持的 CLI（`codex`、`claude`、`dsh`、`qodercli`）

### 2. 作为 Skill 安装到你的 AI 客户端

```bash
# Claude Code
git clone https://github.com/bugscats/agent-team-workflow.git ~/.claude/skills/agent-team-workflow

# Codex CLI
git clone https://github.com/bugscats/agent-team-workflow.git ~/.codex/skills/agent-team-workflow

# Antigravity / Gemini CLI
git clone https://github.com/bugscats/agent-team-workflow.git ~/.gemini/config/skills/agent-team-workflow
```

> 小技巧：也可以克隆到任意目录后，通过 `ln -s` 软链到多个客户端的 `skills/` 目录，保持一份真源。

装好后，直接在聊天里说：
- “让智能体团队帮我讨论一下这个架构选型，给出最终方案”
- “用 `/agent-team-workflow` 让几个模型背靠背提方案、互相挑刺，最后出 ADR”

**不需要记任何参数**：[SKILL.md](./SKILL.md) 已内置**启动前自动选模式规则**，调用它的 AI 会自动按题型帮你决定走 `deliberate`、`split` 还是 `hybrid`（并顺手告诉你选了什么模式）；如果你口头指定了模式，永远以你说的为准。

---

## 三种协作模式：不是所有问题都该用同一种开会方式

| 模式 | 什么时候用 | 核心跑法 | 交付产物 |
|---|---|---|---|
| **`split`（默认，分段执行）** | 能拆成弱耦合子任务并行撰写、资料整理或常规核验 | 拆题 + 盲算 → 认领与开稿前 `revise_plan` 纠偏 → 并行盲写 → 逐字质询与 `adjudicate` 分级裁决 → 共享黑板与两段式跨稿圆桌 → 独立复核与 SHA-256 签收 | Markdown 方案 `report.md` + `discussion.md` |
| **`deliberate`（V2 决策研讨）** | 存在 ≥2 条互斥路线需拍板、难回滚（`one_way` 单向门）或明显争议的话题 | **4 阶段拟人研讨**：冻结标准与背靠背发散 → 四席匿名盲评（含 `claude`）与离散度筛查 → 按需二版重构 + 事前验尸防趋同 → 双层门终审与 ADR 签收 | 结构化 ADR（`seal` / `conditional_seal` / `limited_pilot` / `deferred`）+ `discussion.md` |
| **`hybrid`（局部升级）** | 主体可拆块推进，但拿不准中途会不会在某个子议题上吵起来 | 先按 `split` 跑；一旦检测到跨稿冲突、`open_disagreements`、`adjudicate` 受阻或初稿互斥，自动对该子议题局部切入 `deliberate` 并复用已有初稿与基线 | 无冲突走 `split` 终稿；升级后走 V2 ADR 签收 |

### V2 `deliberate` 四阶段流转图

```text
Stage 0：主持人冻结决策问题、硬约束、评分维度与权重、单/双向门（不写初稿、不打分）
  │
  ▼
Stage 1：3 作者 + claude 基线并行盲写完整方案（强制含 ≥1 淘汰备选及理由）
  │      引擎剥离身份编为 P1–P4 并记录谱系关系
  ▼
Stage 2：3 作者 + claude 同批匿名盲评全部非己稿
  │      强制 Steelman 复述（≥15字）+ 证据锚点 + 反例与改判条件
  │      统一揭示分项得分与评分者离散度，主持人最多挑 2 条关键分歧
  ▼
Stage 3：按需三分支（专治礼貌趋同）
  ├── full_refactor：非第一名作者合成完整 V2，并行跑事前验尸（Pre-Mortem）+ 变更维度增量复评
  ├── premortem_only：单向门 / 相似度 ≥0.78 / 0 实质反例 / 分差 ≤0.5 时强制跑事前验尸
  └── skip：仅双向门且无上述风险时允许跳过
  │
  ▼
Stage 4：硬约束筛查 + ±20% 权重敏感性 + 双层门把关
         门 A（机械门不可覆盖）+ 门 B（封闭清单 V1–V5，禁以“分低”否决）
         基线入围时 claude 局部回避、合格替补继承 V1–V5；无替补时单向门禁采纳、双向门可签 limited_pilot
         核验四方 SHA-256 签发 ADR
```

---

## 写进代码里的六道“反群体思维”硬防线

这套系统之所以比“多开几个窗口各写一份再合并”靠谱，不是靠写了一堆客气话提示词，而是把专业团队的博弈规则写进了状态机：

1. **盲算基线 + 匿名盲评防锚定**：复核席先背靠背封存独立基线；研讨模式下四席先独立交方案，引擎剥离作者身份编为 `P1–P4` 再交叉匿名盲评，每条反驳必须先用最强逻辑复述对方观点（**Steelman ≥15 字**），再给具体反例与改判条件。
2. **防“全员客气趋同”兜底**：`split` 模式下放行（`clear`）必须列出已排查项，反对必须逐字引用原文；`deliberate` 模式下，哪怕初稿没吵起来，只要命中单向门、初稿相似度 `≥0.78`、0 实质反例或总分极差 `≤0.5`，都会强制补跑一次**事前验尸（Pre-Mortem）**——假设上线 6 个月后彻底失败，倒推最致命的失败链。
3. **双层门与四类签收（评者不决、决者不评）**：主持人独占实体拍板权（偏离矩阵第一名须写 `deviation_rationale`）；**门 A** 由引擎机械校验（缺字段或哈希不对直接拦，不可覆盖）；**门 B** 嵌入复核席 JSON 中，只认 `V1–V5` 封闭合规清单，拿“分低”否决会被自动降级为 `open_disagreements`，主持人至多豁免一次降级为 `conditional_seal`。
4. **固定席 JSON 定向修复 + 硬预算刹车**：任何固定席首次缺字段或键名写错（例如把 `finding` 写成 `findings`）时，引擎自动把缺失字段与 Schema 发回同席原地修复一次，不消耗重试次数；同时用 **14 次后台调用 / 720 秒活跃墙钟 / 单次 120 秒** 硬刹车防止讨论滚雪球。
5. **物理级只读隔离与防僵尸回收**：把所有模型输出一律视为数据，在 CLI 层显式传 `--tools ""` / `read-only` 沙箱参数，并用独立进程组生命线守卫（lifeline pipe + `SIGKILL` 整组回收）防止超时留孤儿进程。
6. **超时换人 + 四方 SHA-256 透明交付**：某席超时后由空闲合格成员接手，过期旧回执硬拒收；同时交付 `discussion.md`（完整交锋全过程）与 `report.md`（签收终稿），绝不黑箱只给结论。

---

## 真实实测数据与“交锋改错”案例

### 1. 为什么坚持纯隔离 CLI，而不是桌面面板中继？

在 20–21 轮同题双通道对照实测中（同一份跨境客服改造材料、同一组三席加强制追问）：

| 观测指标 | 纯隔离 CLI | 桌面面板中继（HUD） | 差异 |
|---|---:|---:|---|
| 端到端总耗时 | **214.42 秒**（3.57 分钟） | 246.45 秒（4.11 分钟） | HUD 慢 +14.9% |
| 单轮平均耗时 | **11.74 秒** | 14.76 秒 | HUD 慢 +25.7% |
| 中继额外开销 | **0 秒** | 均值 1.33 秒/轮（累计 27.91 秒） | 总耗时差距主因 |
| 尾部复核耗时（`review/1`） | **21.54 秒** | 30.20 秒 | 复用旧会话导致上下文滚雪球 |

改走全新隔离 CLI 后，每次任务都是干净上下文，既更快更稳，也彻底摆脱了对任何桌面中继面板的依赖。

### 2. 这套团队最擅长解决哪些“单模型容易翻车”的高价值场景？

- **架构选型与拆分拍板（`deliberate` + `one_way`）**：面对“单体是否拆分微服务”“数据库/缓存选型”“自建还是买 SaaS”这类难回滚决策，三席作者先各自背靠背交完整方案与淘汰备选；匿名盲评阶段按预设权重拆解隐藏成本，**事前验尸**直接倒推“上线 6 个月后最可能死在哪个环节”（例如分布式事务和联调开销拖垮小团队），最终在二版重构中合成“模块化单体 + 热点异步解耦”的折中更优解，并在 ADR 中写死未来触发拆分的量化阈值（`revisit_triggers`）。
- **高风险上线与接口契约评审（`deliberate` / `hybrid`）**：做支付回调幂等改造、权限体系升级或数据迁移前，先把设计文档喂给团队。四席在只读隔离环境下必须先通过 **Steelman 门**复述方案核心逻辑，再甩出边界反例（如并发重试覆盖终态、老版本客户端静默失效、回滚窗口不可逆），直接把“看起来很美但线上必炸”的漏洞挡在写代码之前。
- **复杂业务规则与防误伤权衡（`split` / `hybrid`）**：把一份复杂方案拆成“业务目标、风控红线、交付体验”三条线并行盲写，再经跨稿圆桌直接对线——既防止风控视角一刀切误伤正常流程，也防止体验视角为了省事漏掉合规底线；一旦三轮交锋仍存在无法调和的核心硬伤，引擎宁可 **`block` 阻断**也不放水凑合，把返工成本消灭在立项阶段。

---

## 命令行快速上手

```bash
engine="./scripts/team.py"

# 1. 试跑内置示例（split 分段模式）
python3 "$engine" start \
  --topic '为地方图书馆选出 24 个月音频归档套餐，说明淘汰理由与恢复承诺边界' \
  --input-file ./examples/audio-archive.md

# 2. 启动 V2 决策研讨模式（deliberate + 单向门）
python3 "$engine" start \
  --mode deliberate --gate one_way \
  --topic '评估核心服务是否从单体拆分为微服务，输出完整 ADR' \
  --input-file /path/to/context.md

# 3. 如果本机只安装了部分 CLI（例如仅 codex、claude、deepseek），显式指定成员
python3 "$engine" start \
  --mode deliberate --gate two_way \
  --members codex,claude,deepseek \
  --initiator codex --reviewer claude \
  --topic '评估缓存层选型方案' \
  --input-file /path/to/context.md
```

启动后返回以 **12 位十六进制编号** 结尾的运行目录，常用跟进命令：

```bash
run='<12位运行编号>'
python3 "$engine" wait "$run"      # 自动等待直到完成、阻断或 awaiting_host
python3 "$engine" status "$run"    # 查看阶段、预算与阻断分类（technical / dispute）
python3 "$engine" trace "$run"     # 查看完整交锋、盲评、事前验尸与复核记录（discussion.md）
python3 "$engine" report "$run"    # 查看签收后的最终交付正文（report.md）
python3 "$engine" resume "$run"    # 异常中断后按原编号恢复
```

产物默认保存在 `~/Library/Application Support/Agent HUD Workflow/teams/<run_id>/`（含 `report.md`、`discussion.md`、`status.json`、`events.jsonl`）。

---

## 目录结构与测试

```text
agent-team-workflow/
├── SKILL.md                 # AI Agent Skill 规范与自动模式路由规则
├── README.md                # 本说明文档
├── LICENSE                  # MIT 开源协议
├── scripts/                 # 纯 Python 标准库运行时（零第三方依赖）
│   ├── team.py              # CLI 入口、launchd 托管与讨论实录渲染
│   ├── team_engine.py       # split 状态机、固定席定向 JSON 修复与预算控制
│   ├── team_deliberate.py   # V2 deliberate/hybrid 4 阶段研讨与 Gate A/B 引擎
│   ├── team_clients.py      # 跨厂商 CLI 隔离适配器
│   ├── team_archive.py      # 原会话归档与借用归还
│   ├── team_desktop.py      # 可选桌面会话投递
│   └── workflow.py          # 公共基础工具与路径定义
├── examples/
│   └── audio-archive.md     # 离线合成验收示例材料
└── tests/                   # 263 项单元与 4 级端到端模拟测试
    ├── test_team_engine.py
    ├── test_team_deliberate.py
    ├── test_team_launcher.py
    ├── test_team_clients.py
    ├── test_workflow.py
    └── test_v2_e2e.py       # V2 端到端套件与 17 项质量评估器（--eval）
```

运行全量测试（无需任何第三方测试库）：

```bash
PYTHONDONTWRITEBYTECODE=1 TEAM_REQUIRE_V2_E2E=1 \
  python3 -B -m unittest discover -s tests -p 'test_*.py' -v
```

用内置评估器对任意一次 `deliberate` 运行目录做 17 项客观质检：

```bash
python3 -B tests/test_v2_e2e.py --eval "$HOME/Library/Application Support/Agent HUD Workflow/teams/<run_id>"
```

---

## 常见问题（FAQ）

- **问：必须把 4 款 CLI 全装齐才能用吗？**
  答：不需要。`split` 模式最少 2 席即可跑（建议 3 席支持超时接手）；`deliberate` / `hybrid` 模式纯 CLI 最少 3 席（2 位作者 + 1 位复核），启动时用 `--members` 指定你本机装好的成员即可。
- **问：同时拉起 4 家模型，耗时和成本扛得住吗？**
  答：它本来就不是给日常小问题准备的，而是用在值得反复推敲的关键决策、规则和架构方案上。实测 `split` 20 轮攻防约 **3.5 分钟**，`deliberate` 完整四阶段决策研讨约 **4.7–5.6 分钟**（硬刹车 14 次调用 / 720 秒活跃墙钟），直接复用各家已有 CLI 订阅额度。
- **问：这套工具会改我的代码或对外发消息吗？**
  答：不会。这是刻意守住的底线——它只做只读研判与方案把关，不改生产代码、不联网、不操作业务系统。把方案辩清楚之后，再交给你常用的编码 Agent 去动手实现。

---

## License

[MIT](./LICENSE)
