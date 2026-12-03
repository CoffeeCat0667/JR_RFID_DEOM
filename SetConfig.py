#!/usr/bin/env python3
"""E310 多设备参数设定工具。

按 2026-12-03 的调优结果设置：
    Region  = EU (0x03)
    Channel = 14 (867.900 MHz)
    自动跳频 = 关闭
    发射功率 = 33 dBm
    Query   = 0x9028 (DR=64/3, M=1, TRext=1, Sel=ALL, Session=S0, Target=A, Q=5)
    Mixer/IF = 0x00 / 0x00 (固件不支持修改)
    解调阈值 = 0x0700

用法：
    python SetConfig.py --port COM11 --baud 921600
    python SetConfig.py --port COM11,COM12 --baud 921600
    python SetConfig.py --port COM11 --port COM12
    python SetConfig.py --all --baud 921600
    python SetConfig.py --port COM11 --measure 30

说明：
- 每个串口依次执行：关闭跳频 -> 设置地区 -> 设置信道 -> 设置功率 -> 设置 Query -> 设置解调参数；
- 设置后回读信道、功率、Query、解调参数并校验；
- 多设备时某个串口失败不会影响后续串口，最后输出成功/失败汇总。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import serial
import serial.tools.list_ports

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from app import protocol  # noqa: E402

REGION_EU = 0x03
CHANNEL = 14
POWER_DBM = 33.0
QUERY = 0x9028
DEMOD_MIXER = 0x00
DEMOD_IF = 0x00
DEMOD_THRESHOLD = 0x0700

CMD_REGION = 0x07
CMD_GET_CHANNEL = 0xAA
CMD_SET_CHANNEL = 0xAB
CMD_SET_HOP = 0xAD
CMD_GET_QUERY = 0x0D
CMD_SET_QUERY = 0x0E
CMD_GET_DEMOD = 0xF1
CMD_SET_DEMOD = 0xF0
CMD_GET_POWER = 0xB7
CMD_SET_POWER = 0xB6


def build_command(command: int, param: bytes = b"") -> bytes:
    return protocol.build_frame(protocol.TYPE_COMMAND, command, param)


def read_frames(ser: serial.Serial, parser: protocol.FrameParser) -> list[protocol.Frame]:
    data = ser.read(ser.in_waiting or 1)
    if not data:
        return []
    return parser.feed(data)


def wait_response(
    ser: serial.Serial,
    parser: protocol.FrameParser,
    command: int,
    timeout: float,
) -> protocol.Frame | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for frame in read_frames(ser, parser):
            if frame.frame_type != protocol.TYPE_RESPONSE:
                continue
            if frame.command == protocol.CMD_ERROR:
                error = protocol.parse_error(frame)
                # 上一条轮询的“无标签”错误，和本次设置无关
                if error is not None and error.code == 0x15:
                    continue
            if frame.command in (command, protocol.CMD_ERROR):
                return frame
    return None


def run_command(
    ser: serial.Serial,
    parser: protocol.FrameParser,
    command: int,
    param: bytes,
    timeout: float,
) -> protocol.Frame | None:
    ser.reset_input_buffer()
    ser.write(build_command(command, param))
    return wait_response(ser, parser, command, timeout)


def command_ok(frame: protocol.Frame | None, command: int) -> tuple[bool, str]:
    if frame is None:
        return False, "超时"
    if frame.command == protocol.CMD_ERROR:
        error = protocol.parse_error(frame)
        if error is None:
            return False, "错误响应"
        return False, f"{protocol.error_name(error.code)}（0x{error.code:02X}）"
    if frame.command != command or not frame.param or frame.param[0] != 0x00:
        return False, "返回失败"
    return True, ""


def get_channel(ser: serial.Serial, parser: protocol.FrameParser, timeout: float) -> int | None:
    frame = run_command(ser, parser, CMD_GET_CHANNEL, b"", timeout)
    if frame is None or frame.command != CMD_GET_CHANNEL or not frame.param:
        return None
    return frame.param[0]


def get_power(ser: serial.Serial, parser: protocol.FrameParser, timeout: float) -> float | None:
    frame = run_command(ser, parser, CMD_GET_POWER, b"", timeout)
    if frame is None or frame.command != CMD_GET_POWER or len(frame.param) < 2:
        return None
    return int.from_bytes(frame.param[:2], "big") / 100.0


def get_query(ser: serial.Serial, parser: protocol.FrameParser, timeout: float) -> int | None:
    frame = run_command(ser, parser, CMD_GET_QUERY, b"", timeout)
    if frame is None or frame.command != CMD_GET_QUERY or len(frame.param) < 2:
        return None
    return int.from_bytes(frame.param[:2], "big")


def get_demod(
    ser: serial.Serial, parser: protocol.FrameParser, timeout: float
) -> tuple[int, int, int] | None:
    frame = run_command(ser, parser, CMD_GET_DEMOD, b"", timeout)
    if frame is None or frame.command != CMD_GET_DEMOD or len(frame.param) < 4:
        return None
    return frame.param[0], frame.param[1], int.from_bytes(frame.param[2:4], "big")


def set_region(ser, parser, timeout, retries) -> tuple[bool, str]:
    last = "未知错误"
    for _ in range(retries):
        ok, message = command_ok(
            run_command(ser, parser, CMD_REGION, bytes([REGION_EU]), timeout),
            CMD_REGION,
        )
        if ok:
            return True, ""
        last = message
        time.sleep(0.1)
    return False, last


def set_hop_off(ser, parser, timeout, retries) -> tuple[bool, str]:
    last = "未知错误"
    for _ in range(retries):
        ok, message = command_ok(
            run_command(ser, parser, CMD_SET_HOP, b"\x00", timeout), CMD_SET_HOP
        )
        if ok:
            return True, ""
        last = message
        time.sleep(0.1)
    return False, last


def set_channel(ser, parser, timeout, retries) -> tuple[bool, str]:
    last = "未知错误"
    for _ in range(retries):
        ok, message = command_ok(
            run_command(ser, parser, CMD_SET_CHANNEL, bytes([CHANNEL]), timeout),
            CMD_SET_CHANNEL,
        )
        if ok and get_channel(ser, parser, timeout) == CHANNEL:
            return True, ""
        last = message or "回读不一致"
        time.sleep(0.1)
    return False, last


def set_power(ser, parser, timeout, retries) -> tuple[bool, str]:
    value = int(round(POWER_DBM * 100))
    last = "未知错误"
    for _ in range(retries):
        ok, message = command_ok(
            run_command(ser, parser, CMD_SET_POWER, value.to_bytes(2, "big"), timeout),
            CMD_SET_POWER,
        )
        actual = get_power(ser, parser, timeout)
        if ok and actual is not None and abs(actual - POWER_DBM) < 0.01:
            return True, ""
        last = message or f"回读 {actual} dBm"
        time.sleep(0.1)
    return False, last


def set_query(ser, parser, timeout, retries) -> tuple[bool, str]:
    last = "未知错误"
    for _ in range(retries):
        ok, message = command_ok(
            run_command(ser, parser, CMD_SET_QUERY, QUERY.to_bytes(2, "big"), timeout),
            CMD_SET_QUERY,
        )
        if ok and get_query(ser, parser, timeout) == QUERY:
            return True, ""
        last = message or "回读不一致"
        time.sleep(0.1)
    return False, last


def set_demod(ser, parser, timeout, retries) -> tuple[bool, str]:
    expected = (DEMOD_MIXER, DEMOD_IF, DEMOD_THRESHOLD)
    param = bytes([DEMOD_MIXER, DEMOD_IF]) + DEMOD_THRESHOLD.to_bytes(2, "big")
    last = "未知错误"
    for _ in range(retries):
        ok, message = command_ok(
            run_command(ser, parser, CMD_SET_DEMOD, param, timeout), CMD_SET_DEMOD
        )
        if ok and get_demod(ser, parser, timeout) == expected:
            return True, ""
        last = message or "回读不一致"
        time.sleep(0.1)
    return False, last


def measure(ser, parser, samples: int, timeout: float) -> dict[str, list[int]]:
    """配置后可选：轮询若干次，查看标签读取情况。"""
    rssis: dict[str, list[int]] = {}
    for _ in range(samples):
        ser.write(protocol.SINGLE_POLL_CMD)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for frame in read_frames(ser, parser):
                tag = protocol.parse_tag(frame)
                if tag is not None:
                    if tag.rssi is not None:
                        rssis.setdefault(tag.epc, []).append(tag.rssi)
                    continue
                if frame.frame_type == protocol.TYPE_RESPONSE and (
                    frame.command == protocol.CMD_SINGLE_POLL
                    or frame.command == protocol.CMD_ERROR
                ):
                    deadline = 0
                    break
        time.sleep(0.05)
    return rssis


def configure_port(port: str, baud: int, args: argparse.Namespace) -> bool:
    print(f"\n=== {port} @ {baud} ===")
    try:
        ser = serial.Serial(port, baud, timeout=0.02, write_timeout=1)
    except Exception as exc:
        print(f"打开串口失败：{exc}")
        return False

    parser = protocol.FrameParser()
    ser.reset_input_buffer()
    ser.reset_output_buffer()
    try:
        steps = [
            ("关闭自动跳频", lambda: set_hop_off(ser, parser, args.timeout, args.retries)),
            (f"设置地区 EU(0x{REGION_EU:02X})", lambda: set_region(ser, parser, args.timeout, args.retries)),
            (f"设置信道 {CHANNEL}", lambda: set_channel(ser, parser, args.timeout, args.retries)),
            (f"设置功率 {POWER_DBM:.0f} dBm", lambda: set_power(ser, parser, args.timeout, args.retries)),
            (f"设置 Query 0x{QUERY:04X}", lambda: set_query(ser, parser, args.timeout, args.retries)),
            (
                f"设置解调 {DEMOD_MIXER:02X}/{DEMOD_IF:02X}/{DEMOD_THRESHOLD:04X}",
                lambda: set_demod(ser, parser, args.timeout, args.retries),
            ),
        ]
        for name, action in steps:
            ok, message = action()
            print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"：{message}"))
            if not ok:
                return False

        channel = get_channel(ser, parser, args.timeout)
        power = get_power(ser, parser, args.timeout)
        query = get_query(ser, parser, args.timeout)
        demod = get_demod(ser, parser, args.timeout)
        print(
            f"回读：channel={channel} power={power} dBm "
            f"query=0x{query:04X} demod={demod}"
        )
        if channel != CHANNEL or power is None or abs(power - POWER_DBM) >= 0.01:
            print("FAIL  回读校验不一致")
            return False
        if query != QUERY or demod != (DEMOD_MIXER, DEMOD_IF, DEMOD_THRESHOLD):
            print("FAIL  回读校验不一致")
            return False

        if args.measure > 0:
            print(f"轮询 {args.measure} 次检查标签…")
            rssis = measure(ser, parser, args.measure, 0.25)
            if not rssis:
                print("  未读到标签（参数已设置成功）")
            else:
                for epc, values in rssis.items():
                    avg = sum(values) / len(values)
                    print(
                        f"  {epc}: n={len(values)} avg={avg:.1f} "
                        f"min={min(values)} max={max(values)}"
                    )
        print(f"OK    {port} 配置完成")
        return True
    except Exception as exc:
        print(f"FAIL  {port}：{exc}")
        return False
    finally:
        ser.close()


def default_ports() -> list[str]:
    config_path = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "JRRFID" / "config.json"
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        port = data.get("port")
        if isinstance(port, str) and port:
            return [port]
    except Exception:
        pass
    ports = [item.device for item in serial.tools.list_ports.comports()]
    if len(ports) == 1:
        return ports
    return []


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="E310 多设备参数设定（EU/ch14/33dBm/Q5）")
    parser.add_argument(
        "--port",
        action="append",
        default=[],
        help="串口，例如 COM11 或 COM11,COM12；可重复指定",
    )
    parser.add_argument("--all", action="store_true", help="配置所有检测到的串口")
    parser.add_argument("--baud", type=int, default=921600, help="波特率，默认 921600")
    parser.add_argument("--timeout", type=float, default=1.0, help="单条命令超时，默认 1.0 秒")
    parser.add_argument("--retries", type=int, default=3, help="每条设置失败重试次数，默认 3")
    parser.add_argument(
        "--measure",
        type=int,
        default=0,
        help="配置后轮询次数，用于检查标签；0 表示不测",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    ports: list[str] = []
    for item in args.port:
        for part in item.split(","):
            part = part.strip()
            if part and part not in ports:
                ports.append(part)
    if args.all:
        for item in serial.tools.list_ports.comports():
            if item.device not in ports:
                ports.append(item.device)
    if not ports:
        ports = default_ports()
    if not ports:
        print("未找到串口，请用 --port 指定，例如：--port COM11")
        for item in serial.tools.list_ports.comports():
            print(f"  {item.device} | {item.description}")
        return 2

    print(
        "目标参数：Region=EU(0x03)，Channel=14(867.900MHz)，"
        "跳频=关闭，Power=33dBm，Query=0x9028，Demod=00/00/0700"
    )
    print(f"串口列表：{', '.join(ports)}，波特率 {args.baud}")

    success = 0
    failed = 0
    for port in ports:
        if configure_port(port, args.baud, args):
            success += 1
        else:
            failed += 1

    print(f"\n汇总：成功 {success} 个，失败 {failed} 个")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
