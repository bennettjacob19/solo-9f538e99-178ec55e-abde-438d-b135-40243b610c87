#!/usr/bin/env python3
"""独立看门狗端到端演练（仅用标准库）。

自动流程：
1. 拉起真实 uvicorn 网关进程 + 独立看门狗进程（临时 SQLite）；
2. 初始化 -> 安装 -> 试启动 -> 挂起实际提供 API 的进程（SIGSTOP）：
   看门狗探测连续无响应达到时限 -> 自动回退旧区，原地址恢复 API，
   且只记一条启动日志，报告“判定超时 -> 恢复服务”用时与网关进程峰值；
3. 回退已提交后 confirm 返回 409（确认与超时回退先提交者胜）；
4. 单独重启看门狗：从最近一次成功探测继续计时；
5. 尚未探测成功：从试启动时刻计时；
6. 回退途中两次杀看门狗（冷启动延时中 / 冷启动后）：回退接着完成，
   每次回退最多冷启动旧区一次（新进程 pid 不变）；
7. 确认后挂起：已确认进程继续服务，看门狗不干预；
8. 旧启动号的确认无效，不影响后续试启动。

用法：.venv/bin/python scripts/watchdog_drill.py
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import firmware as fw  # noqa: E402

PORT = int(os.environ.get("WD_DRILL_PORT", "8792"))
BASE = f"http://127.0.0.1:{PORT}"
PAGE = fw.PAGE_SIZE
N_PAGES = 6

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(f"{name}: {detail}")


def info(msg: str) -> None:
    print(f"\n=== {msg} ===")


def call(method: str, path: str, body=None, timeout: float = 20.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode())
        except Exception:  # noqa: BLE001
            payload = {}
        return exc.code, payload


def wait_health(timeout_s: float = 40.0) -> dict:
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        try:
            code, payload = call("GET", "/api/health", timeout=2.0)
            if code == 200 and payload.get("ok"):
                return payload
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.3)
    raise RuntimeError(f"网关服务未恢复健康: {last}")


def wait_until(desc: str, predicate, timeout_s: float = 30.0, interval: float = 0.1):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise RuntimeError(f"等待超时: {desc}")


# --------------------------------------------------------------------------- #
# 进程与数据库
# --------------------------------------------------------------------------- #

def start_process(cmd: list[str], env: dict, log_path: Path):
    logf = open(log_path, "ab", buffering=0)
    proc = subprocess.Popen(cmd, cwd=str(ROOT), env=env,
                            stdout=logf, stderr=subprocess.STDOUT)
    return proc, logf


def start_gateway(env: dict, log_path: Path):
    proc, logf = start_process(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(PORT)],
        env, log_path)
    wait_health()
    return proc, logf


def start_watchdog(env: dict, log_path: Path):
    proc, logf = start_process([sys.executable, "-m", "app.watchdog"], env, log_path)
    return proc, logf


def hard_kill(proc) -> None:
    if proc and proc.poll() is None:
        proc.kill()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            pass


def db(sql: str, args=(), *, db_path: str):
    conn = sqlite3.connect(db_path, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def db_meta(key: str, *, db_path: str):
    rows = db("SELECT value FROM meta WHERE key=?", (key,), db_path=db_path)
    return rows[0]["value"] if rows else None


def db_set_meta(key: str, value, *, db_path: str) -> None:
    conn = sqlite3.connect(db_path, timeout=15)
    try:
        if value is None:
            conn.execute("DELETE FROM meta WHERE key=?", (key,))
        else:
            conn.execute(
                "INSERT INTO meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
        conn.commit()
    finally:
        conn.close()


def rollback_events(boot_id: int, *, db_path: str):
    return db(
        "SELECT * FROM boot_events WHERE boot_role='rollback' AND boot_id=?",
        (boot_id,), db_path=db_path,
    )


def rollback_state(db_path: str):
    raw = db_meta("wd_rollback", db_path=db_path)
    return json.loads(raw) if raw else None


def last_report(db_path: str):
    raw = db_meta("wd_last_report", db_path=db_path)
    return json.loads(raw) if raw else None


# --------------------------------------------------------------------------- #
# 镜像与安装辅助
# --------------------------------------------------------------------------- #

def patterned_page(idx: int, tag: str) -> bytes:
    p = bytearray(PAGE)
    header = f"{tag}-p{idx:02d}".encode().ljust(24, b"=")
    p[:24] = header
    for j in range(24, PAGE):
        p[j] = (j * 31 + idx * 17) & 0xFF
    return bytes(p)


def build_images():
    image_a = b"".join(patterned_page(i, "A1") for i in range(N_PAGES))
    image_b = b"".join(patterned_page(i, "B0") for i in range(N_PAGES))
    target = bytearray(image_a)
    target[40] ^= 0x01
    target[41] ^= 0x80
    target[2 * PAGE: 3 * PAGE] = fw.page_of(image_b, 2)
    seed = 0x12345678
    for j in range(PAGE):
        seed = (1103515245 * seed + 12345) & 0xFFFFFFFF
        target[(N_PAGES - 1) * PAGE + j] = (seed >> 16) & 0xFF
    return image_a, image_b, bytes(target)


def install_and_verify(target: bytes) -> str:
    """提交目标并传写到 verified，返回会话 id。"""
    code, plan = call("POST", "/api/installs/plan", {
        "target_image_hex": target.hex(),
        "max_transfer_bytes": 4096,
        "max_base_reads": 16,
    })
    check("plan 201", code == 201, str(plan)[:300])
    sid = plan["session"]["session_id"]
    while plan["session"]["status"] == "installing":
        code, resp = call("POST", f"/api/installs/{sid}/step", {})
        check("step 200", code == 200, str(resp)[:300])
        plan = {"session": resp["session"]}
    check("会话 verified", plan["session"]["status"] == "verified",
          plan["session"]["status"])
    return sid


def start_trial(target: bytes) -> int:
    """装到 verified 后重启进入试启动，返回试启动启动号。"""
    install_and_verify(target)
    code, rb = call("POST", "/api/boot/reboot", {})
    check("进入试启动", code == 200 and rb["role"] == "trial", str(rb)[:300])
    return rb["boot_id"]


def hang(seconds=None) -> None:
    body = {"seconds": seconds} if seconds is not None else {}
    code, resp = call("POST", "/api/admin/hang", body)
    check("hang 已调度", code == 200 and resp["scheduled"], str(resp)[:200])


def set_config(**kw) -> None:
    code, resp = call("PUT", "/api/watchdog/config", kw)
    check("看门狗配置已更新", code == 200, str(resp)[:300])


# --------------------------------------------------------------------------- #
# 主演练
# --------------------------------------------------------------------------- #

def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="gw-wd-drill-"))
    db_path = str(tmp / "wd-drill.db")
    gw_log = tmp / "gateway.log"
    wd_log = tmp / "watchdog.log"
    print(f"临时数据库: {db_path}")
    print(f"网关日志:   {gw_log}")
    print(f"看门狗日志: {wd_log}")

    env = {
        **os.environ,
        "DB_PATH": db_path,
        "GATEWAY_HOST": "127.0.0.1",
        "GATEWAY_PORT": str(PORT),
    }
    image_a, image_b, target = build_images()
    sha_a = fw.sha256_hex(image_a)

    gateway, gw_logf = start_gateway(env, gw_log)
    watchdog, wd_logf = start_watchdog(env, wd_log)
    first_gateway_pid = gateway.pid
    print(f"网关进程 pid={first_gateway_pid}，看门狗进程 pid={watchdog.pid}")

    try:
        # ------------------------------------------------------------------ #
        info("1. 初始化并设置看门狗：无响应时限 2500ms，旧区冷启动延时 700ms")
        code, resp = call("POST", "/api/admin/init", {
            "image_a_hex": image_a.hex(), "image_b_hex": image_b.hex(),
        })
        check("init 200", code == 200, str(resp)[:200])
        set_config(unresponsive_timeout_ms=2500, probe_interval_ms=200,
                   probe_timeout_ms=800, cold_start_delay_ms=700)
        code, cfg = call("GET", "/api/watchdog/config")
        check("配置读回一致",
              cfg["config"]["unresponsive_timeout_ms"] == 2500
              and cfg["config"]["cold_start_delay_ms"] == 700)

        # ------------------------------------------------------------------ #
        info("2. 试启动后挂起网关进程 -> 看门狗超时自动回退旧区")
        t1 = start_trial(target)
        code, st = call("GET", "/api/boot/state")
        check("试启动启动号已记录",
              st["trial_boot_id"] == t1 and st["boot_phase"] == "trial")
        hang()  # 一直挂起，直到看门狗回退时 SIGKILL
        time.sleep(0.6)  # 等 SIGSTOP 生效
        check("网关进程确已停止响应", gateway.poll() is None)

        health = wait_health(60.0)  # 看门狗回退后在原地址恢复 API
        check("原地址恢复 API（新进程）",
              health["pid"] != first_gateway_pid)
        check("新进程启动号为回退启动号", health["boot_id"] == t1 + 1,
              str(health["boot_id"]))
        # 等看门狗收尾（写回退报告、清回退状态）
        wait_until("T1 回退报告已落库",
                   lambda: last_report(db_path) and
                   last_report(db_path)["trial_boot_id"] == t1,
                   timeout_s=15)

        events = rollback_events(t1 + 1, db_path=db_path)
        check("每次回退只记一条启动日志", len(events) == 1,
              f"{len(events)} 条")
        ev = events[0]
        check("回退日志选择已确认旧区 A",
              ev["selected_slot"] == "A" and ev["event_type"] == "boot")
        ev_summary = json.loads(ev["summary_json"])
        check("回退日志读取了实际启动的旧区镜像",
              ev_summary["sha256"] == sha_a)
        report = ev_summary.get("report") or {}
        check("报告含判定超时->恢复服务用时",
              isinstance(report.get("recovery_ms"), (int, float)))
        check("恢复用时覆盖冷启动延时(>=650ms)",
              report["recovery_ms"] >= 650, str(report["recovery_ms"]))
        check("报告含演练期间网关进程峰值(>0)",
              report.get("gateway_peak_rss_bytes", 0) > 0)
        print(f"    回退报告: 用时 {report['recovery_ms']}ms, "
              f"峰值 {report['gateway_peak_rss_bytes']}B, "
              f"冷启动延时 {report['cold_start_delay_ms']}ms")

        code, st = call("GET", "/api/boot/state")
        check("回退后 phase=normal 且 confirmed 仍为 A",
              st["boot_phase"] == "normal" and st["confirmed_slot"] == "A")
        code, rp = call("GET", "/api/watchdog/report")
        check("报告接口与日志一致",
              rp["report"]["rollback_boot_id"] == t1 + 1
              and rp["report"]["recovery_ms"] == report["recovery_ms"])

        code, cf = call("POST", "/api/boot/confirm", {"boot_id": t1})
        check("回退已先提交：confirm 409",
              code == 409 and cf["detail"]["code"] == "NO_PENDING_TRIAL")

        # ------------------------------------------------------------------ #
        info("3. 单独重启看门狗：从最近一次成功探测继续计时")
        t2 = start_trial(target)
        wait_until("试启动 T2 有成功探测",
                   lambda: db_meta("wd_last_probe_ok_boot_id", db_path=db_path) == str(t2),
                   timeout_s=10)
        hang()
        time.sleep(1.0)  # 累计约 1s 无响应
        hard_kill(watchdog)
        wd_logf.close()
        check("看门狗已被杀掉", watchdog.poll() is not None)
        last_ok_at = float(db_meta("wd_last_probe_ok_at", db_path=db_path))
        restart_at = time.time()
        watchdog, wd_logf = start_watchdog(env, wd_log)

        wait_until("T2 回退完成",
                   lambda: last_report(db_path) and
                   last_report(db_path)["trial_boot_id"] == t2,
                   timeout_s=30)
        rep2 = last_report(db_path)
        since_last_ok = rep2["decided_ts"] - last_ok_at
        since_restart = rep2["decided_ts"] - restart_at
        check("从最近一次成功探测继续计时（≥2.4s）", since_last_ok >= 2.4,
              f"{since_last_ok:.2f}s")
        check("未从看门狗重启重新计时（重启后 <2.5s 判定）",
              since_restart < 2.5, f"{since_restart:.2f}s")
        print(f"    最近成功探测 -> 判定: {since_last_ok:.2f}s；"
              f"看门狗重启 -> 判定: {since_restart:.2f}s")
        wait_health(60.0)
        check("T2 回退只记一条启动日志",
              len(rollback_events(t2 + 1, db_path=db_path)) == 1)

        # ------------------------------------------------------------------ #
        info("4. 单独重启看门狗：尚未探测成功则从试启动时计时")
        t3 = start_trial(target)
        hang()
        time.sleep(0.8)
        hard_kill(watchdog)
        wd_logf.close()
        # 模拟“尚未探测成功”：清除成功探测记录
        db_set_meta("wd_last_probe_ok_boot_id", None, db_path=db_path)
        db_set_meta("wd_last_probe_ok_at", None, db_path=db_path)
        trial_started_ts = float(db_meta("trial_started_ts", db_path=db_path))
        watchdog, wd_logf = start_watchdog(env, wd_log)

        wait_until("T3 回退完成",
                   lambda: last_report(db_path) and
                   last_report(db_path)["trial_boot_id"] == t3,
                   timeout_s=30)
        rep3 = last_report(db_path)
        since_trial_start = rep3["decided_ts"] - trial_started_ts
        check("从试启动时刻计时（≥2.4s）", since_trial_start >= 2.4,
              f"{since_trial_start:.2f}s")
        print(f"    试启动 -> 判定: {since_trial_start:.2f}s")
        wait_health(60.0)
        check("T3 回退只记一条启动日志",
              len(rollback_events(t3 + 1, db_path=db_path)) == 1)

        # ------------------------------------------------------------------ #
        info("5. 回退途中杀看门狗：接着完成，每次回退最多冷启动旧区一次")
        set_config(cold_start_delay_ms=4000, unresponsive_timeout_ms=2000)
        t4 = start_trial(target)
        hang()
        # 等看门狗判定并杀掉旧进程（进入冷启动延时）
        wait_until("T4 回退已进入 killed 阶段",
                   lambda: (rollback_state(db_path) or {}).get("phase") == "killed",
                   timeout_s=30)
        hard_kill(watchdog)   # 第一次：冷启动延时中杀掉看门狗
        wd_logf.close()
        watchdog, wd_logf = start_watchdog(env, wd_log)
        # 等冷启动完成（新网关进程已拉起）
        rb_state = wait_until(
            "T4 已冷启动旧区",
            lambda: (rollback_state(db_path) or {}).get("phase") == "cold_started",
            timeout_s=30)
        new_pid = rollback_state(db_path)["new_gateway_pid"]
        hard_kill(watchdog)   # 第二次：冷启动后、恢复完成前杀掉看门狗
        wd_logf.close()
        watchdog, wd_logf = start_watchdog(env, wd_log)

        health = wait_health(60.0)
        check("回退接着完成且未二次冷启动（pid 不变）",
              health["pid"] == new_pid,
              f" serving={health['pid']} cold_started={new_pid}")
        check("T4 回退只记一条启动日志",
              len(rollback_events(t4 + 1, db_path=db_path)) == 1)
        rep4 = last_report(db_path)
        check("冷启动延时完整生效（恢复用时 ≥3.6s）",
              rep4["recovery_ms"] >= 3600, str(rep4["recovery_ms"]))
        print(f"    判定超时 -> 恢复服务: {rep4['recovery_ms']}ms "
              f"（含冷启动延时 4000ms，看门狗重启 2 次）")

        # ------------------------------------------------------------------ #
        info("6. 确认后挂起：已确认进程继续服务，看门狗不干预")
        set_config(cold_start_delay_ms=0, unresponsive_timeout_ms=2500)
        t5 = start_trial(target)
        code, cf = call("POST", "/api/boot/confirm", {"boot_id": t5})
        check("确认成功，confirmed_slot=B",
              code == 200 and cf["confirmed_slot"] == "B", str(cf)[:200])
        serving_pid = call("GET", "/api/health")[1]["pid"]
        n_events_before = len(db("SELECT id FROM boot_events", db_path=db_path))
        hang(seconds=2.0)  # 挂起 2 秒后自动恢复
        time.sleep(4.0)
        health = wait_health(20.0)
        check("已确认进程继续服务（同一进程恢复，未被替换）",
              health["pid"] == serving_pid)
        n_events_after = len(db("SELECT id FROM boot_events", db_path=db_path))
        check("看门狗未产生任何回退/启动日志",
              n_events_after == n_events_before,
              f"{n_events_before} -> {n_events_after}")
        check("confirmed_slot 仍为 B",
              call("GET", "/api/boot/state")[1]["confirmed_slot"] == "B")

        # ------------------------------------------------------------------ #
        info("7. 旧启动号的确认不得影响后续试启动")
        t6 = start_trial(target)
        code, cf = call("POST", "/api/boot/confirm", {"boot_id": t5})
        check("旧启动号确认 -> 409 STALE_BOOT_ID",
              code == 409 and cf["detail"]["code"] == "STALE_BOOT_ID",
              str(cf)[:200])
        code, st = call("GET", "/api/boot/state")
        check("当前试启动不受影响",
              st["boot_phase"] == "trial" and st["trial_boot_id"] == t6)
        code, cf = call("POST", "/api/boot/confirm", {"boot_id": t6})
        check("正确启动号确认成功", code == 200 and cf["confirmed_slot"] == "A")

        # ------------------------------------------------------------------ #
        info("8. 启动事件链与回退报告汇总")
        code, logs = call("GET", "/api/boot/logs?limit=30")
        for e in reversed(logs["events"]):
            sha12 = e["summary"].get("sha256", "")[:12] if e.get("summary") else ""
            print(f"  #{e['id']:>2} {e['event_type']:<7} boot={e.get('boot_id')} "
                  f"slot={e['selected_slot']} role={e['boot_role'] or '-':<9} "
                  f"sha={sha12}  {e['reason'][:60]}")
        rollbacks = [e for e in logs["events"] if e["boot_role"] == "rollback"]
        check("全程 4 次看门狗回退、各一条日志", len(rollbacks) == 4,
              f"{len(rollbacks)} 条")

    finally:
        hard_kill(watchdog)
        try:
            wd_logf.close()
        except Exception:  # noqa: BLE001
            pass
        hard_kill(gateway)
        try:
            gw_logf.close()
        except Exception:  # noqa: BLE001
            pass
        # 看门狗拉起的替代网关进程也一并清理
        try:
            pid_raw = db_meta("gateway_pid", db_path=db_path)
            if pid_raw:
                os.kill(int(pid_raw), signal.SIGKILL)
        except Exception:  # noqa: BLE001
            pass

    failed = [c for c in CHECKS if not c[1]]
    print("\n" + "=" * 72)
    if failed:
        print(f"WATCHDOG DRILL FINISHED WITH {len(failed)} FAILURE(S):")
        for name, _, detail in failed:
            print(f"  - {name}: {detail}")
        print(f"日志: {gw_log} / {wd_log}")
        return 1
    print(f"ALL WATCHDOG DRILL CHECKS PASSED ({len(CHECKS)} assertions)")
    print(f"（临时库与日志保留在 {tmp}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
