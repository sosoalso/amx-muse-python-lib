# 마지막 수정일 : 20261004
"""보낼 때마다 주소를 지정하는 1회성 TCP 전송 모듈 (NetLinx lib_socket_one_shot 대응).

send(ip, port, msg) 할 때마다 백그라운드 스레드에서 연결 -> 전송 -> 응답 수집 -> 종료한다.
서버가 연결을 닫거나 timeout 이 지나면, 그때까지 모은 응답을 "received" 이벤트로 한 번에 전달한다.
대상 장비가 정해져 있고 연결을 유지해야 하면 TcpClient 를 쓴다.
"""

import socket
import time
from typing import Tuple

from lib.event_manager import EventManager
from lib.network_manager.common import (
    DEFAULT_BUFFER_SIZE,
    DEFAULT_TCP_ONE_SHOT_TIMEOUT,
    ReceiveListener,
    close_socket,
    make_received_event,
    to_bytes,
)
from lib.utility import CommonLogger, start_thread


class TcpOneShot(CommonLogger, EventManager):
    """1회성 TCP 전송기. 인스턴스 하나로 여러 장비에 보낼 수 있다.

    이벤트 (대상이 여러 개일 수 있으므로 TcpServer 처럼 address 를 함께 전달):
        "connected"/"online"     : 연결 성공 시 (address=(ip, port))
        "disconnected"/"offline" : 연결 종료 시 (address=(ip, port))
        "received"               : 종료 시점까지 모은 응답 전체
                                   (evt.arguments.get("data", b""), evt.arguments["address"])

    사용 흐름:
        one_shot = TcpOneShot()
        one_shot.receive.listen(handler)   # 또는 one_shot.on("received", handler)
        one_shot.send("192.168.0.10", 23, b"PWR ON\\r")
    """

    def __init__(self, timeout=DEFAULT_TCP_ONE_SHOT_TIMEOUT, buffer_size=DEFAULT_BUFFER_SIZE, name=None):
        EventManager.__init__(self, "disconnected", "connected", "received", "online", "offline")
        self.name = name or "tcp_one_shot"
        self.receive = ReceiveListener(lambda listener: self.on("received", listener))
        self.timeout = timeout
        self.buffer_size = buffer_size

    def online(self, handler):
        """ "online" 이벤트(연결 성공) 핸들러 등록 단축 메서드."""
        self.on("online", handler)

    def offline(self, handler):
        """ "offline" 이벤트(연결 종료) 핸들러 등록 단축 메서드."""
        self.on("offline", handler)

    def send(self, ip, port, msg: bytes | bytearray | str, timeout=None):
        """1회성 전송을 백그라운드 스레드로 실행하고 그 스레드 객체를 반환한다.

        timeout(초)은 연결 시작부터 응답 수집 종료까지의 전체 제한 시간. None 이면 self.timeout.
        """
        return start_thread(self._send_once, (ip, port), to_bytes(msg), timeout or self.timeout)

    def _send_once(self, address: Tuple[str, int], msg: bytes | bytearray, timeout: float):
        deadline = time.monotonic() + timeout
        try:
            sock = socket.create_connection(address, timeout=timeout)
        except OSError as e:
            self.log_error(f"_send_once() : connect failed {address=} {e=}")
            return

        self.log_debug(f"_send_once() : connected {address=}")
        self.emit("connected", address=address)
        self.emit("online", address=address)

        response = bytearray()
        try:
            sock.sendall(msg)
            self.log_debug(f"_send_once() : sent {address=} {msg=}")
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                sock.settimeout(remaining)
                data = sock.recv(self.buffer_size)
                if not data:
                    # 빈 데이터는 서버가 연결을 닫았다는 뜻 → 응답 끝
                    break
                response += data
        except socket.timeout:
            self.log_debug(f"_send_once() : timeout {address=} {timeout=}")
        except OSError as e:
            self.log_error(f"_send_once() : {address=} {e=}")
        finally:
            close_socket(sock, shutdown=True)

        if response:
            self.log_debug(f"_send_once() : received {address=} {response=}")
            # emit: received(evt: ReceivedEvent)  — evt.arguments.get("data", b""): bytes
            self.emit("received", make_received_event(self, bytes(response), address))
        else:
            self.log_debug(f"_send_once() : no response {address=}")

        self.log_debug(f"_send_once() : closed {address=}")
        self.emit("offline", address=address)
        self.emit("disconnected", address=address)
