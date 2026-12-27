"""启动 wonsor-mas 人机交互实时界面（HMI）本地服务。

运行：
    PYTHONIOENCODING=utf-8 python scripts/run_hmi.py
    PYTHONIOENCODING=utf-8 python scripts/run_hmi.py --port 8765 --open
"""
from __future__ import annotations

import argparse
import sys
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from wonsor_mas.hmi import HmiSession, create_server  # noqa: E402
from wonsor_mas.runtime import MASSystem  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="wonsor-mas 人机交互实时控制台（本地回环 HTTP + SSE，离线无外部依赖）",
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认本地回环 127.0.0.1")
    parser.add_argument("--port", type=int, default=8765, help="监听端口，默认 8765；0 表示自动分配")
    parser.add_argument("--level", default="L2", help="初始权限等级（L0-L4），默认 L2")
    parser.add_argument("--interval", type=float, default=1000.0,
                        help="模拟产线节拍（毫秒），默认 1000")
    parser.add_argument("--no-sim", action="store_true", help="启动时不自动开启模拟产线轮询")
    parser.add_argument("--no-evolution", action="store_true", help="关闭自进化引擎以模拟生产默认装配")
    parser.add_argument("--auto-confirm", action="store_true",
                        help="启用自动确认（NG 直接推进 8D/抽检，不进入人工待确认队列）")
    parser.add_argument("--evolution-dir", default=None,
                        help="自进化持久化目录（默认内存模式，不落盘）")
    parser.add_argument("--open", action="store_true", help="启动后在系统默认浏览器打开控制台")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    system = MASSystem(
        level=args.level,
        seed_demo=True,
        auto_confirm=args.auto_confirm,
        evolution_enabled=not args.no_evolution,
        evolution_dir=args.evolution_dir,
    )
    session = HmiSession(system, sim_interval_ms=args.interval)
    try:
        server = create_server(session, host=args.host, port=args.port)
    except OSError as exc:
        print(f"启动失败：无法绑定 {args.host}:{args.port}（{exc}）", file=sys.stderr)
        session.close()
        return 1

    host, port = server.server_address[0], server.server_address[1]
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    url = f"http://{display_host}:{port}/"

    try:
        if not args.no_sim:
            session.start_sim()
        state = session.state()
        print("=" * 66)
        print("WONSOR-MAS 人机交互实时控制台（HMI）已启动")
        print(f"  访问地址 : {url}")
        print(f"  权限等级 : {state['level']}（{state['level_semantics']}）")
        print(f"  模拟产线 : {'运行中' if state['session']['sim_running'] else '未启动'} · 节拍 {args.interval:g} ms")
        print(f"  自进化   : {'已启用' if state['evolution']['enabled'] else '未启用'}"
              f" · 自动转正={state['evolution']['auto_promote']}"
              f" · 自动触发={state['evolution']['auto_trigger']}")
        print(f"  人工确认 : {'自动确认' if state['session']['auto_confirm'] else 'NG 进入人工待确认队列'}")
        print("  治理边界 : 所有人工动作经白名单分发 → 审批/门禁/审计链；不直接写共享记忆或产线")
        print("  停止服务 : Ctrl+C")
        print("=" * 66, flush=True)
        if args.open:
            try:
                webbrowser.open(url)
            except Exception:  # noqa: BLE001 - 浏览器打开失败不影响服务
                pass
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\n收到停止信号，正在关闭 HMI 服务…")
    finally:
        session.close()
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
