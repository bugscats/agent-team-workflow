# Agent Team Workflow

一个**纯 Python 标准库、零外部依赖、支持多异构模型 CLI 并行协作**的 AI Agent Skill 与后台编排引擎，让本地已安装的多个 AI 编程/对话客户端（`codex`、`claude`、`deepseek`、`qoder`，以及 `antigravity` 等前台桌面宿主）像**真人专业团队**一样分工、独立思考、匿名盲评、对抗质疑、方案演化并签发可追溯决策（ADR）。

---

## 为什么做这个项目？

常见的多智能体讨论容易落入两个极端：要么是机械拆段填空、彼此看不到冲突；要么是无约束自由群聊，模型互相客气附和（Sycophancy / Groupthink）或把上下文滚雪球拖爆。

`agent-team-workflow` 借鉴了 **Karpathy `llm-council`、Anthropic Evaluator-Optimizer / 点对点隔离、DACI/RAPID、Google RFC、Red Teaming、Pre-Mortem（事前验尸）、Steelmanning（钢铁人论证）与 ADR**，提供一套轮次可控、可审计、纯只读隔离的本地协作引擎：

- **零第三方依赖**：纯 Python 3 标准库实现，不依赖任何框架或第三方面板（卸载一切 GUI 面板均可独立运行）。
- **三种协作模式按需路由**：
  - `split`（默认）：任务拆解 → 认领与开稿前分工纠偏（`revise_plan`）→ 并行盲写 → 逐字引用交叉质询与分级裁决（`adjudicate`）→ 共享黑板与两段式跨稿圆桌 → 独立复核与 SHA-256 签收。
  - `deliberate`（V2 决策研讨）：围绕**同一个核心决策问题**，跑完 **4 阶段拟人研讨协议**：
    1. **独立发散**：主持人冻结硬约束、评分维度与权重（不写初稿、不打分）；3 位作者 + `claude` 独立基线并行盲写并强制给出 ≥1 个淘汰备选，引擎剥离身份编为 `P1–P4`。
    2. **匿名批量盲评**：3 位作者 + `claude` 同批并行盲评全部非己稿（强制过 Steelman 门、附证据锚点与改判条件），统一揭示分项得分与评分者离散度。
    3. **按需重构与事前验尸**：存在关键分歧时由非第一名作者做 1 轮完整 `v2_refactor`，随后并行 `premortem`（事前验尸）与增量 `v2_rereview`；若初稿过早趋同（单向门、相似度 `≥0.78`、0 实质反例或分差 `≤0.5`），强制触发 `premortem_only` 压测。
    4. **双层门终审与 ADR 签收**：机械门 **Gate A**（必填字段与 SHA-256，不可覆盖）+ 判断门 **Gate B**（封闭清单 `V1–V5`，嵌入终审 JSON 零新增调用，禁止“分低”主观否决，至多 1 次 `conditional_seal` 豁免）；基线入围时 `claude` 局部回避并由合格替补继承 `V1–V5` 门；无合格替补/缺证时，单向门严禁正式采纳，双向门默认支持 `limited_pilot`（限量试行）。
  - `hybrid`（混合升级）：先按 `split` 推进，运行中若检测到跨稿冲突、未解分歧、分级裁决受阻或初稿互斥，自动局部升级为 `deliberate` 子议题研讨。
- **固定席 JSON 定向修复**：固定席首次输出缺字段或格式异常时，自动同席触发至多 1 次带具体缺失字段与 Schema 提示的定向修复，避免单次格式偏差导致整轮白跑。
- **双宿主运行形态**：支持 **纯后台 CLI 模式**（Claude / Codex / Qoder / DeepSeek）与 **前台宿主主导模式**（Antigravity 等无独立 CLI 的桌面宿主可亲自担任发起人）。

---

## 环境要求

- **操作系统**：macOS（后台作业托管基于 `launchd`）
- **Python**：Python 3.10+（仅标准库，无需 `pip install`）
- **本地已登录的 AI CLI（至少安装 2–3 款即可按 `--members` 组合运行）**：
  - `codex`（OpenAI Codex CLI）
  - `claude`（Anthropic Claude Code CLI）
  - `dsh`（DeepSeek CLI）
  - `qodercli`（Qoder CLI）

---

## 快速安装（作为 AI Skill 接入）

将本仓库克隆到你的 AI 客户端技能目录即可直接被识别调用：

```bash
# 1. Claude Code
git clone https://github.com/bugscats/agent-team-workflow.git ~/.claude/skills/agent-team-workflow

# 2. Codex CLI
git clone https://github.com/bugscats/agent-team-workflow.git ~/.codex/skills/agent-team-workflow

# 3. Antigravity / Gemini CLI
git clone https://github.com/bugscats/agent-team-workflow.git ~/.gemini/config/skills/agent-team-workflow
```

> 也可以克隆到任意目录后，通过软链接挂载到上述多个客户端的 `skills/` 目录，保持一份真源。

安装完成后，在聊天中直接说类似的话即可触发：
- “让智能体团队帮我讨论一下这个架构选型，给出最终方案”
- “用 `/agent-team-workflow` 让几个模型分别提方案并互相挑刺，最后出 ADR”

调用该技能的 AI 会根据 [SKILL.md](./SKILL.md) 中的自动路由规则，自动判断选 `deliberate`、`split` 还是 `hybrid`（你也可以口头指定）。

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

启动后会返回一个以 **12 位十六进制运行编号** 结尾的目录路径，之后可通过以下命令跟进与查看完整交锋记录：

```bash
run='<12位运行编号>'
python3 "$engine" wait "$run"      # 阻塞等待直到完成、阻断或 awaiting_host
python3 "$engine" status "$run"    # 查看阶段、预算与阻断分类（technical / dispute）
python3 "$engine" trace "$run"     # 查看完整讨论、质询、盲评、圆桌与复核记录（discussion.md）
python3 "$engine" report "$run"    # 查看签收后的最终交付正文（report.md）
python3 "$engine" resume "$run"    # 异常中断后按原编号恢复
```

运行产物默认保存在 `~/Library/Application Support/Agent HUD Workflow/teams/<run_id>/`，包含：
- `report.md`：最终签收正文（ADR / 方案报告）
- `discussion.md`：完整可读的讨论、质询、盲评、事前验尸与复核实录
- `status.json` & `events.jsonl`：完整状态机与事件审计日志

---

## 目录结构

```text
agent-team-workflow/
├── SKILL.md                 # AI Agent Skill 规范与自动模式路由指南
├── README.md                # 项目说明文档
├── LICENSE                  # MIT 开源协议
├── scripts/                 # 纯 Python 标准库运行时
│   ├── team.py              # CLI 入口、launchd 托管与讨论实录渲染
│   ├── team_engine.py       # split 状态机、固定席定向 JSON 修复与预算控制
│   ├── team_deliberate.py   # V2 deliberate/hybrid 4 阶段研讨与 Gate A/B 引擎
│   ├── team_clients.py      # 异构 CLI 隔离调用适配器
│   ├── team_archive.py      # 原会话归档与借用归还
│   ├── team_desktop.py      # 可选桌面会话投递
│   └── workflow.py          # 公共基础工具与路径定义
├── examples/
│   └── audio-archive.md     # 离线合成验收示例材料
└── tests/                   # 260+ 项单元与端到端模拟测试
    ├── test_team_engine.py
    ├── test_team_deliberate.py
    ├── test_team_launcher.py
    ├── test_team_clients.py
    ├── test_workflow.py
    └── test_v2_e2e.py       # V2 4 级端到端套件与 17 项质量评估器（--eval）
```

---

## 运行测试

无需安装任何第三方测试包，直接使用 Python 内置 `unittest`：

```bash
PYTHONDONTWRITEBYTECODE=1 TEAM_REQUIRE_V2_E2E=1 \
  python3 -B -m unittest discover -s tests -p 'test_*.py' -v
```

还可以使用内置的 V2 质量检查器对任意一次 `deliberate` 运行目录打分核验（17 项客观检查点）：

```bash
python3 -B tests/test_v2_e2e.py --eval "$HOME/Library/Application Support/Agent HUD Workflow/teams/<run_id>"
```

---

## 安全与边界

- **只读隔离**：所有后台成员在禁用工具与外部 MCP 的只读隔离模式下运行，仅依据 `--topic` 与 `--input-file` 提供的材料进行推理，不触碰业务系统、不执行写文件或对外发布。
- **防篡改签收**：终稿由独立复核席校验并签名 SHA-256，发起人核验散列一致后原样交付。

---

## License

[MIT](./LICENSE)
