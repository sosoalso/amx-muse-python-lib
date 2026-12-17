"""AMX MUSE 내장 시리얼 포트용 동기식 Modbus RTU 클라이언트."""

import math
import threading
import time

from modbus.modbus_common import (
    ModbusError,
    ModbusExceptionResponse,
    ModbusProtocolError,
    _ModbusCommands,
    _QueuedModbusCommands,
    _validate_int,
)
from lib.event_manager import EventManager
from lib.utility import CommonLogger


def _crc16(data):
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
    return crc.to_bytes(2, "little")


class _ModbusRtuSession(_ModbusCommands, CommonLogger, EventManager):
    """한 포트에서 한 요청씩 처리한다. 요청은 MUSE 이벤트 콜백 밖에서 실행한다."""

    def __init__(
        self, serial, *, unit_id, baudrate,
        timeout=2.0, name=None,
    ):
        EventManager.__init__(
            self, "online", "offline", "received", "read_success",
            "write_success", "request_failed",
        )
        _validate_int("unit_id", unit_id, 1, 247)
        _validate_int("baudrate", baudrate, 1200, 115200)
        if baudrate not in (1200, 4800, 9600, 19200, 38400, 57600, 115200):
            raise ValueError("unsupported MUSE baudrate")
        if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a positive finite number")

        self.name = name or f"modbus_rtu_{unit_id}"
        self.unit_id = unit_id
        self.timeout = timeout
        self.last_error = None
        self.online = False
        self.serial = serial
        # 시작 1 + 데이터 8 + 패리티 최대 1 + 스톱 최대 2비트.
        self._char_time = 12 / baudrate
        self._frame_gap = 0.00175 if baudrate > 19200 else 3.5 * self._char_time
        self._next_send = time.monotonic() + self._frame_gap
        self._request_lock = threading.Lock()
        self._condition = threading.Condition()
        self._pending = False
        self._receive_buffer = bytearray()
        self._receive_error = None

        self.serial.receive.listen(self._on_received)

    def _request(self, function_code, payload):
        if function_code not in (1, 2, 3, 4, 5, 6, 15, 16):
            raise ValueError("RTU response framing is supported for FC01/02/03/04/05/06/0F/10")
        if len(payload) > 252:
            raise ValueError("Modbus PDU cannot exceed 253 bytes")
        request = bytes((self.unit_id, function_code)) + payload
        request += _crc16(request)

        with self._request_lock:
            error = None
            response_pdu = None
            try:
                response_pdu = self._exchange(request, function_code)
                if response_pdu[0] == (function_code | 0x80):
                    error = ModbusExceptionResponse(function_code, response_pdu[1])
            except (ModbusError, OSError, RuntimeError) as exc:
                error = exc
            was_online = self.online
            self.online = response_pdu is not None
            is_online = self.online
            self.last_error = str(error) if error is not None else None

        if is_online != was_online:
            self.emit("online" if is_online else "offline")
        if error is not None:
            self.log_warn(f"_request() : {error}")
            self.emit("request_failed", function_code, str(error))
            raise error
        self.emit("received", function_code, response_pdu)
        return response_pdu[1:]

    def _exchange(self, request, function_code):
        with self._condition:
            while (delay := self._next_send - time.monotonic()) > 0:
                self._condition.wait(delay)
            self._receive_buffer.clear()
            self._receive_error = None
            self._pending = True
            self._next_send = time.monotonic() + len(request) * self._char_time + self._frame_gap

        failed = True
        try:
            self.log_debug(f"_exchange() : send RTU data={request.hex(' ')}")
            self.serial.send(request)
            deadline = time.monotonic() + len(request) * self._char_time + self.timeout
            with self._condition:
                while True:
                    if self._receive_error is not None:
                        raise self._receive_error
                    response = self._parse_response(function_code)
                    if response is not None:
                        failed = False
                        return response
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        partial = self._receive_buffer
                        raise ModbusError(
                            f"Modbus RTU unit {self.unit_id} timed out after {self.timeout}s "
                            f"(sent={request.hex(' ')}, received {len(partial)} bytes"
                            f"{': ' + partial.hex(' ') if partial else ''})"
                        )
                    self._condition.wait(remaining)
        finally:
            with self._condition:
                self._pending = False
                self._receive_buffer.clear()
                # RTU에는 Transaction ID가 없으므로 늦은 응답을 버릴 시간을 둔다.
                recovery = self.timeout if failed else 0
                self._next_send = max(self._next_send, time.monotonic() + recovery + self._frame_gap)

    def _on_received(self, event):
        data = event.arguments.get("data", b"")
        if self.debug:
            detail = data.hex(" ") if isinstance(data, (bytes, bytearray)) else type(data).__name__
            self.log_debug(f"_on_received() : MUSE serial receive event {detail or '(empty)'}")
        if not data:
            return
        with self._condition:
            self._next_send = max(self._next_send, time.monotonic() + self._frame_gap)
            if self._pending:
                if not isinstance(data, (bytes, bytearray)):
                    self._receive_error = ModbusProtocolError("MUSE serial receive did not return raw bytes")
                elif len(self._receive_buffer) + len(data) > 256:
                    self._receive_error = ModbusProtocolError("Modbus RTU frame exceeds 256 bytes")
                else:
                    self._receive_buffer.extend(data)
            self._condition.notify_all()

    def _parse_response(self, function_code):
        data = self._receive_buffer
        if len(data) < 2:
            return None
        if data[0] != self.unit_id:
            raise ModbusProtocolError(f"RTU unit mismatch expected={self.unit_id} received={data[0]}")
        if data[1] == (function_code | 0x80):
            length = 5
        elif data[1] != function_code:
            raise ModbusProtocolError(f"RTU function mismatch expected={function_code} received={data[1]}")
        elif function_code in (1, 2, 3, 4):
            if len(data) < 3:
                return None
            length = 5 + data[2]
        else:
            length = 8
        if length > 256 or len(data) > length:
            raise ModbusProtocolError("Invalid Modbus RTU response length")
        if len(data) < length:
            return None
        if _crc16(data[:-2]) != data[-2:]:
            raise ModbusProtocolError("Invalid Modbus RTU CRC")
        self.log_debug(f"_parse_response() : received RTU data={data.hex(' ')}")
        return bytes(data[1:-2])


class ModbusRtu(_QueuedModbusCommands, _ModbusRtuSession):
    """MUSE용 비동기 RTU 클라이언트. 시리얼 포트당 하나를 사용한다.

    호출자가 8비트 시리얼 포트를 설정하고, 첫 요청 전에 수신을 활성화한다.
    baudrate는 프레임 간격 계산용이므로 실제 포트 속도와 맞춘다.
    문자 전송 시간은 8비트 포트의 최대 프레임 길이인 12비트로 계산한다.

    store_write_ack=True를 생성자에 넘기면 쓰기 확인값도 states에 저장한다.
    쓰기 호출의 readback은 쓰기 성공 뒤 같은 주소를 다시 읽을지 정한다.
    요청 결과는 Future, on_done 또는 read_success/write_success로 받는다.
    """
