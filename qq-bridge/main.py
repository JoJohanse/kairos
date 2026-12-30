#!/usr/bin/env python3
"""Entry point: QQ Bot WebSocket -> Alma REST bridge + loopback POST /push."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
from pathlib import Path

import httpx
from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parent))

from alma_client import AlmaClient
from bridge import QQAlmaBridge, create_push_app
from config import BridgeConfig
from qq_api import QQRestClient
from thread_store import ThreadMappingStore
from qq_token import TokenManager
from ws_gateway import QQGateway

logger = logging.getLogger("alma-qq-bridge")


def build_components(config: BridgeConfig, http_client: httpx.AsyncClient):
    tokens = TokenManager(
        config.app_id,
        config.client_secret,
        token_url=config.token_url,
        client=http_client,
        refresh_margin=config.token_refresh_margin,
    )
    alma = AlmaClient(config.alma_base_url)
    qq_api = QQRestClient(config, tokens, client=http_client)
    store = ThreadMappingStore(config.mapping_file, create_thread=alma.create_thread)
    bridge = QQAlmaBridge(config, tokens, qq_api, alma, store)
    gateway = QQGateway(config, tokens, bridge.handle_event, http_client=http_client)
    return tokens, alma, bridge, gateway


async def run_forever(config: BridgeConfig) -> None:
    async with httpx.AsyncClient(timeout=config.api_timeout) as http_client:
        tokens, alma, bridge, gateway = build_components(config, http_client)
        runner = web.AppRunner(create_push_app(bridge), access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, config.push_host, config.push_port)
        await site.start()
        logger.info(
            "Push endpoint listening on http://%s:%d/push", config.push_host, config.push_port
        )
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass
        gw_task = asyncio.create_task(gateway.run())
        stop_task = asyncio.create_task(stop_event.wait())
        done, pending = await asyncio.wait({gw_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        if stop_task in done:
            await gateway.stop()
        await gw_task
        stop_task.cancel()
        await runner.cleanup()
        await alma.aclose()
        logger.info("Bridge stopped (fatal=%s)", gateway.fatal_reason)


def main() -> int:
    parser = argparse.ArgumentParser(description="QQ Bot -> Alma daemon bridge")
    parser.add_argument("--env-file", default=None, help="dotenv file with QQ_* credentials")
    parser.add_argument("--alma-base-url", default=None, help="Alma REST base URL")
    parser.add_argument("--push-host", default=None)
    parser.add_argument("--push-port", type=int, default=None)
    parser.add_argument("--mapping-file", default=None)
    parser.add_argument("--check-config", action="store_true", help="Validate config without connecting")
    args = parser.parse_args()

    # Build config from env file + environment, then apply explicit CLI overrides.
    config = BridgeConfig.from_env(env_file=args.env_file)
    overrides = {
        "alma_base_url": args.alma_base_url,
        "push_host": args.push_host,
        "push_port": args.push_port,
        "mapping_file": args.mapping_file,
    }
    config = BridgeConfig(
        **{**config.__dict__, **{k: v for k, v in overrides.items() if v is not None}}
    )
    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    if args.check_config:
        print(json.dumps(config.redacted_summary(), ensure_ascii=False, indent=2))
        return 0
    logger.info("Starting QQ->Alma bridge: %s", json.dumps(config.redacted_summary()))
    try:
        asyncio.run(run_forever(config))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
