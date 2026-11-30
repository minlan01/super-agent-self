# Hermes + OpenClaw 抄作业清单

逐条列出可直接从源码借鉴的具体机制，标注来源文件和移植方式。

---

## 一、从 Hermes 抄（Python，最容易直接移植）

### 1. Todo 工具（任务分解与跟踪）✂️ 直接抄
**来源**: `tools/todo_tool.py`（完整 TodoStore 实现）
**效果**: Agent 自己维护待办清单，长任务不迷路，上下文压缩后恢复
**移植**: 整个文件可抄，改包名即可
```python
# 核心设计：Agent 用一个 todo 工具管理自己的计划
# 写入: todo(todos=[{"content":"步骤1","status":"pending"},...])
# 读取: todo() → 返回完整列表
# 压缩后自动重新注入对话
```

### 2. 会话循环（conversation_loop）✂️ 核心抄
**来源**: `agent/conversation_loop.py`（3900行→已拆分）
**效果**: 一次用户消息的完整处理：模型调用→工具分发→重试→压缩→后处理
**移植**: 参考架构，用我们的 Turn 系统重实现核心循环

### 3. Turn Context（上下文构建器）✂️ 直接抄架构
**来源**: `agent/turn_context.py`
**效果**: 每轮开始前一次性构建：消息清理→todo恢复→系统提示→预压缩→记忆预取
**移植**: 已有 `kernel/turn.py` 的 TurnContext，补充 Hermes 的构建流程

### 4. 危险命令审批（approval.py）✂️ 已完成
**来源**: `tools/approval.py`
**效果**: 只拦真正危险操作（递归删除/系统配置），普通写入放行
**状态**: ✅ 已抄到 policy.yaml

### 5. 上下文压缩（conversation_compression）✂️ 已有基础
**来源**: `agent/conversation_compression.py` + `context_engine.py`
**效果**: token 超限时自动压缩对话历史，保留最近几轮
**状态**: ✅ 已有 context_compressor.py，可参考 Hermes 的多策略压缩

### 6. 技能搜索（tool_search.py）✂️ 直接抄
**来源**: `tools/tool_search.py`
**效果**: Agent 按需搜索可用工具，而非每次加载全部 133 个工具的 schema
**移植**: 添加到 ToolRouter，按需注入工具定义

### 7. 文件路径解析（_resolve_path_for_task）✂️ 直接抄
**来源**: `tools/file_tools.py`
**效果**: 正确处理绝对/相对路径、MSYS 路径、容器路径、worktree
**移植**: 已有 platform.py 的 normalize_path，补充 Hermes 的 worktree 逻辑

### 8. 网页工具（web_tools.py）✂️ 直接抄
**来源**: `tools/web_tools.py`
**效果**: 网页搜索+内容提取+结果缓存+安全策略
**移植**: 替换现有的 web_search_tool

### 9. 代码执行（code_execution_tool.py）✂️ 直接抄
**来源**: `tools/code_execution_tool.py`
**效果**: Agent 可以写并执行 Python 代码（沙箱内）
**移植**: 新增工具，用 subprocess + 超时 + 输出截断

### 10. 记忆系统（memory_manager.py + memory_provider.py）✂️ 架构参考
**来源**: `agent/memory_manager.py`
**效果**: 统一的记忆管理器，provider 模式，prefetch→inject→sync 生命周期
**移植**: 已有 layered_memory.py，参考 Hermes 的 provider 接口设计

### 11. 技能自学习（learn_prompt.py）✂️ 直接抄
**来源**: `agent/learn_prompt.py`
**效果**: `/learn` 命令把用户工作流转成可复用技能（含 SKILL.md 标准）
**移植**: 新增 `/learn` 路由，调用 skill_loader.create_skill

### 12. 子代理委派（subagent_lifecycle.py）✂️ 架构参考
**来源**: `agent/subagent_lifecycle.py`
**效果**: spawn 子代理带 goal/context/role/model，并行执行
**移植**: 已有 sub_agent.py，参考 Hermes 的公共契约 API

---

## 二、从 OpenClaw 抄（TypeScript，需要翻译成 Python）

### 1. Gateway 架构 ✂️ 不需要（桌面单用户）

### 2. 技能市场（custodian-skills）✂️ 架构参考
**来源**: `custodian-skills/` 目录
**效果**: 技能的发现、安装、更新、卸载
**移植**: 在 skill_loader 上加 install/uninstall 方法

### 3. 多平台客户端 ✂️ 后续考虑

---

## 三、从 Codex 抄（Rust，架构参考）

### 1. Turn 暂停/恢复/分叉 ✂️ 已实现
### 2. 结构化事件系统 ✂️ 已实现
### 3. ToolRouter 并行执行 ✂️ 已实现
### 4. 104 crate 模块化 ✂️ 参考我们的 26 packages

---

## 四、具体执行计划（按优先级）

### 第一批：立即可抄（直接复制代码改包名）
| # | 功能 | 来源 | 工作量 |
|---|---|---|---|
| 1 | Todo 工具 | Hermes todo_tool.py | 2小时 |
| 2 | 工具搜索 | Hermes tool_search.py | 1小时 |
| 3 | 代码执行工具 | Hermes code_execution_tool.py | 2小时 |
| 4 | 网页工具升级 | Hermes web_tools.py | 3小时 |

### 第二批：架构级抄（参考设计重实现）
| # | 功能 | 来源 | 工作量 |
|---|---|---|---|
| 5 | 会话循环重构 | Hermes conversation_loop | 1天 |
| 6 | 技能自学习 | Hermes learn_prompt | 半天 |
| 7 | 记忆 Provider 接口 | Hermes memory_manager | 半天 |
| 8 | 子代理并行 | Hermes subagent_lifecycle | 1天 |

### 第三批：安全增强
| # | 功能 | 来源 | 工作量 |
|---|---|---|---|
| 9 | URL 安全策略 | Hermes url_safety.py | 2小时 |
| 10 | 威胁模式检测 | Hermes threat_patterns.py | 3小时 |
| 11 | 泄漏安全 | Hermes spill_safety.py | 2小时 |
