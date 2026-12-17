"""TCP와 RTU가 공유하는 Modbus 명령과 요청 큐."""

import struct
from concurrent.futures import ThreadPoolExecutor
from threading import Lock


READ_COILS = 0x01
READ_DISCRETE_INPUTS = 0x02
READ_HOLDING_REGISTERS = 0x03
READ_INPUT_REGISTERS = 0x04
WRITE_SINGLE_COIL = 0x05
WRITE_SINGLE_REGISTER = 0x06
WRITE_MULTIPLE_COILS = 0x0F
WRITE_MULTIPLE_REGISTERS = 0x10

EXCEPTION_NAMES = {
    0x01: "Illegal Function",
    0x02: "Illegal Data Address",
    0x03: "Illegal Data Value",
    0x04: "Server Device Failure",
    0x05: "Acknowledge",
    0x06: "Server Device Busy",
    0x08: "Memory Parity Error",
    0x0A: "Gateway Path Unavailable",
    0x0B: "Gateway Target Device Failed to Respond",
}


class ModbusError(Exception):
    """Modbus 연결 및 프로토콜 오류의 기본 예외."""


class ModbusProtocolError(ModbusError):
    """잘못되었거나 요청과 일치하지 않는 Modbus TCP 응답을 받았을 때 발생합니다."""


class ModbusExceptionResponse(ModbusError):
    """서버가 Modbus 예외 응답을 반환했을 때 발생합니다."""

    def __init__(self, function_code, exception_code):
        self.function_code = function_code
        self.exception_code = exception_code
        name = EXCEPTION_NAMES.get(exception_code, "Unknown Exception")
        super().__init__(f"Modbus exception function=0x{function_code:02X} " f"code=0x{exception_code:02X} ({name})")


def _validate_int(name, value, minimum, maximum):
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")


def _validate_address_range(address, quantity):
    if address + quantity - 1 > 0xFFFF:
        raise ValueError("address range cannot exceed 65535")


class _ModbusCommands:
    """TCP와 RTU가 공유하는 Modbus PDU 명령."""

    def request(self, function_code, payload=b""):
        """사용자 지정 기능 요청을 보내고 응답 페이로드를 반환합니다."""
        _validate_int("function_code", function_code, 1, 127)
        if not isinstance(payload, (bytes, bytearray)):
            raise TypeError("payload must be bytes or bytearray")
        return self._request(function_code, bytes(payload))

    def read_coils(self, address, quantity=1):
        return self._read_bits(READ_COILS, address, quantity)

    def read_discrete_inputs(self, address, quantity=1):
        return self._read_bits(READ_DISCRETE_INPUTS, address, quantity)

    def read_holding_registers(self, address, quantity=1):
        return self._read_registers(READ_HOLDING_REGISTERS, address, quantity)

    def read_input_registers(self, address, quantity=1):
        return self._read_registers(READ_INPUT_REGISTERS, address, quantity)

    def write_coil(self, address, value):
        _validate_int("address", address, 0, 0xFFFF)
        if not isinstance(value, bool):
            raise TypeError("value must be bool")
        encoded = 0xFF00 if value else 0x0000
        request_payload = struct.pack("!HH", address, encoded)
        response_payload = self._request(WRITE_SINGLE_COIL, request_payload)
        if response_payload != request_payload:
            raise ModbusProtocolError("WRITE_SINGLE_COIL response does not echo the request")
        self.emit("write_success", WRITE_SINGLE_COIL, address, [value])
        return True

    def write_register(self, address, value):
        _validate_int("address", address, 0, 0xFFFF)
        _validate_int("value", value, 0, 0xFFFF)
        request_payload = struct.pack("!HH", address, value)
        response_payload = self._request(WRITE_SINGLE_REGISTER, request_payload)
        if response_payload != request_payload:
            raise ModbusProtocolError("WRITE_SINGLE_REGISTER response does not echo the request")
        self.emit("write_success", WRITE_SINGLE_REGISTER, address, [value])
        return True

    def write_coils(self, address, values):
        _validate_int("address", address, 0, 0xFFFF)
        values = list(values)
        if not 1 <= len(values) <= 1968:
            raise ValueError("values must contain between 1 and 1968 coils")
        if any(not isinstance(value, bool) for value in values):
            raise TypeError("coil values must be bool")
        _validate_address_range(address, len(values))

        packed = bytearray((len(values) + 7) // 8)
        for index, value in enumerate(values):
            if value:
                packed[index // 8] |= 1 << (index % 8)
        request_payload = struct.pack("!HHB", address, len(values), len(packed)) + packed
        response_payload = self._request(WRITE_MULTIPLE_COILS, request_payload)
        self._validate_multiple_write_response(response_payload, address, len(values))
        self.emit("write_success", WRITE_MULTIPLE_COILS, address, values)
        return True

    def write_registers(self, address, values):
        _validate_int("address", address, 0, 0xFFFF)
        values = list(values)
        if not 1 <= len(values) <= 123:
            raise ValueError("values must contain between 1 and 123 registers")
        for value in values:
            _validate_int("register value", value, 0, 0xFFFF)
        _validate_address_range(address, len(values))

        encoded = struct.pack(f"!{len(values)}H", *values)
        request_payload = struct.pack("!HHB", address, len(values), len(encoded)) + encoded
        response_payload = self._request(WRITE_MULTIPLE_REGISTERS, request_payload)
        self._validate_multiple_write_response(response_payload, address, len(values))
        self.emit("write_success", WRITE_MULTIPLE_REGISTERS, address, values)
        return True

    def _read_bits(self, function_code, address, quantity):
        _validate_int("address", address, 0, 0xFFFF)
        _validate_int("quantity", quantity, 1, 2000)
        _validate_address_range(address, quantity)
        response = self._request(function_code, struct.pack("!HH", address, quantity))
        expected_bytes = (quantity + 7) // 8
        if len(response) != expected_bytes + 1 or response[0] != expected_bytes:
            raise ModbusProtocolError("Invalid bit read byte count")
        values = [bool(response[1 + index // 8] & (1 << (index % 8))) for index in range(quantity)]
        self.emit("read_success", function_code, address, values)
        return values

    def _read_registers(self, function_code, address, quantity):
        _validate_int("address", address, 0, 0xFFFF)
        _validate_int("quantity", quantity, 1, 125)
        _validate_address_range(address, quantity)
        response = self._request(function_code, struct.pack("!HH", address, quantity))
        byte_count = quantity * 2
        if len(response) != byte_count + 1 or response[0] != byte_count:
            raise ModbusProtocolError("Invalid register read byte count")
        values = list(struct.unpack(f"!{quantity}H", response[1:]))
        self.emit("read_success", function_code, address, values)
        return values

    def _validate_multiple_write_response(self, response, address, quantity):
        if len(response) != 4:
            raise ModbusProtocolError("Multiple write response must contain 4 bytes")
        response_address, response_quantity = struct.unpack("!HH", response)
        if response_address != address or response_quantity != quantity:
            raise ModbusProtocolError("Multiple write response does not echo address and quantity")


class ModbusState:
    """클라이언트별 마지막 저장값을 읽기 기능 코드와 0 기반 주소로 관리한다.

    정상 읽기 응답은 항상 저장한다. store_write_ack=True로 만든 경우 정상
    쓰기 응답이 오면 요청했던 값을 코일 또는 홀딩 레지스터 상태로 저장한다.
    이 값은 쓰기 확인값이며, 이후 읽기 응답으로 덮어쓴다.
    상태 조회는 장비 통신을 시작하지 않는다.
    """

    _READ_FUNCTIONS = (READ_COILS, READ_DISCRETE_INPUTS, READ_HOLDING_REGISTERS, READ_INPUT_REGISTERS)
    _WRITE_TO_READ = {
        WRITE_SINGLE_COIL: READ_COILS,
        WRITE_MULTIPLE_COILS: READ_COILS,
        WRITE_SINGLE_REGISTER: READ_HOLDING_REGISTERS,
        WRITE_MULTIPLE_REGISTERS: READ_HOLDING_REGISTERS,
    }

    def __init__(self, client, *, store_write_ack=False):
        self._values = {}
        self._lock = Lock()
        client.on("read_success", self._store)
        if store_write_ack:
            client.on("write_success", self._on_write)

    def get(self, function_code, address):
        """마지막 저장값을 반환한다. 저장된 값이 없으면 None."""
        if function_code not in self._READ_FUNCTIONS:
            raise ValueError("function_code must be a Modbus read function")
        _validate_int("address", address, 0, 0xFFFF)
        with self._lock:
            return self._values.get((function_code, address))

    def coil(self, address):
        """0 기반 코일 주소의 저장값을 반환한다. 값이 없으면 None이다."""
        return self.get(READ_COILS, address)

    def _on_write(self, function_code, address, values):
        self._store(self._WRITE_TO_READ[function_code], address, values)

    def _store(self, function_code, address, values):
        with self._lock:
            for offset, value in enumerate(values):
                self._values[function_code, address + offset] = value


class _QueuedModbusCommands:
    """TCP와 RTU가 공유하는 비동기 요청 API.

    요청은 호출 순서대로 하나의 워커에서 실행되며 호출부에는 Future가
    즉시 반환된다. on_done(result, error)는 워커에서 Future 완료 전에
    호출된다. 성공 시 (결과, None), 실패 시 (None, 예외)를 받는다.
    on_done에서는 같은 클라이언트의 후속 요청을 큐에 넣을 수 있다.
    그 요청의 result()를 여기서 기다리면 워커가 다음 작업을 시작할 수 없다.

    읽기에 성공하면 read_success 이벤트를 통해 states가 갱신된다.
    store_write_ack=False는 쓰기 확인값을 저장하지 않는 기본 설정이다.
    True이면 정상 쓰기 응답의 값을 임시로 저장하고, 읽기 결과가 덮어쓴다.

    쓰기 함수의 readback=True는 쓰기 성공 후 같은 주소와 수량을 이어서
    읽는다. 두 요청 사이에 큐의 다른 작업이 끼어들지 않는다.
    write_success는 쓰기 응답에서 발생하며, 완료 콜백과 Future는 그 뒤
    읽기까지 완료돼야 성공으로 끝난다. 결과는 읽은 값 목록 대신 True다.
    다시 읽기가 실패하면 전체 작업은 오류로 끝나며, 쓰기는 이미 적용됐을
    수 있다. 읽은 값이 요청값과 같은지는 호출자가 필요할 때 확인한다.
    readback=False이면 쓰기 응답까지만 기다린다.
    """

    def __init__(self, *args, store_write_ack=False, **kwargs):
        super().__init__(*args, **kwargs)
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix=self.name)
        self.states = ModbusState(self, store_write_ack=store_write_ack)

    def submit(self, operation, *args, on_done=None):
        """요청을 큐에 넣는다. on_done(result, error)는 완료 시 호출된다."""
        return self.run_sequence(lambda session: getattr(session, operation)(*args), on_done=on_done)

    def run_sequence(self, operation, *, on_done=None):
        """여러 요청을 순서대로 처리하는 작업을 큐에 넣는다."""
        session = super()

        def execute():
            try:
                result = operation(session)
            except Exception as error:
                if on_done is not None:
                    on_done(None, error)
                raise
            if on_done is not None:
                on_done(result, None)
            return result

        return self._worker.submit(execute)

    def close(self):
        self._worker.shutdown(wait=False, cancel_futures=True)

    def request(self, function_code, payload=b"", *, on_done=None):
        return self.submit("request", function_code, payload, on_done=on_done)

    def read_coils(self, address, quantity=1, *, on_done=None):
        """0 기반 address부터 quantity개 코일을 한 요청으로 읽는다.

        quantity 기본값은 1이다. 완료 결과는 주소순 list[bool]이며,
        values[0]이 address의 값이다. 성공하면 각 값이 states에 저장된다.
        """
        return self.submit("read_coils", address, quantity, on_done=on_done)

    def read_discrete_inputs(self, address, quantity=1, *, on_done=None):
        """연속 디스크리트 입력을 읽고 list[bool] 결과를 반환하는 Future를 돌려준다."""
        return self.submit("read_discrete_inputs", address, quantity, on_done=on_done)

    def read_holding_registers(self, address, quantity=1, *, on_done=None):
        """연속 홀딩 레지스터를 읽는다. 완료 결과는 주소순 16비트 정수 목록이다."""
        return self.submit("read_holding_registers", address, quantity, on_done=on_done)

    def read_input_registers(self, address, quantity=1, *, on_done=None):
        """연속 입력 레지스터를 읽는다. 완료 결과는 주소순 16비트 정수 목록이다."""
        return self.submit("read_input_registers", address, quantity, on_done=on_done)

    def write_coil(self, address, value, *, readback=True, on_done=None):
        """코일 하나를 True/False로 쓴다. 기본값은 같은 코일을 다시 읽는다."""
        return self._write("write_coil", address, value, "read_coils", 1, readback, on_done)

    def write_register(self, address, value, *, readback=True, on_done=None):
        """홀딩 레지스터 하나에 0~65535를 쓴다. 기본값은 해당 주소를 다시 읽는다."""
        return self._write("write_register", address, value, "read_holding_registers", 1, readback, on_done)

    def write_coils(self, address, values, *, readback=True, on_done=None):
        """연속 코일에 bool 값을 쓴다. 기본값은 같은 주소 범위를 다시 읽는다."""
        values = tuple(values)
        return self._write("write_coils", address, values, "read_coils", len(values), readback, on_done)

    def write_registers(self, address, values, *, readback=True, on_done=None):
        """연속 홀딩 레지스터에 정수를 쓴다. 기본값은 같은 범위를 다시 읽는다."""
        values = tuple(values)
        return self._write("write_registers", address, values, "read_holding_registers", len(values), readback, on_done)

    def _write(self, operation, address, value, reader, quantity, readback, on_done):
        if not readback:
            return self.submit(operation, address, value, on_done=on_done)

        def write_and_read(session):
            result = getattr(session, operation)(address, value)
            getattr(session, reader)(address, quantity)
            return result

        return self.run_sequence(write_and_read, on_done=on_done)
