"""Run the host development services and shut them down together."""

import os
import signal
import subprocess
import time
from contextlib import suppress


def stop_on_signal(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


def signal_group(process: subprocess.Popen, signum: int) -> None:
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signum)


def main() -> int:
    signal.signal(signal.SIGTERM, stop_on_signal)
    processes: dict[str, subprocess.Popen] = {}
    try:
        for recipe in ("api-local", "worker", "frontend-dev"):
            processes[recipe] = subprocess.Popen(
                ["just", recipe], start_new_session=True
            )
        while True:
            for recipe, process in processes.items():
                status = process.poll()
                if status is not None:
                    print(f"{recipe} exited with status {status}. Stopping dev services.")
                    return max(1, status) if status >= 0 else 128 - status
            time.sleep(0.2)
    except KeyboardInterrupt:
        return 130
    finally:
        for process in processes.values():
            signal_group(process, signal.SIGTERM)
        deadline = time.monotonic() + 5
        for process in processes.values():
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=max(0, deadline - time.monotonic()))
        for process in processes.values():
            signal_group(process, signal.SIGKILL)
            process.wait()


if __name__ == "__main__":
    raise SystemExit(main())
