import subprocess
import time
import sys, os
import datetime
import html
from telegram import send_monitor_message
from monitor_throttle import CrashAlertThrottle, is_login_token_error, should_send_login_token_alert
from dotenv import load_dotenv

load_dotenv()
TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN")
MONITOR_ID = os.getenv("MONITOR_ID")
BOT_NAME = os.getenv("BOT_NAME", os.getenv("HOSTNAME", "maxtg"))

def run_with_restart():
    restart_alarm = False
    startup_reported = False
    restart_delay = 3
    max_restart_delay = 300
    crash_alert_throttle = CrashAlertThrottle()
    while True:
        try:
            print(f"[{datetime.datetime.now()}] Запуск main.py...")
            started_at = time.monotonic()
            
            process = subprocess.Popen(
                [sys.executable, "main.py"],
                stderr=subprocess.PIPE,
                text=True)
            restart_alarm = True
            while process.poll() is None:
                runtime = time.monotonic() - started_at
                if not startup_reported and runtime >= 60:
                    if MONITOR_ID:
                        send_monitor_message(
                            TG_BOT_TOKEN,
                            MONITOR_ID,
                            f"<b>[{html.escape(BOT_NAME)}] Бот встал</b>",
                        )
                    startup_reported = True
                time.sleep(1)
            exit_code = process.returncode
            runtime = time.monotonic() - started_at
            stderr = process.communicate()
            if runtime >= 60:
                restart_delay = 3
                startup_reported = False
            stderr_text = str(stderr)
            should_send_crash_alert = not (
                is_login_token_error(stderr_text) and not should_send_login_token_alert()
            )
            if MONITOR_ID and restart_alarm and should_send_crash_alert and crash_alert_throttle.should_send(time.monotonic()):
                send_monitor_message(
                    TG_BOT_TOKEN,
                    MONITOR_ID,
                    f"<b>[{html.escape(BOT_NAME)}] Скрипт упал</b>\n[{datetime.datetime.now()}] код: {exit_code}\nперезапуск через {restart_delay} сек.\nstderr:<pre>{html.escape(stderr_text)}</pre>"
                )
            if restart_alarm:
                restart_alarm = False
            print(f"[{datetime.datetime.now()}] Скрипт упал (код: {exit_code}). Перезапуск через {restart_delay} секунд...")
            print(f"[{BOT_NAME}] [FIX] crash_details: {stderr_text}", flush=True)
            time.sleep(restart_delay)
            restart_delay = min(restart_delay * 2, max_restart_delay)
                
        except KeyboardInterrupt:
            print(f"\n[{datetime.datetime.now()}] Остановлено пользователем")
            if process:
                process.terminate()
            break
        except Exception as e:
            print(f"[{datetime.datetime.now()}] Ошибка: {e}")
            time.sleep(3)

if __name__ == "__main__":
    run_with_restart()
