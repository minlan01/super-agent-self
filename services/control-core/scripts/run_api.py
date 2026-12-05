"""Run the API server（开发用；打包态另有入口，不经过这里）.

两条规则：
1. 监听地址读环境变量 ``ZCODE_API_HOST``，默认 ``127.0.0.1``（只绑本机）。确实要对外
   监听时显式设置，例如 ``ZCODE_API_HOST=0.0.0.0``；端口固定 8000，``reload=True``。
2. ``ZCODE_API_PROFILE=desktop`` 的路由表包含系统配置、终端等敏感接口，而本脚本没有
   sidecar token 门。没有显式设置 ``ZCODE_ALLOW_UNGATED_DESKTOP=1`` 时拒绝启动（往
   stderr 说明原因，退出码 2）。放行后也只在本机调试，保持监听 ``127.0.0.1``。
"""

import os
import sys
from pathlib import Path

import uvicorn

project_root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(project_root))


# 只有这些监听地址算「只绑本机」（大小写不敏感）。
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def main() -> None:
    profile = os.getenv("ZCODE_API_PROFILE", "full").strip().lower()
    if profile == "desktop" and os.getenv("ZCODE_ALLOW_UNGATED_DESKTOP") != "1":
        print(
            "拒绝启动：ZCODE_API_PROFILE=desktop 的路由表包含系统配置、终端等敏感接口，"
            "而 scripts/run_api.py 没有 sidecar token 门，启动了就会把它们直接暴露在监听地址上。\n"
            "只在本机调试时显式设置 ZCODE_ALLOW_UNGATED_DESKTOP=1 放行，"
            "并保持监听 127.0.0.1（不要把 ZCODE_API_HOST 改成 0.0.0.0）。",
            file=sys.stderr,
        )
        raise SystemExit(2)

    # 空值视为未设置：host="" 不会被 uvicorn 当成 127.0.0.1。
    host = os.getenv("ZCODE_API_HOST") or "127.0.0.1"
    if profile == "desktop" and host.lower() not in _LOOPBACK_HOSTS:
        # 放行只说明知道 desktop 路由表没有门，不代表可以对外监听：不拒绝，只警告。
        print(
            "警告：desktop 路由表包含系统配置、终端等敏感接口，而 scripts/run_api.py 没有 sidecar "
            f"token 门，现在正在对外监听 {host}，敏感接口会直接暴露在这个地址上。"
            "建议保持监听 127.0.0.1（去掉 ZCODE_API_HOST）。",
            file=sys.stderr,
        )

    uvicorn.run(
        "apps.api_server.main:app",
        host=host,
        port=8000,
        reload=True,
    )


if __name__ == "__main__":
    main()
