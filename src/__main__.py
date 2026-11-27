import asyncio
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
    auth = WebAuth(
        DATA_DIR / "web_auth.json",
        os.environ.get("PUBLIC_BASE_URL", ""),
        os.environ.get("ALLOWED_HOSTS", ""),
    )
    # Without a password nobody can reach the sign-in browser, so it would run for nothing.
    login = LoginFlow(miner.accept_cookies, can_start=lambda: auth.enabled)
    miner.login = login
    shutting_down = asyncio.Event()
    app = create_app(miner, login, auth, logs, shutting_down)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="0.0.0.0",
            port=int(os.environ.get("PORT", "8080")),
            # Its records go to the handlers above, from warning up: the info lines hold client
            # addresses and Socket.IO session ids.
            log_config=None,
            log_level="warning",
            access_log=False,
            timeout_graceful_shutdown=5,
        )
    )
    miner_task = asyncio.create_task(miner.run())

    def stop() -> None:
        shutting_down.set()  # ends the open noVNC viewers, which serve() waits for
        server.should_exit = True

    def miner_done(task: asyncio.Task) -> None:
        # A dead miner would leave /healthz green; exit so the container restarts.
        if not task.cancelled() and task.exception() is not None:
            log_crash(task.exception())
            stop()

    miner_task.add_done_callback(miner_done)
    loop = asyncio.get_running_loop()
    # uvicorn re-raises the captured signal after serve(); this handler makes that a no-op, so the
    # cleanup in finally runs.
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop)
    try:
        await server.serve()
    finally:
        miner.on_change = login.on_change = logs.on_change = lambda: None  # no more pushes
        miner_task.cancel()
        # Miner.run stops its own watch when cancelled; awaiting it keeps that ahead of http.close().
        await asyncio.gather(miner_task, login.stop(), return_exceptions=True)
        await http.close()


if __name__ == "__main__":
    asyncio.run(main())
