import asyncio
import contextlib
import logging
import logging.handlers
import os
import signal
import sys

import uvicorn

from src.auth.desktop import LoginFlow
from src.auth.session import SessionStore
from src.config import DATA_DIR, LOG_DIR, Settings
from src.kick.api import KickAPI
from src.kick.http import KickHTTP
from src.miner import Miner, log_crash
from src.web.app import create_app
from src.web.auth import WebAuth
from src.web.state import LogBuffer


async def main() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logs = LogBuffer()
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    file_handler = logging.handlers.TimedRotatingFileHandler(
        LOG_DIR / "miner.log", when="midnight", backupCount=5, encoding="utf-8"
    )
    for handler in (logging.StreamHandler(sys.stdout), file_handler, logs):
        handler.setFormatter(formatter)
        logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.INFO)

    settings_path = DATA_DIR / "settings.json"
    settings = Settings.load(settings_path)
    sessions = SessionStore(DATA_DIR / "session.json")
    http = KickHTTP(sessions.token)
    miner = Miner(
        settings,
        settings_path,
        KickAPI(http),
        sessions,
        None,
        history_path=DATA_DIR / "claims.json",
    )
    login = LoginFlow(miner.accept_cookies)
    miner.login = login
    auth = WebAuth(DATA_DIR / "web_auth.json", os.environ.get("PUBLIC_BASE_URL", ""))
    app = create_app(miner, login, auth, logs)
    server = uvicorn.Server(
        uvicorn.Config(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
    )
    # After Config, which sets up uvicorn's loggers: the 30 s healthcheck would bury the miner lines.
    logging.getLogger("uvicorn.access").addFilter(lambda r: "/healthz " not in r.getMessage())
    miner_task = asyncio.create_task(miner.run())

    def miner_done(task: asyncio.Task) -> None:
        # A dead miner would leave /healthz green; exit so the container restarts.
        if not task.cancelled() and task.exception() is not None:
            log_crash(task.exception())
            server.should_exit = True

    miner_task.add_done_callback(miner_done)
    loop = asyncio.get_running_loop()
    # uvicorn re-raises the captured SIGTERM after serve(); this handler makes that a no-op so the cleanup in finally runs.
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, lambda: setattr(server, "should_exit", True))
    try:
        await server.serve()
    finally:
        # Miner.run stops its own watch when cancelled; awaiting it keeps that ahead of http.close().
        miner_task.cancel()
        await asyncio.gather(miner_task, return_exceptions=True)
        with contextlib.suppress(Exception):
            await login.stop()
        await http.close()


asyncio.run(main())
