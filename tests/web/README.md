# tests/web — 2026-08 批 1-22 验收脚本（自 web-test/ 抢救）

先跑 `python start_web.py` 起本地服务（http://localhost:8765），再运行各 verify/smoke/diag 脚本。

⚠️ `start_web.py` 指向真实桌面数据目录 `%LOCALAPPDATA%\zcode`，启动时会清空并重建其下 `skills/`——跑之前先备份，或临时 `set LOCALAPPDATA=<空目录>` 隔离。

脚本假定已注册测试用户 `smoketest2`（口令 `smoke-test-123`），没有的话先手动注册一次。

密钥：`start_web.py` 默认从本目录读 `apikey.txt`；活密钥已移至仓库外（本机归档目录，不进仓库），用时复制回本目录或设 `DEEPSEEK_API_KEY` 环境变量。

文件名不匹配 `test_*`，不会被 pytest 收集。
