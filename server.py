"""OfferPilot local server entry point."""

import argparse
import os
import sys
import webbrowser
from pathlib import Path

from offer_server.http import Handler, LocalServer
from offer_server.database import Database


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765, help="Loopback HTTP port (default: 8765)")
    parser.add_argument("--open", action="store_true", help="Open the application in a browser")
    parser.add_argument("--data-dir", default=os.environ.get("OFFERPILOT_DATA_DIR", ""),
                        help="Writable data directory (default: ~/.offerpilot)")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    data_dir = Path(args.data_dir).expanduser() if args.data_dir else Path.home() / ".offerpilot"
    try:
        database = Database(data_dir / "offerpilot.db")
        server = LocalServer(("127.0.0.1", args.port), Handler, database)
    except OSError as exc:
        print(f"无法启动应用：{exc}。可用 --port 和 --data-dir 调整配置。", file=sys.stderr)
        return 1
    with server:
        url = f"http://127.0.0.1:{server.server_port}"
        print(f"OfferPilot 运行在 {url}", flush=True)
        print(f"本地数据目录：{data_dir}", flush=True)
        if args.open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
