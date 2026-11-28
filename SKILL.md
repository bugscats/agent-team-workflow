---
name: agent-team-workflow
description: 在本机发起、查看或恢复多智能体后台协作（支持 split 分段执行、deliberate V2 决策研讨与 hybrid 局部升级研讨）。用户说“让团队协作”“几个智能体讨论”“多模型辩论出方案”“找另一个智能体独立复核”，或给出团队运行编号要看进度、追问记录或终稿时使用。
---

# 调用多智能体协作团队（Agent Team Workflow）

在能执行本机命令的 AI 客户端中使用（支持 Claude Code、Codex、Antigravity、Qoder、DeepSeek 等）。调用入口与团队成员是两件事，即便从另一款客户端提交，也可以使用同一支后台团队。任务由当前登录用户的 macOS 后台服务托管，电脑休眠时会暂停，唤醒后继续。

## 定位引擎脚本

本技能自带零依赖 Python 标准库运行时，位于本技能目录的 `scripts/team.py`。执行前将 `engine` 指向实际安装路径（例如 `~/.claude/skills/agent-team-workflow/scripts/team.py`、`~/.codex/skills/agent-team-workflow/scripts/team.py`、`~/.gemini/config/skills/agent-team-workflow/scripts/team.py`，或克隆仓库中的 `scripts/team.py`）。

## 发起一轮

从用户原话提取目标、材料、交付格式和验收条件。只递交完成本轮所需、可交给所选成员的只读材料。先看对话里是否已有本轮编号；用户询问进度或催办时沿用它。

```sh
engine="<本技能目录>/scripts/team.py"

# 1. split 模式（默认：任务拆解、交叉质询、圆桌与汇总）
python3 "$engine" start \
  --topic '比较三种音频归档套餐，列出选择依据并独立复核' \
  --input-file '<本技能目录>/examples/audio-archive.md'

# 2. deliberate 模式（V2 决策研讨：5 席 4 阶段 + Gate A/B + ADR SHA-256 签收）
python3 "$engine" start \
  --mode deliberate --gate one_way \
  --topic '评估核心架构选型方案并输出 ADR' \
  --input-file '/绝对路径/材料.md'

# 3. hybrid 模式（先按 split 推进，撞出实质冲突自动局部升级 deliberate）
python3 "$engine" start \
  --mode hybrid --gate one_way \
  --topic '拆解并评审多模块改造方案' \
  --input-file '/绝对路径/材料.md'
```

- 有材料时追加 `--input-file "/绝对路径/材料.md"`。多行材料用文件传递。
- **V2 模式路由与参数（`--mode` 与 `--gate`）**：
  - **宿主启动前自动选模式（用户未指定时必执行）**：`team.py` 底层默认保持 `--mode split` 以兼容老任务，但**调用本技能的智能体必须在执行 `start` 前先按题型自动替用户决定 `--mode`（及 `--gate`）**，并在回报运行编号时一并告知所选模式与一句理由；若用户明确指定了模式，则以用户指定为准：
    - 选 `--mode deliberate`：话题存在 ≥2 条互斥路线需择一拍板、属于重大/难回滚决策（架构选型、预算/对外承诺、核心规则定案，配 `--gate one_way`），或有明显争议、需要多视角碰撞与方案演化（可逆试错类配 `--gate two_way`）；
    - 选 `--mode split`：任务可清晰拆成弱耦合子块并行撰写、以信息整理/资料对比/常规事实核验为主、分歧预期小；
    - 选 `--mode hybrid`：综合型任务既要分模块推进、又不确定中途会不会在某个子议题上出现路线分歧（先按 `split` 推进，遇冲突自动局部升级 `deliberate`）。
  - **V2 常用参数与默认值**（仅传给 `start`）：
    - `--gate one_way|two_way`（`deliberate`/`hybrid` 默认 `one_way`）；
    - `--scoring-dims`（逗号分隔或 JSON 数组，1–10 项；默认 4 维：`可行性与落地性`、`风险与失败边界`、`成本与性价比`、`可逆性与演进空间`）；
    - `--weights`（JSON 对象、`key=value` 列表或与 `--scoring-dims` 对应的位置数值列表，自动归一化为 `1.0`；省略时均分）；
    - `--hard-constraints`、`--revisit-triggers`、`--hybrid-subtopics`（仅 `hybrid` 支持；均可重复传参或传 JSON/分号/逗号列表）；
    - `--budget-calls`（1–100，`deliberate`/`hybrid` 默认 `14`）、`--wall-clock`（1–7200 活跃秒数不含 `awaiting_host`，`deliberate`/`hybrid` 默认 `720`）、`--timeout`（`split` 默认 `180`，`deliberate`/`hybrid` 默认 `120`）；
    - `--allow-unreviewed-two-way-pilot`（`deliberate`/`hybrid` 默认开启）/ `--no-unreviewed-two-way-pilot`；
    - `--plan-file`：仅前台宿主模式可用，在 `deliberate` 预填 `freeze_issue` JSON（`split`/`hybrid` 预填 `plan` JSON），跳过首轮暂停。
- **成员与发起人默认路由（零 Agent HUD 依赖，纯原生 CLI）**：
  - 省略 `--members` 时默认包含 4 位隔离原生 CLI 智能体：`codex,claude,deepseek,qoder`（若本机只装了其中 2–3 款 CLI，显式传 `--members` 指定已安装成员即可）。
  - 在 Claude / Codex / Qoder / DeepSeek 中发起时，自动由对应客户端担任发起人并全程纯后台运行。
  - 在 **Antigravity** 中发起且未指定 `--initiator` 时，自动启用**前台宿主发起模式**（`initiator=antigravity`）：当前会话负责规划/冻结/分歧筛选/汇总/签收，后台 CLI 团队并行完成其余阶段。其他宿主可传 `--host-initiator` 手动开启；希望纯后台免介入时显式传 `--initiator codex`（或其他 CLI 成员）。
  - **独立复核人优先选 `claude`**（当发起人为 `claude` 时自动选 `codex`）。
  - 最低人数要求：`split` 至少 2 席（需超时接手时至少 3 席）；`deliberate` 与 `hybrid` 要求至少 2 位协作作者（纯 CLI 模式至少 3 席，前台宿主模式至少 4 席）。
- **核心编排与 V2 研讨机制**：
  - **`split` P0/P1 编排**：`claim` 支持可选有依据的 `plan_feedback`（触发至多 1 次 `revise_plan`）；交叉质询选择 `clear` 须简述已排查项，遇 `block`/相似 ≥0.85/满 3 轮触发 `adjudicate/<tid>` 分级裁决；全任务完成后构建只增不改共享黑板并运行 `roundtable_nom` + 按需 `roundtable_debate`（至多 2 对，未收敛记入 `open_disagreements`）；独立 `review` 与 SHA-256 `seal`。
  - **`deliberate` 5 席 4 阶段协议**：
    - **Stage 1（冻结与独立发散）**：发起人冻结硬约束、量表权重与单/双向门（不写初稿、不打分）；3 位作者与 `claude`（`baseline_proposal`，含可执行路线时匿名入围）并行盲写并给出 ≥1 个淘汰备选，引擎剥离身份编为 `P1–P4`。
    - **Stage 2（匿名批量盲评）**：`claude` + 3 作者同批并行盲评全部非己稿（须过 Steelman ≥15 字、逐维 0–10 分+证据锚点、反例/缺口与改判条件），截止后统一揭示矩阵与评分者离散度，发起人最多挑 2 条关键分歧。
    - **Stage 3（按需 3 分支）**：有关键分歧/高离散度走 `full_refactor`（非 top-1 作者做 `v2_refactor`，随后并行 `premortem` 与 `v2_rereview`）；未触发重构但属 `one_way`、初稿趋同（两两相似度 ≥0.78 或同构核心机制）、0 实质反例或分差 ≤0.5 时强制 `premortem_only`；仅 `two_way` 且无上述风险时允许 `skip`。
    - **Stage 4（Gate A/B 终审与 ADR 签收）**：含硬约束筛查、`±20%` 权重敏感性与 `missing_evidence`；`review`（基线入围时 `claude` 仅局部回避，由隔离替补并行 `review_substitute` 并继承 `V1–V5` 门）在同一次 JSON 中输出 `gate_b`（`V1–V5`），禁止“分低”主观否决；至多 1 次 `conditional_seal` 豁免；若无合格替补/超时/缺证，`one_way` 严禁正式采纳（仅可选其他已核验方案或 `deferred`），`two_way` 默认批准 `limited_pilot`；通过不可覆盖的机械门 Gate A 后 SHA-256 签收。
  - **固定席定向 JSON 修复**：所有固定席 JSON 阶段首次缺字段或格式错误时，自动触发至多 1 次同席同会话定向修复（附具体缺失字段与 Schema 提示），不消耗 `max_attempts`。

启动成功后从输出目录取末尾 12 位十六进制编号，告诉用户该编号、所选模式及成员。

**自动跟进并呈现结果（默认必须执行）**：
- 除非用户明确说“后台跑着就行，不用等”，启动后立即调用 `python3 "$engine" wait "$run"`（挂后台等待，到达 `awaiting_host`、`completed` 或 `blocked` 会自动唤醒）。
- **前台宿主循环（当 `wait` 返回 `phase: "awaiting_host"` 时）**：
  1. 执行 `python3 "$engine" host-turn "$run"` 读取 `job`、`stage`、`instructions`、`expected_format` 与 `data`（`split`/未升级 `hybrid` 的 `synthesize` 为 `markdown`；`deliberate`/已升级 `hybrid` 全部 4 轮宿主回复均为 `json`）；
  2. 按 `instructions` 与 `expected_format` 生成回复（主动阻断返回 `{"blocked":"<原因>"}`）；
  3. 执行 `python3 "$engine" submit-host "$run" --file "/路径/host-reply.txt"`（或 `--text` / stdin）交回结果，若返回 `phase: "running"` 则继续 `wait "$run"` 直到 `completed` 或 `blocked`。
- 终态后立即执行 `trace` 与 `report`，按透明交付规范分两部分呈现结果。

## 查看、接续和交付

```sh
engine="<本技能目录>/scripts/team.py"
run='这里填运行编号'
python3 "$engine" wait "$run"
python3 "$engine" status "$run"
python3 "$engine" host-turn "$run"
python3 "$engine" submit-host "$run" --file '/路径/host-reply.txt'
python3 "$engine" trace "$run"
python3 "$engine" report "$run"
python3 "$engine" resume "$run"
```

**透明交付规范（必须遵守）**：向用户交付结果时，**禁止只贴最终汇总（`report`）**。必须同时执行 `trace` 与 `report`，分两部分呈现：
1. **讨论与交锋过程摘要**（来自 `trace` / `discussion.md`）：列出参会成员与分工；`split` 点出分工修订、质询裁决、圆桌交锋与复核要点；`deliberate` / 已升级 `hybrid` 须点出 Stage 1–3 趋同/重构/事前验尸摘要、`seal_status`（`seal` / `conditional_seal` / `limited_pilot` / `deferred`）、Gate A/B（`V1–V5`）判定、任何 `override_v_codes` 或 `limited_pilot` 未获独立复核提示、`open_disagreements`、`missing_evidence` 与 `revisit_triggers`（若阻断则说明 `block_category` 与原因）；
2. **最终汇总结论**（来自 `report` / `report.md`）：给出签收后的核心结论、适用条件与未解分歧，并附上 `discussion.md` 与 `report.md` 本地路径。
