import os
import time


def should_send_login_token_alert(cooldown_seconds: int = 3600) -> bool:
    path = "/tmp/maxtg_login_token_alert_last"
    now = time.time()
    try:
        with open(path, "r", encoding="utf-8") as file:
            last_sent = float(file.read().strip() or "0")
    except (OSError, ValueError):
        last_sent = 0

    if now - last_sent < cooldown_seconds:
        return False

    tmp_path = f"{path}.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as file:
        file.write(str(now))
    os.replace(tmp_path, path)
    return True


def is_login_token_error(*values) -> bool:
    return any("login.token" in str(value) for value in values)
