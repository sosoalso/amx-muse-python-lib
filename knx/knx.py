"""AMX MUSE를 위한 의존성 없는 KNXnet/IP 터널링 클라이언트."""

import socket
import struct
import threading
import time

from lib.event_manager import EventManager
from lib.network_manager.udp_client import UdpClient
from lib.scheduler import Scheduler
from lib.utility import CommonLogger


def encode_bool(value):
    """Python 참/거짓 값을 KNX DPT 1의 1비트 값으로 변환한다."""
    return bytes((1 if bool(value) else 0,))


def decode_bool(value):
    """수신한 DPT 1 값의 최하위 비트를 Python bool로 변환한다."""
    if isinstance(value, int):
        return bool(value & 0x01)
    raw = bytes(value)
    if len(raw) != 1:
        raise ValueError("DPT 1 value must be one byte")
    return bool(raw[0] & 0x01)


def encode_dimming_control(increase, step_code):
    """DPT 3.007의 증감 방향 1비트와 단계 코드 3비트를 한 바이트로 묶는다."""
    if not isinstance(step_code, int) or not 0 <= step_code <= 7:
        raise ValueError("DPT 3 step_code must be an integer from 0 to 7")
    return bytes(((0x08 if increase else 0) | step_code,))


def decode_dimming_control(value):
    """DPT 3.007 값을 증감 방향과 단계 코드로 분리한다."""
    raw = value if isinstance(value, int) else bytes(value)[0]
    return {
        "increase": bool(raw & 0x08),
        "step_code": raw & 0x07,
    }


def encode_percent(value):
    """0~100% 값을 DPT 5.001의 0~255 범위로 변환한다."""
    if not isinstance(value, (int, float)) or not 0 <= value <= 100:
        raise ValueError("DPT 5.001 percent must be between 0 and 100")
    return bytes((int(value * 255 / 100 + 0.5),))


def decode_percent(value):
    """DPT 5.001의 0~255 값을 0~100%로 변환한다."""
    raw = value if isinstance(value, int) else bytes(value)[0]
    return raw * 100 / 255


def encode_u8(value):
    """0~255 정수를 DPT 5.010의 1바이트 값으로 변환한다."""
    if not isinstance(value, int) or not 0 <= value <= 255:
        raise ValueError("DPT 5.010 value must be an integer from 0 to 255")
    return bytes((value,))


def decode_u8(value):
    """DPT 5.010의 1바이트 값을 정수로 변환한다."""
    return value if isinstance(value, int) else bytes(value)[0]


def encode_temperature(value):
    """섭씨 온도를 DPT 9.001의 16비트 KNX 부동소수점으로 변환한다."""
    if not isinstance(value, (int, float)):
        raise ValueError("DPT 9.001 temperature must be a number")

    # DPT 9는 값 = 0.01 × 가수 × 2^지수 형식을 사용한다.
    mantissa = round(value * 100)
    exponent = 0
    while mantissa < -2048 or mantissa > 2047:
        mantissa = round(mantissa / 2)
        exponent += 1
        if exponent > 15:
            raise ValueError("DPT 9.001 temperature is out of range")

    sign = 1 if mantissa < 0 else 0
    raw = (sign << 15) | (exponent << 11) | (mantissa & 0x07FF)
    return raw.to_bytes(2, "big")


def decode_temperature(value):
    """DPT 9.001의 16비트 KNX 부동소수점을 섭씨 온도로 복원한다."""
    raw_bytes = bytes(value)
    if len(raw_bytes) != 2:
        raise ValueError("DPT 9.001 value must be two bytes")
    raw = int.from_bytes(raw_bytes, "big")
    exponent = (raw >> 11) & 0x0F
    mantissa = raw & 0x07FF
    if raw & 0x8000:
        mantissa -= 0x0800
    return 0.01 * mantissa * (2**exponent)


# KNXnet/IP 공통 헤더에서 사용하는 프로토콜 버전과 서비스 타입.
KNXNETIP_VERSION = 0x10
CONNECT_REQUEST = 0x0205
CONNECT_RESPONSE = 0x0206
CONNECTIONSTATE_REQUEST = 0x0207
CONNECTIONSTATE_RESPONSE = 0x0208
DISCONNECT_REQUEST = 0x0209
DISCONNECT_RESPONSE = 0x020A
TUNNELLING_REQUEST = 0x0420
TUNNELLING_ACK = 0x0421

# TUNNELLING_ACK에 넣는 처리 결과 코드.
STATUS_OK = 0x00
STATUS_CONNECTION_ID = 0x21


class KnxProtocolError(Exception):
    """형식이 잘못됐거나 현재 세션과 맞지 않는 KNXnet/IP 패킷 오류."""

    pass


def encode_group_address(address):
    """3단계 그룹 주소 main/middle/sub를 KNX의 16비트 주소로 변환한다."""
    try:
        main, middle, sub = (int(part) for part in address.split("/"))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("Group address must have the form main/middle/sub") from exc
    if not 0 <= main <= 31 or not 0 <= middle <= 7 or not 0 <= sub <= 255:
        raise ValueError("Group address is out of range")
    return (main << 11) | (middle << 8) | sub


def decode_group_address(address):
    """KNX의 16비트 그룹 주소를 main/middle/sub 문자열로 복원한다."""
    return f"{(address >> 11) & 0x1F}/{(address >> 8) & 0x07}/{address & 0xFF}"


def _header(service_type, body):
    """서비스 본문 앞에 6바이트 KNXnet/IP 공통 헤더를 붙인다."""
    return struct.pack("!BBHH", 6, KNXNETIP_VERSION, service_type, 6 + len(body)) + body


def _hpai(ip_address, port):
    """게이트웨이가 응답할 IPv4/UDP 주소를 HPAI 8바이트 형식으로 만든다."""
    return struct.pack("!BB4sH", 8, 1, socket.inet_aton(ip_address), port)


def _parse_frame(data):
    """KNXnet/IP 공통 헤더를 검증하고 서비스 타입과 본문을 분리한다."""
    if len(data) < 6:
        raise KnxProtocolError("KNXnet/IP frame is shorter than its header")
    header_length, version, service_type, total_length = struct.unpack("!BBHH", data[:6])
    if header_length != 6 or version != KNXNETIP_VERSION:
        raise KnxProtocolError("Unsupported KNXnet/IP header")
    if total_length != len(data):
        raise KnxProtocolError("Invalid KNXnet/IP frame length")
    return service_type, data[6:]


class KnxTunnel(CommonLogger, EventManager):
    """공유 UdpClient를 사용하는 간단한 동기식 KNXnet/IP UDP 터널.

    Events:
        online()
        offline()
        write_success(group_address, value)
        write_failed(group_address, value, reason)
        feedback(group_address, value)
        received(service_type, raw_data)
    """

    # 상태 조회

    def __init__(
        self,
        gateway_ip,
        gateway_port=3671,
        local_ip="0.0.0.0",
        local_port=None,
        route_back=True,
        timeout=1.5,
        retries=1,
        heartbeat_interval=60,
        reconnect_interval=5,
        name=None,
    ):
        """게이트웨이 주소, 재시도 정책, 스케줄러와 UDP 수신 경로를 준비한다."""
        # 외부 코드는 아래 이벤트만 구독하면 연결과 데이터 상태를 받을 수 있다.
        EventManager.__init__(
            self,
            "online",
            "offline",
            "write_success",
            "write_failed",
            "feedback",
            "received",
        )
        self.name = name or f"knx_{gateway_ip}"
        self.gateway_ip = socket.gethostbyname(gateway_ip)
        self.gateway_port = gateway_port
        self.local_ip = local_ip
        self.route_back = route_back
        self.timeout = timeout
        self.retries = retries
        self.heartbeat_interval = heartbeat_interval
        self.reconnect_interval = reconnect_interval
        self.last_error = None

        # KNX 터널 유지용 하트비트와 실패 후 재접속은 공용 Scheduler가 실행한다.
        self.scheduler = Scheduler(name=f"{self.name}_scheduler")
        self._heartbeat_schedule = None
        self._reconnect_schedule = None
        self._reconnect_enabled = False

        # UDP 연결 자체의 자동 재접속은 끄고 KNX 세션 단위로 직접 재접속한다.
        self.dv = UdpClient(
            self.gateway_ip,
            gateway_port,
            reconnect_time=0,
            bound_port=local_port,
            name=f"{self.name}_udp",
        )
        self.dv.on("received", self._on_received)

        # CONNECT_RESPONSE를 받기 전에는 유효한 KNX 터널 채널이 없다.
        self._channel_id = None
        # 송신과 수신은 서로 독립된 8비트 시퀀스를 사용한다.
        self._sequence = 0
        self._incoming_sequence = 0
        # 최근 그룹 값을 주소별로 보관하고, 읽기 요청별 응답 대기 이벤트를 관리한다.
        self._values = {}
        self._values_lock = threading.Lock()
        self._read_events = {}
        self._read_events_lock = threading.Lock()
        self._last_activity = 0.0
        # 연결, 읽기, 쓰기를 한 번에 하나씩 수행해 응답 대상을 혼동하지 않게 한다.
        self._operation_lock = threading.Lock()
        self._response_lock = threading.Lock()
        self._response_event = threading.Event()
        self._expected_service = None
        self._expected_sequence = None
        self._response = None

    @property
    def connected(self):
        """UDP 소켓과 KNX 채널 ID가 모두 준비됐을 때만 연결 상태로 본다."""
        return self.dv.is_connected() and self._channel_id is not None

    def get_value(self, group_address, default=None):
        """마지막으로 수신한 특정 그룹 주소의 원시 값을 반환한다."""
        with self._values_lock:
            return self._values.get(group_address, default)

    def get_values(self):
        """호출자가 내부 저장소를 바꾸지 못하도록 최신값 사본을 반환한다."""
        with self._values_lock:
            return dict(self._values)

    # 연결과 공개 API

    def connect(self):
        """KNX 터널 연결을 시도하고 하트비트 및 실패 시 재접속을 활성화한다."""
        self._reconnect_enabled = True
        with self._operation_lock:
            connected = self._connect_locked()
        self._start_heartbeat()
        if connected:
            self._stop_reconnect()
        else:
            self._schedule_reconnect()
        return connected

    def disconnect(self):
        """자동 재접속을 중지하고 게이트웨이에 정상적인 터널 해제를 요청한다."""
        self._reconnect_enabled = False
        self._stop_heartbeat()
        self._stop_reconnect()
        with self._operation_lock:
            if self.connected:
                self._send_disconnect_locked(wait_for_response=True)
            self._set_offline()
            self.dv.disconnect()

    def check_connection(self):
        """CONNECTIONSTATE 요청을 보내 현재 채널이 살아 있는지 확인한다."""
        with self._operation_lock:
            return self._ensure_connected_locked(force_check=True)

    def write_bool(self, group_address, value):
        """DPT 1 Boolean 값을 GroupValueWrite로 전송한다."""
        return self._write(group_address, bool(value), encode_bool(value), True)

    def write_dimming(self, group_address, increase, step_code=3):
        """DPT 3.007 상대 디밍 방향과 단계를 GroupValueWrite로 전송한다."""
        payload = encode_dimming_control(increase, step_code)
        return self._write(group_address, payload[0], payload, True)

    def write_percent(self, group_address, value):
        """DPT 5.001 퍼센트 값을 GroupValueWrite로 전송한다."""
        return self._write(group_address, value, encode_percent(value), False)

    def write_u8(self, group_address, value):
        """DPT 5.010의 0~255 값을 GroupValueWrite로 전송한다."""
        return self._write(group_address, value, encode_u8(value), False)

    def write_temperature(self, group_address, value):
        """DPT 9.001 온도 값을 GroupValueWrite로 전송한다."""
        return self._write(group_address, value, encode_temperature(value), False)

    def read_value(self, group_address, timeout=None):
        """GroupValueRead의 ACK와 뒤이어 오는 GroupValueResponse를 차례로 기다린다."""
        raw_address = encode_group_address(group_address)
        response_timeout = self.timeout if timeout is None else timeout
        if not isinstance(response_timeout, (int, float)) or response_timeout <= 0:
            raise ValueError("timeout must be a positive number")

        with self._operation_lock:
            if not self._ensure_connected_locked():
                return None

            # ACK는 게이트웨이 접수 확인일 뿐 값이 아니다. 실제 값 응답을 별도로 기다린다.
            event = threading.Event()
            with self._read_events_lock:
                self._read_events[group_address] = event

            try:
                sequence = self._sequence
                frame = self._tunnelling_read(raw_address, sequence)
                # 같은 시퀀스의 패킷을 재사용해야 게이트웨이가 재전송으로 인식한다.
                for attempt in range(self.retries + 1):
                    response = self._request(frame, TUNNELLING_ACK, sequence)
                    if response is not None:
                        try:
                            self._validate_tunnelling_ack(response[0], sequence)
                        except KnxProtocolError as exc:
                            self.last_error = str(exc)
                        else:
                            self._sequence = (sequence + 1) & 0xFF
                            self._last_activity = time.monotonic()
                            break
                    self.log_warn(f"read_value() : read attempt {attempt + 1} failed error={self.last_error}")
                else:
                    # 규격상 동일 시퀀스로 한 번 재전송한 뒤 연결 해제를 알린다.
                    self._send_disconnect_locked(wait_for_response=False)
                    self._set_offline()
                    return None

                # TUNNELLING_ACK 이후 장치의 GroupValueResponse가 들어올 때까지 기다린다.
                if not event.wait(response_timeout):
                    self.last_error = f"GroupValueResponse timed out address={group_address}"
                    self.log_warn(f"read_value() : {self.last_error}")
                    return None

                self.last_error = None
                return self.get_value(group_address)
            finally:
                with self._read_events_lock:
                    if self._read_events.get(group_address) is event:
                        del self._read_events[group_address]

    def read_percent(self, group_address, timeout=None):
        """그룹 주소를 읽고 원시 1바이트를 DPT 5.001 퍼센트로 변환한다."""
        value = self.read_value(group_address, timeout)
        return None if value is None else decode_percent(value)

    def read_u8(self, group_address, timeout=None):
        """그룹 주소를 읽고 원시 1바이트를 DPT 5.010 정수로 변환한다."""
        value = self.read_value(group_address, timeout)
        return None if value is None else decode_u8(value)

    def read_temperature(self, group_address, timeout=None):
        """그룹 주소를 읽고 원시 2바이트를 DPT 9.001 온도로 변환한다."""
        value = self.read_value(group_address, timeout)
        return None if value is None else decode_temperature(value)

    # 연결 상태 관리

    def _connect_locked(self):
        """UDP 소켓을 열고 CONNECT 요청으로 새 KNX 터널 채널을 만든다."""
        if self.connected:
            return True
        self._channel_id = None
        self.dv.port = self.gateway_port
        self.dv.connect()
        if not self.dv.is_connected():
            return self._fail("UDP socket could not be opened")

        # Control/Data Endpoint 두 곳 모두 동일한 UDP 수신 주소를 알린다.
        endpoint = self._endpoint()
        # B B B B 각각 1byte unsigned char (0~255 범위) 4개를 의미
        # !: 네트워크 바이트 오더 (빅 엔디안, Big-endian)를 의미
        # BBBB: 각각 1바이트 크기의 부호 없는 정수(Unsigned Char, 0~255 범위) 4개를 연속으로 패킹하겠다는 포맷 문자열
        cri = struct.pack("!BBBB", 4, 4, 2, 0)  # b'\x04\x04\x02\x00' 바이트 객체(bytes)
        # CRI의 0x04는 터널 연결, 0x02는 KNX Data Link Layer를 뜻한다.
        response = self._request(
            _header(CONNECT_REQUEST, endpoint + endpoint + cri),
            CONNECT_RESPONSE,
        )
        if response is None:
            self.dv.disconnect()
            return False

        body, address = response
        if len(body) < 2:
            self.dv.disconnect()
            return self._fail("CONNECT_RESPONSE is too short")
        channel_id, status = body[:2]
        if status != 0:
            self.dv.disconnect()
            return self._fail(f"CONNECT_RESPONSE status=0x{status:02X}")

        # 이후 모든 TUNNELLING 패킷은 게이트웨이가 발급한 채널 ID를 사용한다.
        self._channel_id = channel_id
        self._sequence = 0
        # 새 통신 채널의 양쪽 시퀀스는 각각 0부터 시작한다.
        self._incoming_sequence = 0
        self.dv.port = self._response_port(body, address)
        self._last_activity = time.monotonic()
        self.last_error = None
        self._stop_reconnect()
        self.log_info(f"_connect_locked() : tunnel connected channel={channel_id} port={self.dv.port}")
        self.emit("online")
        return True

    def _ensure_connected_locked(self, force_check=False):
        """필요하면 연결하거나 현재 채널을 검사하며 호출 중에는 operation lock이 필요하다."""
        if not self.connected:
            return self._connect_locked()
        # 최근 통신이 있었다면 일반 읽기/쓰기 전에 불필요한 상태 확인을 생략한다.
        if not force_check and time.monotonic() - self._last_activity < 50:
            return True

        # 하트비트는 TUNNELLING_ACK가 아니라 CONNECTIONSTATE_RESPONSE를 기다린다.
        body = struct.pack("!BB", self._channel_id, 0) + self._endpoint()
        response = self._request(_header(CONNECTIONSTATE_REQUEST, body), CONNECTIONSTATE_RESPONSE)
        if response is not None:
            state = response[0]
            if len(state) >= 2 and state[0] == self._channel_id and state[1] == 0:
                self._last_activity = time.monotonic()
                return True

        # 상태 응답이 없거나 채널 오류이면 기존 채널을 버리고 즉시 새로 연결한다.
        self._set_offline()
        return self._connect_locked()

    def _start_heartbeat(self):
        """UDP만으로는 세션 상태를 알 수 없으므로 주기적인 채널 검사를 등록한다."""
        if self._heartbeat_schedule is None:
            self._heartbeat_schedule = self.scheduler.set_interval(
                self.heartbeat_interval,
                self.check_connection,
            )

    def _stop_heartbeat(self):
        """프로그램 종료나 명시적 연결 해제 시 하트비트 실행을 취소한다."""
        if self._heartbeat_schedule is not None:
            self.scheduler.cancel(self._heartbeat_schedule)
            self._heartbeat_schedule = None

    def _schedule_reconnect(self):
        """연결 실패 후 중복 예약 없이 한 번의 재접속 작업을 등록한다."""
        if not self._reconnect_enabled or self._reconnect_schedule is not None:
            return
        self._reconnect_schedule = self.scheduler.set_timeout(
            self.reconnect_interval,
            self._reconnect,
        )

    def _stop_reconnect(self):
        """연결 성공 또는 명시적 종료 시 남아 있는 재접속 예약을 취소한다."""
        if self._reconnect_schedule is not None:
            self.scheduler.cancel(self._reconnect_schedule)
            self._reconnect_schedule = None

    def _reconnect(self):
        """예약 상태를 비운 뒤 사용자가 연결을 허용한 동안만 다시 연결한다."""
        self._reconnect_schedule = None
        if self._reconnect_enabled:
            self.connect()

    def _set_offline(self):
        """현재 KNX 채널 상태를 폐기하고 offline 이벤트 및 재접속을 준비한다."""
        was_connected = self._channel_id is not None
        self._channel_id = None
        self._incoming_sequence = 0
        # CONNECT_RESPONSE에서 바뀌었을 수 있는 목적지 포트를 기본 3671로 되돌린다.
        self.dv.port = self.gateway_port
        if was_connected:
            self.log_info("_set_offline() : tunnel disconnected")
            self.emit("offline")
            self._schedule_reconnect()

    # 요청과 응답

    def _request(self, frame, expected_service, sequence=None) -> tuple[bytes, tuple[str, int]] | None:
        """하나의 패킷을 보내고 지정한 서비스 타입과 시퀀스의 응답을 동기식으로 기다린다."""
        # 수신 스레드가 어떤 응답으로 대기 중인 호출을 깨워야 하는지 먼저 기록한다.
        with self._response_lock:
            self._expected_service = expected_service
            self._expected_sequence = sequence
            self._response = None
            self._response_event.clear()

        self.log_debug(f"_request() : send service=0x{struct.unpack('!H', frame[2:4])[0]:04X} data={frame.hex(' ')}")
        self.dv.send(frame)
        # UDP 수신 스레드의 _on_received()가 Event를 set할 때까지 기다린다.
        if not self._response_event.wait(self.timeout):
            self.last_error = "KNX gateway did not respond in time"
            self.log_warn(f"_request() : {self.last_error}")
            self._clear_pending_response()
            return None

        with self._response_lock:
            response = self._response
        self._clear_pending_response()
        return response

    def _clear_pending_response(self):
        """완료되거나 만료된 요청의 응답 대기 조건을 제거한다."""
        with self._response_lock:
            self._expected_service = None
            self._expected_sequence = None
            self._response = None

    def _on_received(self, evt):
        """UDP 수신 데이터를 KNXnet/IP 패킷으로 분류해 텔레그램 처리와 응답 전달을 수행한다."""
        data = evt.arguments.get("data", b"")
        address = evt.arguments.get("address", (self.gateway_ip, self.dv.port))
        # 같은 UDP 포트로 들어온 다른 장비의 패킷은 현재 세션 응답으로 취급하지 않는다.
        if address[0] != self.gateway_ip:
            return
        try:
            service_type, body = _parse_frame(data)
        except KnxProtocolError as exc:
            self.log_warn(f"_on_received() : invalid packet ignored exc={exc}")
            return

        self.log_debug(f"_on_received() : received service=0x{service_type:04X} data={data.hex(' ')}")
        self.emit("received", service_type, data)
        # 게이트웨이가 먼저 보낸 버스 피드백은 즉시 ACK하고 별도로 해석한다.
        if service_type == TUNNELLING_REQUEST:
            self._handle_incoming_tunnelling(body)

        # CONNECT_RESPONSE, TUNNELLING_ACK 같은 현재 동기 요청의 응답을 전달한다.
        with self._response_lock:
            if service_type != self._expected_service:
                return
            if self._expected_sequence is not None:
                if len(body) < 3 or body[2] != self._expected_sequence:
                    return
            self._response = (body, address)
            self._response_event.set()

    # 수신 텔레그램 처리

    def _handle_incoming_tunnelling(self, body):
        """게이트웨이가 보낸 터널링 패킷의 채널과 시퀀스를 검증하고 ACK한다."""
        if len(body) < 4 or body[0] != 4:
            return

        channel_id, sequence = body[1], body[2]
        # 다른 터널의 패킷에는 연결 ID 오류를 응답하고 내용을 처리하지 않는다.
        if channel_id != self._channel_id:
            self._send_tunnelling_ack(channel_id, sequence, STATUS_CONNECTION_ID)
            self.log_warn(f"_handle_incoming_tunnelling() : incoming telegram ignored channel={channel_id} expected={self._channel_id}")
            return

        duplicate = (self._incoming_sequence - 1) & 0xFF
        # 직전 패킷은 우리 ACK가 유실되어 재전송된 것이므로 ACK만 다시 보낸다.
        if sequence == duplicate:
            self._send_tunnelling_ack(channel_id, sequence, STATUS_OK)
            self.log_debug(f"_handle_incoming_tunnelling() : duplicate incoming telegram ignored sequence={sequence}")
            return
        # 규격상 예상값과 직전값이 아닌 시퀀스는 ACK 없이 폐기한다.
        # 오류 ACK를 보내면 상대가 이를 정상 확인으로 오해하거나 세션을 종료할 수 있다.
        if sequence != self._incoming_sequence:
            self.log_warn(f"_handle_incoming_tunnelling() : incoming telegram ignored sequence={sequence} " f"expected={self._incoming_sequence}")
            return

        # ACK를 먼저 보내 게이트웨이의 불필요한 재전송을 막은 뒤 내용을 처리한다.
        self._send_tunnelling_ack(channel_id, sequence, STATUS_OK)
        self._incoming_sequence = (sequence + 1) & 0xFF
        self._emit_feedback(body[4:])

    def _send_tunnelling_ack(self, channel_id, sequence, status):
        """수신 TUNNELLING_REQUEST에 대한 4바이트 확인 응답을 보낸다."""
        body = struct.pack("!BBBB", 4, channel_id, sequence, status)
        self.dv.send(_header(TUNNELLING_ACK, body))

    def _emit_feedback(self, cemi):
        """cEMI에서 그룹 주소와 GroupValueResponse/Write 값을 추출해 저장하고 알린다."""
        try:
            # cEMI의 추가 정보 영역은 길이가 가변이므로 실제 프레임 시작점을 계산한다.
            add_info_length = cemi[1]
            offset = 2 + add_info_length
            control_2 = cemi[offset + 1]
            # Control Field 2의 최상위 비트가 1이어야 목적지가 그룹 주소다.
            if not control_2 & 0x80:
                return
            destination = struct.unpack("!H", cemi[offset + 4 : offset + 6])[0]
            npdu_length = cemi[offset + 6]
            apdu = cemi[offset + 7 : offset + 8 + npdu_length]
            apci = ((apdu[0] & 0x03) << 8) | (apdu[1] & 0xC0)
            # 현재 저장 대상으로 사용하는 명령은 Response와 Write뿐이다.
            if apci not in (0x40, 0x80):
                return
            address = decode_group_address(destination)
            # 6비트 이하 값은 APDU 두 번째 바이트 안에, 큰 값은 뒤쪽 바이트에 들어 있다.
            value = apdu[1] & 0x3F if npdu_length == 1 else bytes(apdu[2:])
            with self._values_lock:
                self._values[address] = value
            # 명시적인 읽기 응답이면 해당 주소를 기다리는 read_value()를 깨운다.
            if apci == 0x40:
                with self._read_events_lock:
                    read_event = self._read_events.get(address)
                if read_event is not None:
                    read_event.set()
            self.emit("feedback", address, value)
        except (IndexError, struct.error):
            self.log_warn("_emit_feedback() : invalid cEMI feedback ignored")

    # 송신 텔레그램 생성

    def _write(self, group_address, value, payload, bit_value):
        """DPT payload를 터널링 Write로 보내고 게이트웨이 ACK까지 검증한다."""
        raw_address = encode_group_address(group_address)
        with self._operation_lock:
            if not self._ensure_connected_locked():
                self.emit("write_failed", group_address, value, self.last_error)
                return False

            sequence = self._sequence
            frame = self._tunnelling_write(raw_address, payload, bit_value, sequence)
            # ACK가 없으면 동일 시퀀스와 동일 프레임으로 재전송한다.
            for attempt in range(self.retries + 1):
                response = self._request(frame, TUNNELLING_ACK, sequence)
                if response is not None:
                    try:
                        self._validate_tunnelling_ack(response[0], sequence)
                    except KnxProtocolError as exc:
                        self.last_error = str(exc)
                    else:
                        # 성공한 패킷만 다음 송신 시퀀스로 진행하며 255 다음은 0이다.
                        self._sequence = (sequence + 1) & 0xFF
                        self._last_activity = time.monotonic()
                        self.last_error = None
                        self.log_info(f"_write() : write acknowledged address={group_address} value={value}")
                        self.emit("write_success", group_address, value)
                        return True
                self.log_warn(f"_write() : write attempt {attempt + 1} failed error={self.last_error}")

            # 모든 재시도가 실패하면 현재 채널을 신뢰할 수 없으므로 offline 처리한다.
            # 규격에 따라 상대의 Control Endpoint로 연결 해제 요청을 먼저 보낸다.
            self._send_disconnect_locked(wait_for_response=False)
            self._set_offline()
            self.emit("write_failed", group_address, value, self.last_error)
            return False

    def _tunnelling_write(self, raw_address, payload, bit_value, sequence):
        """GroupValueWrite APDU를 cEMI와 TUNNELLING_REQUEST 안에 차례로 포장한다."""
        if bit_value:
            # Boolean/상대 디밍처럼 6비트 이하 값은 APCI 하위 비트에 함께 넣는다.
            npdu_length = 1
            apdu = bytes((0, 0x80 | payload[0]))
        else:
            # 퍼센트/온도처럼 큰 값은 GroupValueWrite APCI 뒤에 payload로 붙인다.
            npdu_length = 1 + len(payload)
            apdu = bytes((0, 0x80)) + payload
        cemi = (
            struct.pack(
                "!BBBBHHB",
                0x11,  # L_Data.req: KNX 버스로 전송 요청
                0,  # 추가 정보 길이
                0xBC,  # 표준 프레임, 일반 우선순위
                0xE0,  # 그룹 주소와 기본 hop count
                0,  # 출발지 주소는 IP 게이트웨이가 처리
                raw_address,  # 목적지 그룹 주소
                npdu_length,  # APDU 길이에서 1을 뺀 값
            )
            + apdu
        )
        connection_header = struct.pack("!BBBB", 4, self._channel_id, sequence, 0)
        return _header(TUNNELLING_REQUEST, connection_header + cemi)

    def _tunnelling_read(self, raw_address, sequence):
        """값이 없는 GroupValueRead APDU를 cEMI와 TUNNELLING_REQUEST로 포장한다."""
        cemi = struct.pack(
            "!BBBBHHB",
            0x11,  # L_Data.req
            0,  # 추가 정보 길이
            0xBC,  # 표준 프레임, 일반 우선순위
            0xE0,  # 그룹 주소와 기본 hop count
            0,  # 출발지 주소
            raw_address,  # 읽을 그룹 주소
            1,  # GroupValueRead APDU 2바이트 - 1
        ) + bytes((0, 0))
        connection_header = struct.pack("!BBBB", 4, self._channel_id, sequence, 0)
        return _header(TUNNELLING_REQUEST, connection_header + cemi)

    # 패킷과 오류 보조 함수

    def _send_disconnect_locked(self, wait_for_response):
        """현재 채널의 DISCONNECT_REQUEST를 게이트웨이 Control Endpoint로 보낸다."""
        if self._channel_id is None:
            return

        body = struct.pack("!BB", self._channel_id, 0) + self._endpoint()
        frame = _header(DISCONNECT_REQUEST, body)
        data_port = self.dv.port
        # CONNECT_RESPONSE의 Data Endpoint가 3671과 다를 수 있으므로 Control Endpoint로 보낸다.
        self.dv.port = self.gateway_port
        try:
            if wait_for_response:
                self._request(frame, DISCONNECT_RESPONSE)
            else:
                # 터널링 ACK 실패 뒤에는 종료 응답까지 기다리지 않고 재접속 절차로 넘어간다.
                self.dv.send(frame)
        finally:
            self.dv.port = data_port

    def _endpoint(self):
        """CONNECT/STATE/DISCONNECT 요청에 넣을 클라이언트 응답 주소를 만든다."""
        if self.route_back:
            # NAT-aware 방식: 실제 UDP 발신 주소로 돌려보내도록 빈 HPAI를 사용한다.
            return _hpai("0.0.0.0", 0)
        # 일반 LAN 방식: 게이트웨이가 접근할 MUSE IP와 실제 바인드 포트를 명시한다.
        port = self.dv.bind_port or 0
        return _hpai(self.local_ip, port)

    def _response_port(self, body, address):
        """CONNECT_RESPONSE가 지정한 데이터 포트를 우선하고 없으면 UDP 발신 포트를 사용한다."""
        if len(body) >= 10 and body[2] == 8 and body[3] == 1:
            port = struct.unpack("!H", body[8:10])[0]
            if port:
                return port
        return address[1]

    def _validate_tunnelling_ack(self, body, sequence):
        """ACK가 현재 채널과 보낸 시퀀스에 대응하며 성공 상태인지 검증한다."""
        if len(body) < 4 or body[0] != 4:
            raise KnxProtocolError("TUNNELLING_ACK is too short")
        if body[1] != self._channel_id or body[2] != sequence:
            raise KnxProtocolError("TUNNELLING_ACK does not match the request")
        if body[3] != 0:
            raise KnxProtocolError(f"TUNNELLING_ACK status=0x{body[3]:02X}")

    def _fail(self, reason):
        """호출자에게 False를 반환하기 전에 마지막 오류와 로그를 남긴다."""
        self.last_error = reason
        self.log_error(f"_fail() : {reason}")
        return False
