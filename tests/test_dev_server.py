import runpy
from pathlib import Path


def test_dev_server_switches_use_the_miner_setters():
    # FakeMiner borrows these setters from Miner, so it needs every helper they call.
    ns = runpy.run_path(
        str(Path(__file__).parents[1] / "scripts" / "dev_server.py"), run_name="dev"
    )
    miner = ns["FakeMiner"]()
    miner.set_open_cases(False)
    miner.set_session_check(False)
    miner.set_discord(events={"claimed": False})
    assert miner.settings.open_cases is False
    assert miner.settings.session_check is False
    assert miner.settings.discord_events["claimed"] is False
