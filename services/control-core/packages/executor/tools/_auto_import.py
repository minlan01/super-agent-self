"""Auto-import all tool modules to trigger @tool_registry.register() decorators.

Adding a new tool = create the tool file + add one import line here.
"""

from packages.agent_core import sub_agent  # noqa: F401  (DelegateTask)
from packages.executor.tools import (
    bash_tool,  # noqa: F401
    browser_enhanced,  # noqa: F401
    browser_tools,  # noqa: F401
    capability_tools,  # noqa: F401 (Local agent delegate + API slots — D2/D6)
    checkpoint_tool,  # noqa: F401 (Snapshot list/restore — from Hermes checkpoint)
    clarify_tool,  # noqa: F401 (Ask user questions — from Hermes)
    clipboard_tool,  # noqa: F401 (Clipboard read on demand — E8)
    code_run_tool,  # noqa: F401 (Python code execution — from Hermes)
    context_recall_tool,  # noqa: F401 (Memory/context recall — from Hermes)
    cron_tool,  # noqa: F401 (Scheduled tasks — activates cron package)
    desktop_tools,  # noqa: F401
    doc_gen_tool,  # noqa: F401 (Word/Excel/PPT generation)
    doc_index_tool,  # noqa: F401 (Local document RAG — F3-3)
    edit_tool,  # noqa: F401 (Fuzzy file editing — E5)
    file_backup_tool,  # noqa: F401 (Backup/restore — from Hermes checkpoint)
    file_diff_tool,  # noqa: F401 (Change tracking — from Hermes working_diff)
    file_export_tool,  # noqa: F401 (file.export — present_files)
    file_locate_tool,  # noqa: F401 (Locate files by name — E10)
    file_watch_tool,  # noqa: F401 (One-shot file watching — F2-3)
    file_tools,  # noqa: F401
    image_gen_tool,  # noqa: F401 (CogView image generation)
    mcp_connect_tool,  # noqa: F401 (MCP server connection — activates mcp package)
    messaging_tool,  # noqa: F401
    notify_tool,  # noqa: F401 (Desktop notifications — cross-platform)
    ocr_tool,  # noqa: F401 (Local offline OCR — P6 batch 20)
    parallel_delegate_tool,  # noqa: F401 (Parallel sub-agents — from Hermes)
    personal_tools,  # noqa: F401
    plugin_factory_tool,  # noqa: F401 (Agent-written plugins + smoke test — F3-1)
    screen_capture_tool,  # noqa: F401 (Screenshot — E9)
    session_search_tool,  # noqa: F401 (Full-text conversation search — from Hermes)
    skill_learn_tool,  # noqa: F401 (Skill self-learning — from Hermes)
    skill_save_tool,  # noqa: F401 (Skill persistence — from Hermes)
    software_tools,  # noqa: F401 (Installed list + winget install — D1)
    todo_tool,  # noqa: F401 (Agent task list — from Hermes)
    tool_search_tool,  # noqa: F401 (Tool discovery — from Hermes)
    ui_card_tool,  # noqa: F401 (Declarative chat cards — D7)
    vision_analyze_tool,  # noqa: F401 (Image analysis — activates vision package)
    web_extract_tool,  # noqa: F401 (URL content extraction — from Hermes)
    web_search_tool,  # noqa: F401
)
from packages.platform.windows import process_tools, terminal_tools  # noqa: F401
