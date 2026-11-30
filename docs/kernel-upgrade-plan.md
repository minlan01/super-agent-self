# SuperSelf Agent 内核重构计划（v2.0 Kernel）

- 日期：2026-08-28
- 参考：Codex（Turn/Event/ToolRouter）、Pi（EventStream）、Hermes（Context/Subagent）、OpenClaw（Gateway）
- 目标：跨平台（Linux + Windows）、实时事件驱动、可中断/恢复的会话

---

## 一、现有内核 vs 目标内核

### 现有（v1.x）
```
用户消息 → POST /chat → 意图分类
  ├─ info → LLM 直答（一次性，阻塞）
  └─ task → Orchestrator.run() → Plan → Executor.execute_plan()
       └─ 顺序执行步骤 → 完成/失败
前端每 2 秒轮询 GET /tasks/{id}
```

**问题**：
- 无中断机制（任务执行中用户无法插话）
- 轮询延迟高（最多 2 秒感知）
- 步骤只能顺序执行
- 无会话分叉（一个对话只有一条线）
- Windows 工具硬编码导入，Linux 不可用

### 目标（v2.0）
```
用户消息 → POST /session/{id}/turn → TurnManager
  → EventBus.emit(TurnStarted)
  → 意图分类（异步）
  ├─ info → LLM 生成（流式）→ EventBus.emit(TokenReceived)...
  └─ task → Plan → ToolRouter.execute_steps()
       ├─ 并行执行 → EventBus.emit(ToolCallStarted/Completed)
       └─ 需审批 → EventBus.emit(ApprovalNeeded) → Turn 暂停
  → EventBus.emit(TurnCompleted)
前端订阅 SSE GET /events/{session_id}（实时推送，零延迟）
```

---

## 二、三层架构设计

### 第一层：Turn 系统

**新文件**：`packages/kernel/turn.py`

```python
class TurnStatus(str, Enum):
    PENDING = "pending"       # 等待执行
    ACTIVE = "active"         # 正在执行
    PAUSED = "paused"         # 暂停（等待审批/用户输入）
    RESUMING = "resuming"     # 恢复中
    COMPLETED = "completed"   # 完成
    FAILED = "failed"         # 失败
    CANCELLED = "cancelled"   # 用户取消

class Turn:
    """一次对话轮次，有完整生命周期。"""
    id: str
    session_id: str
    status: TurnStatus
    input: str                 # 用户输入
    context: TurnContext       # 环境快照
    result: str | None         # 最终回复
    tool_calls: list[ToolCall] # 工具调用历史
    parent_turn_id: str | None # 分叉来源
    started_at: datetime
    completed_at: datetime | None

class TurnManager:
    """管理 Turn 生命周期。"""

    async def start_turn(session_id: str, user_input: str) -> Turn
    async def pause_turn(turn_id: str) -> None      # 暂停（等审批）
    async def resume_turn(turn_id: str) -> None     # 恢复（审批通过）
    async def cancel_turn(turn_id: str) -> None     # 取消（用户中断）
    async def fork_turn(turn_id: str) -> Turn       # 分叉（分支对话）
    async def get_turn_history(session_id: str) -> list[Turn]
```

**关键改进**：
- 用户可以在 Agent 执行中发新消息（当前 Turn 暂停或并行）
- 审批不再阻塞整个任务，只暂停当前 Turn
- 支持对话分叉（"如果换个方式做呢？"）

### 第二层：Event Bus

**新文件**：`packages/kernel/event_bus.py`

```python
class EventType(str, Enum):
    # Turn 事件
    TURN_STARTED = "turn.started"
    TURN_PAUSED = "turn.paused"
    TURN_RESUMED = "turn.resumed"
    TURN_COMPLETED = "turn.completed"
    TURN_FAILED = "turn.failed"
    TURN_CANCELLED = "turn.cancelled"

    # LLM 事件
    TOKEN_RECEIVED = "llm.token"          # 流式 token
    INTENT_CLASSIFIED = "llm.intent"      # 意图分类结果

    # 工具事件
    TOOL_CALL_STARTED = "tool.started"
    TOOL_CALL_COMPLETED = "tool.completed"
    TOOL_CALL_FAILED = "tool.failed"
    TOOL_PROGRESS = "tool.progress"       # 工具执行进度

    # 审批事件
    APPROVAL_NEEDED = "approval.needed"
    APPROVAL_GRANTED = "approval.granted"
    APPROVAL_REJECTED = "approval.rejected"

    # 系统事件
    ERROR = "system.error"
    SESSION_CREATED = "session.created"

class Event:
    type: EventType
    session_id: str
    turn_id: str | None
    data: dict
    timestamp: datetime

class EventBus:
    """进程内发布/订阅 + SSE 端点。"""

    def subscribe(session_id: str) -> asyncio.Queue[Event]
    def unsubscribe(queue: asyncio.Queue) -> None
    def emit(event: Event) -> None          # 非阻塞广播

    # SSE 端点
    async def sse_stream(session_id: str) -> AsyncIterator[str]
```

**前端改造**：
```javascript
// 旧：轮询
setInterval(async () => {
    const task = await fetch(`/api/v1/tasks/${id}`);
    updateUI(task);
}, 2000);

// 新：SSE 订阅
const es = new EventSource(`/api/v1/events/${sessionId}`);
es.onmessage = (e) => {
    const event = JSON.parse(e.data);
    switch(event.type) {
        case 'llm.token': appendText(event.data.token); break;
        case 'tool.started': showToolCard(event.data); break;
        case 'tool.completed': updateToolCard(event.data); break;
        case 'approval.needed': showApprovalCard(event.data); break;
        case 'turn.completed': showDelivery(event.data); break;
    }
};
```

### 第三层：Tool Router

**新文件**：`packages/kernel/tool_router.py`

```python
class ToolSpec:
    """工具规格（注册时提供）。"""
    name: str
    description: str
    category: str
    risk_level: str
    platforms: list[str]         # ["win32", "linux"]
    parameters: dict             # JSON Schema
    handler: Callable            # async (args, context) -> ToolResult
    parallel_safe: bool = True   # 是否可与其他工具并行

class ToolRouter:
    """动态工具路由。"""

    def register(spec: ToolSpec) -> None
    def unregister(name: str) -> None
    def get_available(platform: str) -> list[ToolSpec]
    def suggest(context: TurnContext, query: str) -> list[ToolSpec]

    async def execute_steps(
        steps: list[StepSpec],
        context: TurnContext,
        parallel: bool = True,
    ) -> list[ToolResult]:
        """执行工具步骤，支持并行。"""
        if parallel:
            # 并行执行所有 parallel_safe=True 的步骤
            tasks = [self._execute_one(s, context) for s in steps if s.tool.parallel_safe]
            results = await asyncio.gather(*tasks, return_exceptions=True)
        else:
            results = []
            for step in steps:
                result = await self._execute_one(step, context)
                results.append(result)
        return results

    async def _execute_one(step: StepSpec, context: TurnContext) -> ToolResult:
        # 1. 平台检查
        if context.platform not in step.tool.platforms:
            return ToolResult(error=f"Tool not available on {context.platform}")
        # 2. 参数验证
        validation = self.validate_args(step.tool.name, step.args)
        if not validation.ok:
            return ToolResult(error=validation.message)
        # 3. 策略检查
        policy_result = await self.policy_engine.check(step.tool.name, step.args)
        if policy_result.needs_approval:
            raise ApprovalNeeded(step)
        # 4. 执行
        return await step.tool.handler(step.args, context)
```

---

## 三、跨平台兼容策略

### 新文件：`packages/kernel/platform.py`

```python
import sys
from pathlib import Path

class Platform:
    """跨平台工具函数。"""

    @staticmethod
    def is_windows() -> bool:
        return sys.platform == "win32"

    @staticmethod
    def is_linux() -> bool:
        return sys.platform.startswith("linux")

    @staticmethod
    def is_macos() -> bool:
        return sys.platform == "darwin"

    @staticmethod
    def home_dir() -> Path:
        return Path.home()

    @staticmethod
    def desktop_dir() -> Path:
        if Platform.is_windows():
            return Path.home() / "Desktop"
        elif Platform.is_macos():
            return Path.home() / "Desktop"
        else:  # Linux
            import os
            desktop = os.environ.get("XDG_DESKTOP_DIR")
            if desktop:
                return Path(desktop)
            return Path.home() / "Desktop"

    @staticmethod
    def config_dir() -> Path:
        """应用配置目录。"""
        if Platform.is_windows():
            base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        elif Platform.is_macos():
            base = Path.home() / "Library" / "Application Support"
        else:
            base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        return base / "zcode"

    @staticmethod
    def data_dir() -> Path:
        """应用数据目录。"""
        if Platform.is_windows():
            base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        elif Platform.is_macos():
            base = Path.home() / "Library" / "Application Support"
        else:
            base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
        return base / "zcode"

    @staticmethod
    def temp_dir() -> Path:
        import tempfile
        return Path(tempfile.gettempdir())

    @staticmethod
    async def run_command(cmd: list[str], timeout: int = 30) -> CommandResult:
        """跨平台命令执行（不用 shell=True）。"""
        import asyncio
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return CommandResult(
            exit_code=proc.returncode,
            stdout=stdout.decode("utf-8", errors="replace"),
            stderr=stderr.decode("utf-8", errors="replace"),
        )
```

### 工具平台适配

```python
# 旧（只支持 Windows）：
from packages.platform.windows import process_tools, terminal_tools

# 新（运行时检测）：
from packages.kernel.platform import Platform

if Platform.is_windows():
    from packages.platform.windows import process_tools, terminal_tools
elif Platform.is_linux():
    from packages.platform.linux import process_tools, terminal_tools
```

---

## 四、新模块结构

```
packages/kernel/           ← 新增内核包
├── __init__.py
├── turn.py               ← Turn 系统（TurnManager + Turn）
├── turn_status.py        ← Turn 状态机
├── event_bus.py          ← 事件总线（EventBus + Event + EventType）
├── event_types.py        ← 事件类型定义
├── tool_router.py        ← 工具路由器（ToolRouter + ToolSpec）
├── tool_registry.py      ← 工具注册表（动态注册/发现）
├── platform.py           ← 跨平台工具函数
├── session.py            ← 会话管理（Session + SessionManager）
├── context.py            ← TurnContext（环境快照）
└── sse.py                ← SSE 端点（FastAPI StreamingResponse）
```

## 五、API 变更

### 新端点
```
# Turn 管理
POST   /api/v1/session/{id}/turn          # 创建新 Turn（发消息）
GET    /api/v1/session/{id}/turns          # 获取 Turn 历史
POST   /api/v1/turn/{id}/cancel            # 取消 Turn
POST   /api/v1/turn/{id}/fork              # 分叉 Turn

# 事件流
GET    /api/v1/events/{session_id}          # SSE 事件流
```

### 兼容旧端点
```
# 以下端点保持不变（前端渐进迁移）
POST   /api/v1/chat                         # 旧聊天（内部改用 Turn）
POST   /api/v1/tasks                        # 旧任务（内部改用 Turn）
GET    /api/v1/tasks/{id}                   # 旧轮询（保持可用）
```

## 六、实施步骤

### 第一天：Turn 系统 + 平台层
1. 创建 `packages/kernel/` 目录
2. 实现 `platform.py`（跨平台工具）
3. 实现 `turn.py`（TurnManager + Turn 状态机）
4. 实现 `session.py`（SessionManager）
5. 单元测试

### 第二天：Event Bus
1. 实现 `event_bus.py`（EventBus）
2. 实现 `sse.py`（SSE 端点）
3. 将 Orchestrator/Executor 的事件发射改为 EventBus
4. 前端改为 SSE 订阅（替代轮询）
5. 集成测试

### 第三天：Tool Router
1. 实现 `tool_router.py`（ToolRouter）
2. 实现 `tool_registry.py`（动态注册）
3. 将 37 个工具迁移到新注册表
4. 支持并行执行
5. 跨平台工具加载测试

### 第四天：集成 + 测试
1. 新旧 API 并行（兼容层）
2. 全功能测试（对话/工作/审批/技能/记忆）
3. 跨平台测试（Windows + Linux CI）
4. 性能测试（并行工具执行）

---

## 七、迁移策略（零破坏）

1. **旧 API 保持可用**：前端可以在旧轮询和新 SSE 之间切换
2. **渐进式迁移**：Orchestrator 内部改用 Turn，但对外接口不变
3. **一键回滚**：如果新内核有问题，切回旧 Orchestrator
4. **数据兼容**：现有 SQLite 数据库结构不变，Turn 表是新增

---

## 八、与参考项目的对应

| 我们的模块 | Codex 来源 | Pi 来源 | Hermes 来源 | OpenClaw 来源 |
|---|---|---|---|---|
| turn.py | session/turn.rs | agent-loop.ts | agent_runtime | 消息循环 |
| event_bus.py | event_mapping.rs | EventStream | 事件总线 | SSE |
| tool_router.py | tools/router.rs | AgentTool | 插件注册表 | 工具路由 |
| platform.py | exec_policy.rs | — | terminal backends | 跨平台 |
| context.py | context/ | Context类 | context_engine | 上下文注入 |
