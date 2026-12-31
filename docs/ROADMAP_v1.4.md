# Memory Vault `v1.4.0` 上线与打磨路线图

> **当前基线**：`v1.3.1`（commit `dc9675e`，已具备二阶段观察池、双层语境门控、`/compact` 压缩同步、SHA-256 防复生墓碑、密钥硬拦截、Scope 隔离与纯 Python Sidecar UI）
> **本阶段目标**：先把产品真正打磨到可公开发布、跨客户端易用、经得起真实规模评测的 **`v1.4.0` 正式上线版**；对外展示与个人材料提炼留待上线稳定后自然收口。

---

## 核心原则

1. **产品可用优先**：保持零第三方依赖、纯 Python 标准库基线，确保外部开发者 3 分钟内安装跑通。
2. **数据诚实可复现**：扩大评测语料至真实脱敏对话规模，严格区分“合成基准”与“真实日常运行账单”，不虚构指标。
3. **防污染与可持续并重**：既防垃圾/幻觉写入，也防长期积累导致“只进不出”。

---

## 里程碑拆分

### M1 · 记忆治理闭环补全（防幻觉写入 + 相似归并 + 过期归档）

涉及模块：`lib/store.py`、`lib/facets.py`、`server/mcp_server.py`、`hooks/bg_collect.py`、`sidecars/memory-vault/`

- **写入依据锚点（Evidence Verification）**
  - 为 `memories` 表增加可选 `evidence` 字段（自动平滑迁移，兼容旧库）。
  - 对 `pitfall` / `decision` 类写入增加依据校验：支持记录触发命令、文件路径或错误特征锚点；对缺乏明确因果/依据的自动捕获条目继续拦截或降级暂存，避免模型幻觉总结污染长期库。
- **自由文本相似条目去重与归并**
  - 在 `facets.py` 固定规则键归一化之外，补充一层轻量本地文本相似度检测（基于 FTS5 候选召回 + 词项/字符 bigram 相似度），在 `memory_save` / 自动晋升前识别高相似已有记忆，支持合并更新或提示冲突，减少重复条目。
- **“只进不出”自动归档机制**
  - 为 `memories` 表增加 `archived_at` 字段（或归档状态），保留 `★5` 核心铁律豁免权。
  - 增加归档策略与清理入口（例如低星级/自动采集条目超过设定周期且 0 命中时自动归档降冷，不再参与常规召回）；Sidecar UI 增加归档条目查看、恢复与彻底清理操作。

### M2 · 真实规模评测集与线上运行统计

涉及模块：`benchmarks/eval_versions.py`、`benchmarks/pitfall_suite.py`、`benchmarks/RESULTS.md`

- **扩充评测语料至真实规模（`N >= 50`）**
  - 将当前小样本语料（10 条泛话 / 8 条语境 / 10 条踩坑）扩充至 `>= 50` 条真实脱敏对话样本，覆盖长对话噪音、边界误判、跨会话换词归并、Prompt 注入、密钥泄露边界、以及不同星级/Scope 混排场景。
  - 保留并归档 `>= 3` 条真实边界失败/误判案例（含复现输入与修复后的回归断言），提升评测可信度。
- **真实日常运行统计导出（脱敏）**
  - 新增统计子命令或工具（如扩展 `memory_stats` / 离线统计脚本），从本地真实数据库导出匿名化运行汇总：累计运行天数、有效记忆分布、自动捕获与垃圾拦截计数、召回命中与复用分布、平均启动注入字符成本。

### M3 · 跨客户端上线打包与文档完善

涉及模块：新增 `pyproject.toml`（及 CLI 入口）、更新 `install.sh`、`README.md`、`CHANGELOG.md`

- **解耦打包，支持多客户端接入**
  - 保持现有 Antigravity 插件 `./install.sh` 一键同步机制不变。
  - 新增标准 `pyproject.toml` 与入口命令（如 `memory-vault-mcp`、`memory-vault-ui`、`memory-vault-cli`），让外部用户可通过 `pip` / `pipx` / `uvx` 直接运行，并提供 **Antigravity / Claude Code / Cursor / 通用 MCP Client** 的开箱配置片段。
- **公开发布级 README 与视觉呈现**
  - 补充清晰的系统架构图（Hooks + SQLite FTS5 + 观察池/墓碑 + Sidecar）、3 分钟快速开始步骤、Sidecar 界面截图或短 GIF 演示。
  - 在 `README.md` 中放一张精简版演进与评测对比表（链接至 `benchmarks/RESULTS.md` 完整数据）。

### M4 · 验收与 `v1.4.0` 发布标准（Definition of Done）

- [x] Python 3.9 与 3.12 环境下 `python3 -m unittest discover -s tests -v` 全量通过（含 M1 新增迁移、相似归并、归档与依据校验测试）。
- [x] `python3 benchmarks/eval_versions.py` 全量可复现，`benchmarks/RESULTS.md` 更新为 `N >= 50` 实测结果并附边界失败案例。
- [x] 在干净目录验证 Antigravity 插件安装与通用 MCP Server 启动流程，确认 3 分钟内可跑通。
- [x] 完成 `CHANGELOG.md` 更新，提交代码并打 `v1.4.0` Git Tag，整理 GitHub Release 说明。

---

## 推进顺序备注

1. 建议优先推进本项目至 `v1.4.0` 正式发布，再集中推进 `agent-decision-tree` 至 `v1.0.0`。
2. 两个项目均稳定上线并跑出真实运行数据后，再统一提炼对外介绍与简历材料。
