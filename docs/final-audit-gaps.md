# 最终审计：遗漏分析与补充计划

## 一、已完成的 40 个工具（按分类）

| 分类 | 工具 | 数量 |
|---|---|---|
| agent | delegate.task, delegate.parallel | 2 |
| browser | browser.open/click/extract_text/screenshot/monitor/bookmark | 6 |
| desktop | desktop.click/type/screenshot/windows/files | 5 |
| development | code.run | 1 |
| file | file.read/write_markdown/write_docx/delete/list/search/summarize + file.export | 8 |
| memory | context.recall | 1 |
| messaging | message.send | 1 |
| planning | todo | 1 |
| system | shell.execute, process.execute, terminal.*(9), skill.learn, skill.save, tool.search | 13 |
| web | web.search, web.extract | 2 |

## 二、遗漏分析（按优先级）

### 🔴 高优先级遗漏（影响核心体验）

| # | 遗漏 | 影响 | 修复难度 | 来源 |
|---|---|---|---|---|
| 1 | **安全模块未集成到工具管道** | url_safety/threat_patterns/spill_safety 写了但工具不调用 | 中（改 base.py 的 execute 前置检查） | Hermes |
| 2 | **LLM 不流式输出 token** | 用户等完整回复，没有打字机实时感 | 中（改 provider 加 stream） | Codex |
| 3 | **8 个已有包未激活** | voice/vision/mcp/plugins/cron/notification/cache/evaluation 白白存在 | 高（需要逐个写工具） | 自己 |

### 🟡 中优先级遗漏（Hermes 有我们缺的）

| # | 遗漏 | 功能 | 修复难度 | 来源 |
|---|---|---|---|---|
| 4 | checkpoint_manager | 会话检查点/恢复/回滚 | 中 | Hermes |
| 5 | clarify_tool | Agent 主动向用户提问澄清 | 低 | Hermes |
| 6 | working_diff | 跟踪 Agent 做了什么文件变更 | 低 | Hermes |
| 7 | image.generate 风险等级错误 | 应该是 medium 不是已标的 | 低 | 自己 |

### 🟢 低优先级遗漏（高级功能，可后续加）

| # | 遗漏 | 功能 | 优先级低的原因 |
|---|---|---|---|
| 8 | tts_tool / voice_mode | 语音合成/语音交互 | 需要 TTS API key |
| 9 | wake_word | 语音唤醒 | 需要麦克风权限 |
| 10 | vision_tools | 图像理解 | 需要 vision API |
| 11 | transcription_tools | 音频转文字 | 需要 Whisper |
| 12 | video_generation_tool | 视频生成 | 需要 video API |
| 13 | x_search_tool | Twitter/X 搜索 | X API 限制多 |
| 14 | computer_use_tool | 高级桌面控制 | 已有 desktop.* 覆盖基础 |

## 三、建议的补充动作（编译前快速修复）

### 立即修复（30 分钟内）

| # | 修复 | 具体改动 |
|---|---|---|
| A | 安全集成到 shell.execute | 在 bash_tool.py 加 threat_patterns.is_dangerous_command 检查 |
| B | 安全集成到 web.* | 在 web_search/web_extract 加 url_safety.check_url_safety |
| C | 安全集成到所有工具输出 | 在 base.py 的 execute 后加 spill_safety.redact_secrets |
| D | clarify_tool | 新增一个简单工具让 Agent 能问用户问题 |

### 编译后可加（不急）

- 激活 8 个已有包（voice/vision/mcp 等）
- checkpoint_manager
- working_diff
- LLM 流式输出
