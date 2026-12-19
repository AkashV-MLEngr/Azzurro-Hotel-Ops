from __future__ import annotations

import logging

from flask import Flask

from .api_client import RateLimitedHotelClient
from .config import Config, load_config
from .engine import HotelEngine
from .routes import bp
from .state import HotelState


def create_app(config: Config | None = None, start_engine: bool | None = None) -> Flask:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    cfg = config or load_config()
    state = HotelState(
        state_file=cfg.state_file,
        max_cleaners=cfg.max_cleaners,
        repair_workers=cfg.repair_workers,
    )
    client = RateLimitedHotelClient(
        base_url=cfg.api_base_url,
        api_key=cfg.api_key,
        max_rps=cfg.max_requests_per_sec,
        timeout_sec=cfg.request_timeout_sec,
        max_retries=cfg.max_retries,
        on_hotel_time=state.update_hotel_time,
    )
    engine = HotelEngine(config=cfg, state=state, client=client)

    app = Flask(__name__)
    app.config["HOTEL_CONFIG"] = cfg
    app.config["HOTEL_STATE"] = state
    app.config["HOTEL_CLIENT"] = client
    app.config["HOTEL_ENGINE"] = engine
    app.register_blueprint(bp)

    should_start = cfg.auto_start_engine if start_engine is None else start_engine
    if should_start:
        engine.start()

    return app
