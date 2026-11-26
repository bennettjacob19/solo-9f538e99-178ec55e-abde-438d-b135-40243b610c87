"""Pydantic 请求模型（响应直接返回 dict，便于在 /docs 查看完整字段）。"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


class InitRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {"pages": 8, "seed": 7},
        }
    )

    image_a_hex: Optional[str] = Field(
        default=None, description="A 区镜像（hex 或 base64: 前缀）；与 B 同时留空则生成演示镜像"
    )
    image_b_hex: Optional[str] = Field(
        default=None, description="B 区镜像，必须与 A 等长"
    )
    pages: int = Field(
        default=8, ge=1, le=16, description="未显式给镜像时，生成的演示镜像页数（1..16）"
    )
    seed: int = Field(default=7, description="演示图案随机种子")


class PlanRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "target_image_hex": "00112233...（长度必须与已初始化分区一致）",
                "max_transfer_bytes": 900,
                "max_base_reads": 2,
                "include_bodies": False,
            }
        }
    )

    target_image_hex: str = Field(description="目标完整镜像，hex；也支持 base64: 前缀")
    max_transfer_bytes: int = Field(
        ge=0, description="两项上限之一：累计传输正文字节上限"
    )
    max_base_reads: int = Field(
        ge=0, description="两项上限之二：设备读基页次数上限（每个 xor_zlib 页 1 次）"
    )
    include_bodies: bool = Field(
        default=False, description="是否在规划结果中带每页传输正文的 base64"
    )


class StepRequest(BaseModel):
    page_index: Optional[int] = Field(
        default=None,
        ge=0,
        le=15,
        description="可选：指定要写的待传页；不传则按页序写最早的待传页",
    )


class RebootRequest(BaseModel):
    note: Optional[str] = Field(default=None, description="本次模拟重启的备注")


class ConfirmRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"example": {"boot_id": 3}}
    )

    boot_id: int = Field(
        ge=1,
        description="要确认的试启动启动号（必须等于当前试启动的 boot_id；"
        "旧启动号的确认无效且不影响后续试启动）",
    )


class WatchdogConfigRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "unresponsive_timeout_ms": 5000,
                "probe_interval_ms": 500,
                "probe_timeout_ms": 1000,
                "cold_start_delay_ms": 800,
                "reset_metrics": False,
            }
        }
    )

    unresponsive_timeout_ms: Optional[int] = Field(
        default=None, ge=200, le=600000,
        description="试启动的无响应时限：未确认的试启动连续无响应达到该值即自动回退",
    )
    probe_interval_ms: Optional[int] = Field(
        default=None, ge=50, le=60000, description="看门狗探测周期"
    )
    probe_timeout_ms: Optional[int] = Field(
        default=None, ge=50, le=60000, description="单次探测 HTTP 超时"
    )
    cold_start_delay_ms: Optional[int] = Field(
        default=None, ge=0, le=600000,
        description="旧区模拟冷启动延时：回退时杀掉卡死进程后，延迟该时长再拉起旧区",
    )
    reset_metrics: bool = Field(
        default=False, description="清零演练指标（网关服务进程峰值 RSS 等）"
    )


class HangRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"example": {"seconds": None, "delay_ms": 300}}
    )

    seconds: Optional[float] = Field(
        default=None, ge=0.1, le=600,
        description="挂起时长（秒）；留空则一直挂起，直到看门狗回退杀掉进程或外部 SIGCONT",
    )
    delay_ms: int = Field(
        default=300, ge=0, le=10000,
        description="先返回本响应、再真正挂起（SIGSTOP）的延迟毫秒数",
    )
