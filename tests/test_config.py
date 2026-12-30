from datetime import timedelta

from subaru_mcp.config import Settings


def test_settings_from_env_applies_defaults_and_floors():
    defaults = Settings.from_env({})
    assert defaults.wake_cooldown == timedelta(hours=2)
    assert defaults.wake_daily_cap == 3
    assert defaults.country == "USA"

    tuned = Settings.from_env(
        {
            "SUBARU_WAKE_COOLDOWN_MINUTES": "1",
            "SUBARU_WAKE_DAILY_CAP": "-4",
            "XDG_STATE_HOME": "/var/lib/x",
        }
    )
    assert tuned.wake_cooldown == timedelta(minutes=5)  # floored
    assert tuned.wake_daily_cap == 0
    assert str(tuned.device_id_path) == "/var/lib/x/subaru-mcp/device_id"
    assert defaults.http_bind == "127.0.0.1"
