from __future__ import annotations

import argparse
import os

from app import create_app
from app.config import load_config


def main() -> None:
    parser = argparse.ArgumentParser(description="Autonomous Hotel Operations Console (Flask)")
    parser.add_argument("--api-url", help="Override hotel API base URL (e.g. local simulator)")
    parser.add_argument("--api-key", help="Override hotel API bearer key")
    parser.add_argument("--port", type=int, help="Override Flask dashboard port (default 5050)")
    parser.add_argument("--no-auto-start", action="store_true", help="Start dashboard without polling until toggled on")
    parser.add_argument("--fresh", action="store_true", help="Clear persisted local state before starting")
    args = parser.parse_args()

    cfg = load_config()
    if args.api_url:
        cfg.api_base_url = args.api_url.rstrip("/")
    if args.api_key:
        cfg.api_key = args.api_key
    if args.port:
        cfg.flask_port = args.port
    if args.no_auto_start:
        cfg.auto_start_engine = False
    if args.fresh and cfg.state_file.exists():
        cfg.state_file.unlink()

    app = create_app(cfg, start_engine=cfg.auto_start_engine)

    print("\n" + "=" * 68)
    print("  AUTONOMOUS HOTEL OPERATIONS CONSOLE")
    print("=" * 68)
    print(f"  Dashboard : http://{cfg.flask_host}:{cfg.flask_port}")
    print(f"  Hotel API : {cfg.api_base_url}")
    print(f"  API Key   : {cfg.masked_key}")
    print(f"  Max Rate  : {cfg.max_requests_per_sec} req/s (safe buffer below 5/s)")
    print(f"  AI Boost  : {'ON' if cfg.ai_enabled else 'OFF (deterministic rules active)'}")
    print(f"  State File: {cfg.state_file}")
    print("=" * 68 + "\n", flush=True)

    # use_reloader=False ensures only ONE background engine thread runs!
    app.run(host=cfg.flask_host, port=cfg.flask_port, debug=False, use_reloader=False, threaded=True)


if __name__ == "__main__":
    main()
