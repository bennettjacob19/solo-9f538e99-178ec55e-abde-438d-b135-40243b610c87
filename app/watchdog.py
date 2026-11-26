"""独立看门狗进程：试启动卡死时把服务切回已确认旧区。

与网关服务进程（uvicorn）完全独立：单独 OS 进程、单独启动/重启。
工作方式：

1. 周期性用 HTTP 探测“实际提供 API 的进程”（GET /api/health），
   探测结果带启动号（boot_id），只认可与当前试启动启动号一致的成功探测；
2. 未确认的试启动“连续无响应”达到时限（/docs 里 PUT /api/watchdog/config 的
   unresponsive_timeout_ms）即自动回退：
     - 单个 BEGIN IMMEDIATE 事务内提交回退判定（与 confirm 先提交者胜），
       读取实际启动的已确认区镜像、只写一条启动日志（boot_events, role=rollback）；
     - 杀掉卡死的网关进程，按 cold_start_delay_ms 模拟旧区冷启动延时后，
       在原地址（同 host:port）重新拉起网关进程，等待其恢复健康；
3. 所有状态落 SQLite，看门狗单独重启后：
     - 从最近一次成功探测继续计时；尚未探测成功则从试启动时刻计时；
     - 已开始的回退接着完成，且每次回退最多冷启动旧区一次；
4. 全程采样网关服务进程 RSS（/proc/<pid>/status VmHWM），
   记录演练期间网关服务进程峰值，回退报告给出“判定超时 -> 恢复服务”用时。

仅依赖标准库 + 本仓库 app.storage / app.firmware。
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import traceback
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from . import firmware as fw
from .storage import Store, get_meta, set_meta

ROOT = Path(__file__).resolve().parents[1]

# --------------------------------------------------------------------------- #
# 配置（键即 SQLite meta 键；PUT /api/watchdog/config 可改，看门狗每周期重读）
# --------------------------------------------------------------------------- #

CONFIG_DEFAULTS: dict[str, int] = {
    "wd_cfg_unresponsive_timeout_ms": 5000,   # 试启动无响应时限
    "wd_cfg_probe_interval_ms": 500,          # 探测周期
    "wd_cfg_probe_timeout_ms": 1000,          # 单次探测 HTTP 超时
    "wd_cfg_cold_start_delay_ms": 0,          # 旧区模拟冷启动延时
}

RESTORE_DEADLINE_S = 60.0  # 冷启动后等待服务恢复的上限


def load_config(conn) -> dict[str, int]:
    cfg: dict[str, int] = {}
    for key, default in CONFIG_DEFAULTS.items():
        raw = get_meta(conn, key)
        try:
            cfg[key] = int(raw) if raw is not None else default
        except (TypeError, ValueError):
            cfg[key] = default
    return cfg


def cfg_short(cfg: dict[str, int]) -> dict[str, int]:
    """配置字典换成短键名，便于 API 展示。"""
    return {
        "unresponsive_timeout_ms": cfg["wd_cfg_unresponsive_timeout_ms"],
        "probe_interval_ms": cfg["wd_cfg_probe_interval_ms"],
        "probe_timeout_ms": cfg["wd_cfg_probe_timeout_ms"],
        "cold_start_delay_ms": cfg["wd_cfg_cold_start_delay_ms"],
    }


# --------------------------------------------------------------------------- #
# 纯函数（可单测）
# --------------------------------------------------------------------------- #

def unresponsive_base(
    last_ok_boot_id: Optional[int],
    last_ok_at: Optional[float],
    trial_boot_id: int,
    trial_started_ts: float,
) -> float:
    """连续无响应的计时起点。

    有与当前试启动启动号一致的成功探测 -> 从最近一次成功探测计时；
    否则（尚未探测成功 / 成功探测属于旧启动号）-> 从试启动时刻计时。
    看门狗单独重启后同样按此规则从 SQLite 恢复计时。
    """
    if last_ok_boot_id is not None and last_ok_boot_id == trial_boot_id and last_ok_at is not None:
        return last_ok_at
    return trial_started_ts


def read_rss_bytes(pid: int) -> tuple[Optional[int], Optional[int]]:
    """读 /proc/<pid>/status，返回 (VmRSS, VmHWM) 字节；进程不存在返回 (None, None)。"""
    try:
        with open(f"/proc/{pid}/status", "r", encoding="ascii") as fh:
            rss = hwm = None
            for line in fh:
                if line.startswith("VmRSS:"):
                    rss = int(line.split()[1]) * 1024
                elif line.startswith("VmHWM:"):
                    hwm = int(line.split()[1]) * 1024
                if rss is not None and hwm is not None:
                    break
            return rss, hwm
    except (OSError, ValueError, IndexError):
        return None, None


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# --------------------------------------------------------------------------- #
# 状态快照
# --------------------------------------------------------------------------- #

def _f(val: Optional[str]) -> Optional[float]:
    try:
        return float(val) if val is not None else None
    except (TypeError, ValueError):
        return None


def _i(val: Optional[str]) -> Optional[int]:
    try:
        return int(val) if val is not None else None
    except (TypeError, ValueError):
        return None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def snapshot(conn) -> dict[str, Any]:
    rollback_raw = get_meta(conn, "wd_rollback")
    return {
        "initialized": get_meta(conn, "initialized") == "1",
        "cfg": load_config(conn),
        "boot_phase": get_meta(conn, "boot_phase", "normal"),
        "confirmed_slot": get_meta(conn, "confirmed_slot"),
        "trial_slot": get_meta(conn, "trial_slot"),
        "trial_boot_id": _i(get_meta(conn, "trial_boot_id")),
        "trial_started_ts": _f(get_meta(conn, "trial_started_ts")),
        "active_session_id": get_meta(conn, "active_session_id"),
        "boot_seq": _i(get_meta(conn, "boot_seq")) or 0,
        "last_ok_boot_id": _i(get_meta(conn, "wd_last_probe_ok_boot_id")),
        "last_ok_at": _f(get_meta(conn, "wd_last_probe_ok_at")),
        "gateway_pid": _i(get_meta(conn, "gateway_pid")),
        "gateway_host": get_meta(conn, "gateway_host") or os.environ.get("GATEWAY_HOST") or "127.0.0.1",
        "gateway_port": _i(get_meta(conn, "gateway_port")) or int(os.environ.get("GATEWAY_PORT", "8000")),
        "rollback": json.loads(rollback_raw) if rollback_raw else None,
    }


def probe_base(host: str, port: int) -> str:
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    return f"http://{probe_host}:{port}"


def probe_gateway(st: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """探测实际提供 API 的进程；返回 (是否成功, 响应/错误)。"""
    url = probe_base(st["gateway_host"], st["gateway_port"]) + "/api/health"
    timeout = st["cfg"]["wd_cfg_probe_timeout_ms"] / 1000.0
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return True, json.loads(resp.read().decode())
    except Exception as exc:  # noqa: BLE001 - 任何失败都算无响应
        return False, {"error": f"{type(exc).__name__}: {exc}"}


# --------------------------------------------------------------------------- #
# 看门狗
# --------------------------------------------------------------------------- #

class Watchdog:
    def __init__(self) -> None:
        self.store = Store()
        self._fail_log_count = 0

    # ------------------------------------------------------------------ #
    # 工具
    # ------------------------------------------------------------------ #

    @staticmethod
    def log(msg: str) -> None:
        print(f"[watchdog {now_iso()}] {msg}", flush=True)

    def beat(self) -> None:
        with self.store.tx(immediate=True) as conn:
            set_meta(conn, "wd_beat_at", repr(time.time()))
            set_meta(conn, "wd_pid", str(os.getpid()))

    def record_probe_ok(self, boot_id: int, ts: float) -> None:
        with self.store.tx(immediate=True) as conn:
            set_meta(conn, "wd_last_probe_ok_boot_id", str(boot_id))
            set_meta(conn, "wd_last_probe_ok_at", repr(ts))

    def sample_gateway_peak(self, gateway_pid: Optional[int]) -> None:
        """采样网关服务进程 RSS，维护演练期间峰值（VmHWM 取各进程历史峰值的 max）。"""
        if not gateway_pid:
            return
        _, hwm = read_rss_bytes(gateway_pid)
        if not hwm:
            return
        try:
            with self.store.tx(immediate=True) as conn:
                peak = _i(get_meta(conn, "gateway_peak_rss_bytes")) or 0
                if hwm > peak:
                    set_meta(conn, "gateway_peak_rss_bytes", str(hwm))
        except Exception:  # noqa: BLE001 - 采样失败不影响主流程
            pass

    # ------------------------------------------------------------------ #
    # 回退判定（与 confirm 先提交者胜：同一 BEGIN IMMEDIATE 事务内检查并提交）
    # ------------------------------------------------------------------ #

    def decide_rollback(self, conn, st: dict[str, Any], now: float, base: float) -> None:
        """在 immediate 事务内提交回退：一条启动日志 + 回退状态（此后接着执行）。"""
        cfg = st["cfg"]
        trial_boot = st["trial_boot_id"]
        trial_slot = st["trial_slot"]
        confirmed = st["confirmed_slot"]
        new_boot = st["boot_seq"] + 1

        # 读取实际启动的已确认区镜像（旧区），摘要写入唯一一条回退启动日志
        part = conn.execute(
            "SELECT data FROM partitions WHERE slot=?", (confirmed,)
        ).fetchone()
        if part is None:
            self.log(f"已确认区 {confirmed} 无镜像，放弃回退")
            return
        summary = fw.image_summary(bytes(part["data"]))
        timeout_ms = cfg["wd_cfg_unresponsive_timeout_ms"]
        unresponsive_ms = round((now - base) * 1000, 1)

        reason = (
            f"试启动 {trial_slot}（启动号 {trial_boot}）未确认且连续无响应 "
            f"{unresponsive_ms}ms ≥ 时限 {timeout_ms}ms，看门狗自动回退到已确认区 {confirmed}"
        )
        cur = conn.execute(
            "INSERT INTO boot_events(at, event_type, selected_slot, boot_role, reason,"
            " summary_json, boot_id) VALUES(?,?,?,?,?,?,?)",
            (
                now_iso(),
                "boot",
                confirmed,
                "rollback",
                reason,
                json.dumps(
                    {
                        **summary,
                        "boot_id": new_boot,
                        "trial_boot_id": trial_boot,
                        "trial_slot": trial_slot,
                        "decided_at": now_iso(),
                        "unresponsive_ms": unresponsive_ms,
                        "timeout_ms": timeout_ms,
                        "cold_start_delay_ms": cfg["wd_cfg_cold_start_delay_ms"],
                        "trigger": "watchdog_timeout",
                    },
                    ensure_ascii=False,
                ),
                new_boot,
            ),
        )
        event_id = cur.lastrowid

        if st["active_session_id"]:
            conn.execute(
                "UPDATE sessions SET status='rolled_back', verify_detail=?, updated_at=?"
                " WHERE id=?",
                (
                    "unconfirmed trial boot unresponsive; rolled back by watchdog",
                    now_iso(),
                    st["active_session_id"],
                ),
            )

        set_meta(conn, "boot_seq", str(new_boot))
        set_meta(conn, "boot_phase", "normal")
        set_meta(conn, "trial_slot", None)
        set_meta(conn, "trial_boot_id", None)
        set_meta(conn, "trial_started_ts", None)
        set_meta(conn, "active_session_id", None)

        rollback = {
            "trial_boot_id": trial_boot,
            "rollback_boot_id": new_boot,
            "trial_slot": trial_slot,
            "old_slot": confirmed,
            "old_gateway_pid": st["gateway_pid"],
            "event_id": event_id,
            "decided_ts": now,
            "decided_at": now_iso(),
            "unresponsive_ms": unresponsive_ms,
            "timeout_ms": timeout_ms,
            "cold_start_delay_ms": cfg["wd_cfg_cold_start_delay_ms"],
            "phase": "decided",
        }
        set_meta(conn, "wd_rollback", json.dumps(rollback))
        self.log(
            f"判定超时：试启动 {trial_slot} 启动号 {trial_boot} 连续无响应 "
            f"{unresponsive_ms}ms ≥ {timeout_ms}ms，提交回退（事件 #{event_id}，"
            f"新启动号 {new_boot}，旧区 {confirmed}）"
        )

    # ------------------------------------------------------------------ #
    # 回退执行（状态机持久化在 wd_rollback，看门狗重启后接着完成）
    # ------------------------------------------------------------------ #

    def _save_rollback(self, rb: dict[str, Any]) -> None:
        with self.store.tx(immediate=True) as conn:
            set_meta(conn, "wd_rollback", json.dumps(rb))

    def _kill_old_gateway(self, rb: dict[str, Any]) -> None:
        pid = rb.get("old_gateway_pid")
        if pid:
            try:
                os.kill(pid, signal.SIGKILL)  # SIGSTOP 挂起的进程也可被 SIGKILL
                self.log(f"已杀掉卡死的网关进程 pid={pid}")
            except ProcessLookupError:
                self.log(f"旧网关进程 pid={pid} 已不存在")
            except PermissionError as exc:
                self.log(f"无法杀掉旧网关进程 pid={pid}: {exc}")
        else:
            self.log("警告：未登记旧网关进程 pid，跳过杀进程（端口可能被占用）")
        rb["phase"] = "killed"
        rb["killed_ts"] = time.time()
        self._save_rollback(rb)

    def _adopt_if_already_started(self, rb: dict[str, Any]) -> bool:
        """看门狗在 Popen 与落库之间崩溃的缝隙：若新网关已自行注册，则认领之。"""
        with self.store.tx() as conn:
            pid = _i(get_meta(conn, "gateway_pid"))
        if pid and pid != rb.get("old_gateway_pid") and pid_alive(pid):
            rb["new_gateway_pid"] = pid
            rb["cold_started_ts"] = time.time()
            return True
        return False

    def _cold_start_old_slot(self, rb: dict[str, Any]) -> None:
        """每次回退最多冷启动旧区一次：cold_started_ts 已存在则绝不再拉起。"""
        if not rb.get("cold_started_ts") and self._adopt_if_already_started(rb):
            self.log(f"认领已启动的新网关进程 pid={rb['new_gateway_pid']}（不再冷启动）")
        if not rb.get("cold_started_ts"):
            wait_until = rb["killed_ts"] + rb["cold_start_delay_ms"] / 1000.0
            if time.time() < wait_until:
                return  # 模拟旧区冷启动延时，下个周期继续
            proc = subprocess.Popen(  # noqa: S603 - 固定命令行
                [
                    sys.executable, "-m", "uvicorn", "app.main:app",
                    "--host", rb["gateway_host"], "--port", str(rb["gateway_port"]),
                ],
                cwd=str(ROOT),
                env={**os.environ},
                stdin=subprocess.DEVNULL,
                # stdout/stderr 继承看门狗：docker logs 与演练日志里能看到新进程
                start_new_session=True,
            )
            rb["new_gateway_pid"] = proc.pid
            rb["cold_started_ts"] = time.time()
            self.log(
                f"旧区 {rb['old_slot']} 冷启动完成：新网关进程 pid={proc.pid}，"
                f"监听 {rb['gateway_host']}:{rb['gateway_port']}（原地址）"
            )
        rb["phase"] = "cold_started"
        self._save_rollback(rb)

    def _finalize_rollback(self, rb: dict[str, Any], *, ok: bool, error: Optional[str] = None) -> None:
        """收尾：把报告合并进唯一一条回退启动日志，并写 wd_last_report。"""
        with self.store.tx(immediate=True) as conn:
            peak = _i(get_meta(conn, "gateway_peak_rss_bytes")) or 0
            report = {
                "ok": ok,
                "error": error,
                "trial_boot_id": rb["trial_boot_id"],
                "rollback_boot_id": rb["rollback_boot_id"],
                "trial_slot": rb["trial_slot"],
                "old_slot": rb["old_slot"],
                "decided_at": rb["decided_at"],
                "decided_ts": rb["decided_ts"],
                "restored_at": rb.get("restored_at"),
                "restored_ts": rb.get("restored_ts"),
                "recovery_ms": rb.get("recovery_ms"),
                "unresponsive_ms": rb["unresponsive_ms"],
                "timeout_ms": rb["timeout_ms"],
                "cold_start_delay_ms": rb["cold_start_delay_ms"],
                "old_gateway_pid": rb.get("old_gateway_pid"),
                "new_gateway_pid": rb.get("new_gateway_pid"),
                "gateway_peak_rss_bytes": peak,
                "event_id": rb["event_id"],
            }
            row = conn.execute(
                "SELECT summary_json FROM boot_events WHERE id=?", (rb["event_id"],)
            ).fetchone()
            if row is not None:
                summary = json.loads(row["summary_json"])
                summary["report"] = report
                conn.execute(
                    "UPDATE boot_events SET summary_json=? WHERE id=?",
                    (json.dumps(summary, ensure_ascii=False), rb["event_id"]),
                )
            set_meta(conn, "wd_last_report", json.dumps(report, ensure_ascii=False))
            set_meta(conn, "wd_rollback", None)
        if ok:
            self.log(
                f"回退完成：判定超时 -> 恢复服务用时 {rb.get('recovery_ms')}ms，"
                f"演练期间网关服务进程峰值 {peak}B"
            )
        else:
            self.log(f"回退失败：{error}")

    def _await_restore(self, rb: dict[str, Any], st: dict[str, Any]) -> None:
        ok, _ = probe_gateway(st)
        now = time.time()
        if ok:
            rb["restored_ts"] = now
            rb["restored_at"] = now_iso()
            rb["recovery_ms"] = round((now - rb["decided_ts"]) * 1000, 1)
            rb["phase"] = "restored"
            self._finalize_rollback(rb, ok=True)
            return
        if now - rb["cold_started_ts"] > RESTORE_DEADLINE_S:
            rb["phase"] = "failed"
            self._finalize_rollback(
                rb, ok=False, error=f"冷启动后 {RESTORE_DEADLINE_S}s 内服务未恢复"
            )
            return
        self._save_rollback(rb)  # 持久化进度（崩溃后接着等）

    def execute_rollback(self, rb: dict[str, Any], st: dict[str, Any]) -> None:
        """已开始的回退接着完成；每个阶段幂等，看门狗重启后继续。"""
        rb.setdefault("gateway_host", st["gateway_host"])
        rb.setdefault("gateway_port", st["gateway_port"])
        if rb["phase"] == "decided":
            self._kill_old_gateway(rb)
        if rb["phase"] == "killed":
            self._cold_start_old_slot(rb)
        if rb["phase"] == "cold_started":
            self._await_restore(rb, st)

    # ------------------------------------------------------------------ #
    # 主循环
    # ------------------------------------------------------------------ #

    def cycle(self) -> None:
        with self.store.tx() as conn:
            st = snapshot(conn)
        self.beat()
        self.sample_gateway_peak(st["gateway_pid"])

        if not st["initialized"]:
            return

        rb = st["rollback"]
        if rb:
            self.execute_rollback(rb, st)
            return

        if st["boot_phase"] != "trial" or st["trial_boot_id"] is None:
            return  # 已确认/常规启动：看门狗不干预，进程继续服务

        ok, resp = probe_gateway(st)
        now = time.time()
        # 只认可与当前试启动启动号一致的成功探测；旧启动号的结果不计时
        if ok and resp.get("boot_id") == st["trial_boot_id"]:
            self._fail_log_count = 0
            self.record_probe_ok(st["trial_boot_id"], now)
            return

        self._fail_log_count += 1
        if self._fail_log_count == 1 or self._fail_log_count % 10 == 0:
            why = resp.get("error") if not ok else (
                f"启动号不符: 探测到 {resp.get('boot_id')}，"
                f"当前试启动 {st['trial_boot_id']}"
            )
            self.log(f"探测失败（第 {self._fail_log_count} 次）：{why}")

        # 判定是否超时：同一事务内复查状态并提交（与 confirm 先提交者胜）
        with self.store.tx(immediate=True) as conn:
            st2 = snapshot(conn)
            if st2["rollback"] is not None:
                return
            if st2["boot_phase"] != "trial" or st2["trial_boot_id"] != st["trial_boot_id"]:
                return  # 已被确认或已回退：先提交的结果生效
            base = unresponsive_base(
                st2["last_ok_boot_id"], st2["last_ok_at"],
                st2["trial_boot_id"], st2["trial_started_ts"] or now,
            )
            if now - base < st2["cfg"]["wd_cfg_unresponsive_timeout_ms"] / 1000.0:
                return
            self.decide_rollback(conn, st2, now, base)

        # 本周期直接开始执行回退
        with self.store.tx() as conn:
            rb = snapshot(conn)["rollback"]
        if rb:
            self.execute_rollback(rb, st)

    def run(self) -> None:
        self.log(f"看门狗启动 pid={os.getpid()}，DB={self.store.path}")
        interval = 0.5
        while True:
            try:
                with self.store.tx() as conn:
                    interval = max(
                        0.05, load_config(conn)["wd_cfg_probe_interval_ms"] / 1000.0
                    )
                self.cycle()
            except KeyboardInterrupt:
                raise
            except Exception:  # noqa: BLE001 - 看门狗自身不能倒
                self.log("周期异常：\n" + traceback.format_exc())
                time.sleep(0.5)
            time.sleep(interval)


def main() -> None:
    try:
        Watchdog().run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
