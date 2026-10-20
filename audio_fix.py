"""
Перезапуск службы звука Windows (Audiosrv), когда микрофон «онемел».

На Surface Laptop 7 (Snapdragon) после сна драйвер Qualcomm иногда отдаёт вместо звука почти нули —
в любом API (MME, DirectSound, WASAPI), пока не перезапустить Audiosrv. Перезапуск требует прав
администратора, поэтому audio_fix_setup.ps1 один раз создаёт задачу планировщика от SYSTEM, которую
может запускать обычный пользователь. Без задачи — только по просьбе пользователя, через окно UAC.
"""
import logging
import subprocess
import time

TASK_NAME = "DictationAudioRestart"
RESTART_TIMEOUT = 20

log = logging.getLogger("dictation")
_NO_WINDOW = 0x08000000   # CREATE_NO_WINDOW


def _run(args, timeout=10):
    return subprocess.run(args, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW)


def task_exists():
    try:
        return _run(["schtasks", "/query", "/tn", TASK_NAME]).returncode == 0
    except Exception:
        return False


def _service_state():
    """PID процесса службы звука и запущена ли она: по смене PID видно, что перезапуск прошёл."""
    try:
        out = _run(["sc", "queryex", "Audiosrv"]).stdout.decode("cp866", "replace")
    except Exception:
        return None, False
    pid = next((ln.split(":")[1].strip() for ln in out.splitlines() if ln.strip().startswith("PID")), None)
    return pid, "RUNNING" in out


def restart_audio(elevate=False):
    """Перезапустить Audiosrv и дождаться, пока служба снова работает. True — получилось.
    elevate=True и задачи нет — спросить права администратора (окно UAC)."""
    pid0, _ = _service_state()
    if task_exists():
        r = _run(["schtasks", "/run", "/tn", TASK_NAME])
        if r.returncode != 0:
            log.warning("задача %s не запустилась: %s", TASK_NAME, r.stderr.decode("cp866", "replace").strip())
            return False
    elif elevate:
        try:
            _run(["powershell", "-NoProfile", "-Command",
                  "Start-Process powershell -Verb RunAs -Wait -WindowStyle Hidden "
                  "-ArgumentList '-NoProfile -Command Restart-Service Audiosrv -Force'"], timeout=120)
        except Exception as e:
            log.warning("перезапуск звука от администратора не удался: %s", e)
            return False
    else:
        return False
    deadline = time.time() + RESTART_TIMEOUT
    while time.time() < deadline:
        time.sleep(0.5)
        pid, running = _service_state()
        if running and pid and pid != pid0:
            time.sleep(0.5)   # службе нужно мгновение, чтобы снова отдать устройства
            return True
    log.warning("служба звука не перезапустилась за %d с", RESTART_TIMEOUT)
    return False
