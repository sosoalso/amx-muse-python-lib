"""AMX MUSE용 의존성 없는 동기식 Modbus TCP 클라이언트."""

import atexit
import struct
import threading

from modbus.modbus_common import (
    READ_COILS,
    READ_DISCRETE_INPUTS,
    READ_HOLDING_REGISTERS,
    READ_INPUT_REGISTERS,
    WRITE_SINGLE_COIL,
    WRITE_SINGLE_REGISTER,
    WRITE_MULTIPLE_COILS,
    WRITE_MULTIPLE_REGISTERS,
    EXCEPTION_NAMES,
    ModbusError,
    ModbusExceptionResponse,
    ModbusProtocolError,
    _ModbusCommands,
    _QueuedModbusCommands,
    _validate_int,
)
from lib.event_manager import EventManager
from lib.network_manager.tcp_client import TcpClient
from lib.utility import CommonLogger

class _ModbusTcpSession(_ModbusCommands, CommonLogger, EventManager):
    """공유 TcpClient를 사용하는 동기식 Modbus TCP 프로토콜 계층.

    레지스터와 코일 주소는 0부터 시작하는 프로토콜 주소입니다. 예를 들어
    홀딩 레지스터 40001은 주소 0으로 전달합니다.

    이벤트:
        online()
        offline()
        received(function_code, response_pdu)
        read_success(function_code, address, values)
        write_success(function_code, address, values)
        request_failed(function_code, reason)
    """

    def __init__(
        self,
        host,
        port=502,
        unit_id=1,
        timeout=2.0,
        reconnect_interval=5.0,
        name=None,
    ):
        EventManager.__init__(
            self,
            "online",
            "offline",
            "received",
            "read_success",
            "write_success",
            "request_failed",
        )
        _validate_int("port", port, 1, 65535)
        _validate_int("unit_id", unit_id, 0, 255)
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            raise ValueError("timeout must be a positive number")
        if not isinstance(reconnect_interval, (int, float)) or isinstance(reconnect_interval, bool) or reconnect_interval <= 0:
            raise ValueError("reconnect_interval must be a positive number")

        self.name = name or f"modbus_{host}_{port}"
        self.host = host
        self.port = port
        self.unit_id = unit_id
        self.timeout = timeout
        self.reconnect_interval = reconnect_interval
        self.last_error = None

        self.dv = TcpClient(
            host,
            port,
            reconnect_time=reconnect_interval,
            name=f"{self.name}_tcp",
        )
        self.dv.connect_timeout = timeout
        self.dv.on("online", self._on_online)
        self.dv.on("offline", self._on_offline)
        self.dv.on("received", self._on_received)

        self._transaction_id = 0
        self._request_lock = threading.Lock()
        self._online_event = threading.Event()
        self._response_event = threading.Event()
        self._response_lock = threading.Lock()
        self._expected_transaction = None
        self._expected_function = None
        self._response_payload = None
        self._response_error = None
        self._receive_buffer = bytearray()
        self._buffer_lock = threading.Lock()
        atexit.register(self.disconnect)

    @property
    def connected(self):
        return self.dv.is_connected()

    def connect(self):
        """TcpClient의 연결 유지를 시작하고 최초 연결을 기다립니다."""
        if self.connected:
            return True
        self.dv.connect()
        if self._online_event.wait(self.timeout):
            return True
        self.last_error = f"Could not connect to {self.host}:{self.port} within {self.timeout}s"
        self.log_warn(f"connect() : {self.last_error}")
        return False

    def disconnect(self):
        """재연결을 중지하고 공유 TcpClient 연결을 닫습니다."""
        self.dv.disconnect()

    close = disconnect

    def check_connection(self):
        """현재 TcpClient 상태를 반환하고 오프라인이면 연결 유지를 다시 시작합니다."""
        if self.connected:
            return True
        self.dv.connect()
        return False

    def _request(self, function_code, payload):
        with self._request_lock:
            if not self.connected:
                self.dv.connect()
                if not self._online_event.wait(self.timeout):
                    return self._fail_request(
                        function_code,
                        ModbusError(f"Could not connect to {self.host}:{self.port} within {self.timeout}s"),
                    )

            self._transaction_id = (self._transaction_id + 1) & 0xFFFF
            transaction_id = self._transaction_id
            pdu = bytes((function_code,)) + payload
            if len(pdu) > 253:
                raise ValueError("Modbus PDU cannot exceed 253 bytes")
            request = struct.pack("!HHHB", transaction_id, 0, len(pdu) + 1, self.unit_id) + pdu

            with self._response_lock:
                self._expected_transaction = transaction_id
                self._expected_function = function_code
                self._response_payload = None
                self._response_error = None
                self._response_event.clear()

            self.log_debug(f"_request() : send transaction={transaction_id} data={request.hex(' ')}")
            self.dv.send(request)
            if not self._response_event.wait(self.timeout):
                self._clear_pending_response()
                return self._fail_request(
                    function_code,
                    ModbusError(f"Modbus response timed out after {self.timeout}s"),
                )

            with self._response_lock:
                response_payload = self._response_payload
                response_error = self._response_error
            self._clear_pending_response()
            if response_error is not None:
                return self._fail_request(
                    function_code,
                    response_error,
                )

            self.last_error = None
            return response_payload

    def _fail_request(self, function_code, error):
        self.last_error = str(error)
        self.log_warn(f"_fail_request() : {self.last_error}")
        self.emit("request_failed", function_code, self.last_error)
        raise error

    def _clear_pending_response(self):
        with self._response_lock:
            self._expected_transaction = None
            self._expected_function = None
            self._response_payload = None
            self._response_error = None

    def _on_online(self):
        with self._buffer_lock:
            self._receive_buffer.clear()
        self._online_event.set()
        self.last_error = None
        self.emit("online")

    def _on_offline(self):
        self._online_event.clear()
        with self._buffer_lock:
            self._receive_buffer.clear()
        self._set_response_error(ModbusError("TCP connection closed while waiting for response"))
        self.emit("offline")

    def _on_received(self, evt):
        data = evt.arguments.get("data", b"")
        if not data:
            return
        frames = []
        framing_error = None
        with self._buffer_lock:
            self._receive_buffer.extend(data)
            while len(self._receive_buffer) >= 7:
                length = struct.unpack("!H", self._receive_buffer[4:6])[0]
                if not 2 <= length <= 254:
                    framing_error = ModbusProtocolError(f"Invalid MBAP length {length}")
                    self._receive_buffer.clear()
                    break
                frame_length = 6 + length
                if len(self._receive_buffer) < frame_length:
                    break
                frames.append(bytes(self._receive_buffer[:frame_length]))
                del self._receive_buffer[:frame_length]

        if framing_error is not None:
            self._set_response_error(framing_error)
            return
        for frame in frames:
            self._handle_response_frame(frame)

    def _handle_response_frame(self, frame):
        transaction_id, protocol_id, length, unit_id = struct.unpack("!HHHB", frame[:7])
        response_pdu = frame[7:]
        with self._response_lock:
            expected_transaction = self._expected_transaction
            expected_function = self._expected_function
            if self._response_event.is_set():
                return

        if expected_transaction is None:
            self.log_warn(f"_handle_response_frame() : unexpected Modbus response ignored transaction={transaction_id}")
            return
        if transaction_id != expected_transaction and self._ignore_unmatched_transaction():
            self.log_debug(f"_handle_response_frame() : unmatched Modbus response ignored transaction={transaction_id}")
            return
        if protocol_id != 0:
            self._set_response_error(ModbusProtocolError(f"Invalid protocol id {protocol_id}"), expected_transaction)
            return
        if transaction_id != expected_transaction:
            self._set_response_error(
                ModbusProtocolError(f"Transaction id mismatch expected={expected_transaction} received={transaction_id}"),
                expected_transaction,
            )
            return
        if unit_id != self.unit_id:
            self._set_response_error(
                ModbusProtocolError(f"Unit id mismatch expected={self.unit_id} received={unit_id}"),
                expected_transaction,
            )
            return
        if len(response_pdu) != length - 1:
            self._set_response_error(ModbusProtocolError("Invalid Modbus response length"), expected_transaction)
            return

        response_function = response_pdu[0]
        if response_function == (expected_function | 0x80):
            if len(response_pdu) != 2:
                self._set_response_error(ModbusProtocolError("Invalid Modbus exception response length"), expected_transaction)
            else:
                self._set_response_error(ModbusExceptionResponse(expected_function, response_pdu[1]), expected_transaction)
            return
        if response_function != expected_function:
            self._set_response_error(
                ModbusProtocolError(f"Function mismatch expected=0x{expected_function:02X} received=0x{response_function:02X}"),
                expected_transaction,
            )
            return

        self.log_debug(f"_handle_response_frame() : received transaction={transaction_id} data={frame.hex(' ')}")
        self.emit("received", response_function, response_pdu)
        with self._response_lock:
            # 수신 이벤트 처리 중 타임아웃으로 다음 요청이 시작될 수 있다.
            if not self._is_pending(transaction_id):
                return
            self._response_payload = response_pdu[1:]
            self._response_event.set()

    def _ignore_unmatched_transaction(self):
        return False

    def _is_pending(self, transaction_id):
        return (
            self._expected_transaction is not None
            and (transaction_id is None or self._expected_transaction == transaction_id)
            and not self._response_event.is_set()
        )

    def _set_response_error(self, error, transaction_id=None):
        with self._response_lock:
            if not self._is_pending(transaction_id):
                return
            self._response_error = error
            self._response_event.set()


class ModbusTunnel(_QueuedModbusCommands, _ModbusTcpSession):
    """요청을 순서대로 처리하는 비동기 Modbus TCP 클라이언트.

    store_write_ack=True를 생성자에 넘기면 쓰기 확인값도 states에 저장한다.
    쓰기 호출의 readback은 쓰기 성공 뒤 같은 주소를 다시 읽을지 정한다.
    요청 결과는 Future, on_done 또는 read_success/write_success로 받는다.
    """

    def connect(self, *, on_done=None):
        return self.submit("connect", on_done=on_done)

    def _ignore_unmatched_transaction(self):
        return True

    def close(self):
        super().close()
        self.disconnect()
