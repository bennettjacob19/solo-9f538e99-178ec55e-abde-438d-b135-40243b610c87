"""进程编排器：同一容器内拉起“网关服务进程 + 独立看门狗进程”。

职责（刻意保持简单，回退执行全部归看门狗）：
- 启动网关服务（uvicorn）与独立看门狗（app.watchdog）两个子进程；
- 看门狗退出（崩溃/被杀）时自动重启看门狗 —— 即“单独重启看门狗”，
  计时与回退进度由看门狗从 SQLite 恢复；
- 网关进程在非试启动、且无回退进行中时异常退出，由编排器重新拉起；
  试启动期间或回退进行中，网关进程的生命周期完全归看门狗管理；
- 收到 SIGTERM/SIGINT 时终止两个子进程后退出。

用法：python -m app.supervisor   （docker compose 的默认启动命令）
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from .storage import Store, get_meta
from .watchdog import pid_alive

ROOT = Path(__file__).resolve().parents[1]

GATEWAY_HOST = os.environ.get("GATEWAY_HOST", "127.0.0.1")
GATEWAY_PORT = os.environ.get("GATEWAY_PORT", "8000")

GATEWAY_CMD = [
    sys.executable, "-m", "uvicorn", "app.main:app",
    "--host", GATEWAY_HOST, "--port", GATEWAY_PORT,
]
WATCHDOG_CMD = [sys.executable, "-m", "app.watchdog"]


def log(msg: str) -> None:
    print(f"[supervisor {time.strftime('%H:%M:%S')}] {msg}", flush=True)


class Supervisor:
    def __init__(self) -> None:
        self.store = Store()
        self.gateway: Optional[subprocess.Popen] = None
        self.watchdog: Optional[subprocess.Popen] = None
        self._stopping = False

    # ------------------------------------------------------------------ #

    def start_gateway(self) -> None:
        self.gateway = subprocess.Popen(
            GATEWAY_CMD, cwd=str(ROOT), env={**os.environ},
        )
        log(f"网关服务进程已启动 pid={self.gateway.pid} "
            f"({GATEWAY_HOST}:{GATEWAY_PORT})")

    def start_watchdog(self) -> None:
        self.watchdog = subprocess.Popen(
            WATCHDOG_CMD, cwd=str(ROOT), env={**os.environ},
        )
        log(f"独立看门狗已启动 pid={self.watchdog.pid}")

    def gateway_state(self) -> tuple[bool, str]:
        """网关是否在运行；不在运行时给出谁负责（watchdog|supervisor）。"""
        if self.gateway is not None and self.gateway.poll() is None:
            return True, "supervisor"
        try:
            with self.store.tx() as conn:
                pid_raw = get_meta(conn, "gateway_pid")
                rollback = get_meta(conn, "wd_rollback")
                phase = get_meta(conn, "boot_phase", "normal")
        except Exception:  # noqa: BLE001 - DB 尚未就绪等
            return True, "supervisor"
        if pid_raw:
            try:
                if pid_alive(int(pid_raw)):
                    return True, "watchdog"  # 看门狗回退时拉起的新进程
            except ValueError:
                pass
        # 试启动中或回退进行中：网关进程归看门狗管（挂起/被杀/冷启动）
        if rollback or phase == "trial":
            return True, "watchdog"
        return False, "supervisor"

    # ------------------------------------------------------------------ #

    def stop_all(self, *_args) -> None:
        self._stopping = True
        for name, proc in (("watchdog", self.watchdog), ("gateway", self.gateway)):
            if proc is not None and proc.poll() is None:
                log(f"终止 {name} pid={proc.pid}")
                proc.terminate()
        # 看门狗拉起的替代网关进程也一并终止
        try:
            with self.store.tx() as conn:
                pid_raw = get_meta(conn, "gateway_pid")
            if pid_raw:
                pid = int(pid_raw)
                if pid_alive(pid) and (self.gateway is None or pid != self.gateway.pid):
                    os.kill(pid, signal.SIGTERM)
        except Exception:  # noqa: BLE001
            pass

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self.stop_all)
        signal.signal(signal.SIGINT, self.stop_all)
        log(f"编排器启动 pid={os.getpid()}，DB={self.store.path}")
        self.start_gateway()
        self.start_watchdog()
        while not self._stopping:
            time.sleep(1.0)
            if self._stopping:
                break
            if self.watchdog is None or self.watchdog.poll() is not None:
                code = self.watchdog.poll() if self.watchdog else None
                log(f"看门狗退出（code={code}），单独重启看门狗")
                self.start_watchdog()
            alive, _owner = self.gateway_state()
            if not alive and not self._stopping:
                log("网关进程异常退出且非试启动/回退期间，编排器重新拉起")
                self.start_gateway()
        # 等待子进程退出
        for proc in (self.watchdog, self.gateway):
            if proc is not None:
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
        return 0


def main() -> None:
    raise SystemExit(Supervisor().run())


if __name__ == "__main__":
    main()
