"""OfferPilot local, sign-in-free server entry point."""

import argparse
import sys
import webbrowser

from offer_server.http import Handler, LocalServer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765, help="Loopback HTTP port (default: 8765)")
    parser.add_argument("--open", action="store_true", help="Open the application in a browser")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    try:
        server = LocalServer(("127.0.0.1", args.port), Handler)
    except OSError as exc:
        print(f"无法启动应用：{exc}。可用 --port 调整监听端口。", file=sys.stderr)
        return 1
    with server:
        url = f"http://127.0.0.1:{server.server_port}"
        print(f"OfferPilot 运行在 {url}（本地免登录模式）", flush=True)
        print("资料与历史保存在当前浏览器；账户和计费接口未启用。", flush=True)
        if args.open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
