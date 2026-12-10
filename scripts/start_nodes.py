import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import httpx


ROOT = Path(__file__).resolve().parents[1]
PORTS = (8001, 8002, 8003)


def start_node(port, path, peers):
    command = [sys.executable, str(ROOT / "node.py"), "--port", str(port), "--data", str(path)]
    for peer in peers:
        command.extend(["--peer", peer])
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    return subprocess.Popen(command, cwd=ROOT, creationflags=flags)


def stop_node(process):
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            process.terminate()
        process.wait(timeout=6)
    except (OSError, subprocess.TimeoutExpired):
        if os.name == "nt" and process.poll() is None:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], check=False)
        else:
            process.kill()
        process.wait()


def wait_ready(port, process):
    deadline = time.monotonic() + 15
    last_error = "відповіді немає"
    with httpx.Client(trust_env=False, timeout=1) as client:
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"Вузол на порту {port} завершився з кодом {process.returncode}")
            try:
                response = client.get(f"http://127.0.0.1:{port}/validate")
                if response.is_success:
                    status = response.json()
                    # On Windows the venv launcher may be the server's parent.
                    server_pids = (status.get("pid"), status.get("parent_pid"))
                    if status.get("valid") is True and process.pid in server_pids:
                        return
                last_error = f"неочікувана відповідь перевірки готовності (HTTP {response.status_code})"
            except httpx.RequestError as error:
                last_error = str(error)
            time.sleep(0.1)
    raise RuntimeError(f"Вузол на порту {port} не готовий. {last_error}")


@contextmanager
def running_nodes(data_dir):
    urls = [f"http://127.0.0.1:{port}" for port in PORTS]
    processes = []
    try:
        for index, (port, url) in enumerate(zip(PORTS, urls), start=1):
            peers = [peer for peer in urls if peer != url]
            processes.append(start_node(port, data_dir / f"node{index}.json", peers))
        for port, process in zip(PORTS, processes):
            wait_ready(port, process)
        yield processes
    finally:
        for process in reversed(processes):
            stop_node(process)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Запуск трьох локальних вузлів Blockchain")
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data", help="каталог файлів ланцюгів")
    args = parser.parse_args()
    try:
        with running_nodes(args.data_dir.resolve()) as processes:
            for port in PORTS:
                print(f"Вузол на порту {port} готовий. Swagger UI — http://127.0.0.1:{port}/docs", flush=True)
            while all(process.poll() is None for process in processes):
                time.sleep(0.5)
            raise RuntimeError("Один із вузлів несподівано завершив роботу")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    if os.name == "nt":
        signal.signal(signal.SIGBREAK, signal.default_int_handler)
    main()
