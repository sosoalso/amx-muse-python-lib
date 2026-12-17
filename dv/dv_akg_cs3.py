# 마지막 수정일 : 20261217
# AKG CS3 회의 시스템 (RS-232, 38400 N,8,1)
# NetLinx lib_akg_cs3.axi 포팅. 프레임: FE <data> FC
# 마이크 상태/제어: FE 11 XP YY FC  (X = x id 상위 니블, P = 파라미터 하위 니블, YY = 마이크 id)
# 회의 모드/NOM: FE 01 00 XY FC  (X = 모드, Y = NOM 인덱스). 매뉴얼 Appendix I (p.16~17)
from lib.event_manager import EventManager
from lib.utility import CommonLogger, handle_exception


class AkgCs3(CommonLogger, EventManager):
    BAUDRATE = "38400"
    STX = 0xFE
    ETX = 0xFC
    CMD_MIC = 0x11
    PARAM_ON = (0x00, 0x07)
    PARAM_OFF = (0x01, 0x08)
    CMD_SETTING = 0x01
    SETTING_MODE_NOM = 0x00
    MODE_OVERRIDE = 0  # 최대 개수 초과 시 가장 먼저 켜진 마이크 off
    MODE_NORMAL = 1  # 초과 마이크는 대기열
    MODE_FREE = 2  # NOM 무시, 최대 20개
    MODE_REQUEST = 3  # 의장 승인
    NOM_LIST = (1, 2, 4, 6)  # 동시 사용 가능 DU 개수 (CU 는 제한 없음)

    def __init__(self, dv):
        super().__init__("mic", "mode_nom")
        self.dv = dv
        self.name = f"{__class__.__name__.lower()}_{self.dv.name if getattr(self.dv, 'name', None) else ''}"
        self.mics = {}  # mic_id -> bool
        self.mode = None
        self.nom = None
        self._buf = bytearray()

    @handle_exception
    def init(self):
        self.dv.receive.listen(self._parse)

    @handle_exception
    def send(self, data):
        msg = bytes([self.STX, *data, self.ETX])
        self.log_debug(f"send() : {msg.hex(' ')}")
        self.dv.send(msg)

    @handle_exception
    def request_init(self):
        """CS3 초기화 요청 (NetLinx cs3_init 과 동일)."""
        self.send([0x00, 0x03, 0x00])

    @handle_exception
    def set_mic(self, mic_id: int, state: bool, x_id: int = 0):
        # 하위 니블 0 = on, 1 = off
        self.send([self.CMD_MIC, ((x_id << 4) & 0xF0) + (0 if state else 1), mic_id])

    @handle_exception
    def set_mode_nom(self, mode: int, nom: int):
        """회의 모드(MODE_*)와 NOM(1/2/4/6) 설정."""
        if mode not in (self.MODE_OVERRIDE, self.MODE_NORMAL, self.MODE_FREE, self.MODE_REQUEST) or nom not in self.NOM_LIST:
            self.log_warn(f"set_mode_nom() : invalid {mode=} {nom=}")
            return
        self.send([self.CMD_SETTING, self.SETTING_MODE_NOM, (mode << 4) + self.NOM_LIST.index(nom)])

    def mic_on(self, mic_id: int):
        self.set_mic(mic_id, True)

    def mic_off(self, mic_id: int):
        self.set_mic(mic_id, False)

    def is_mic_on(self, mic_id: int) -> bool:
        return self.mics.get(mic_id, False)

    @handle_exception
    def _parse(self, evt):
        data = evt.arguments.get("data", b"")
        if not data:
            self.log_warn(f"_parse() : empty or invalid response {evt=}")
            return
        if isinstance(data, str):
            data = data.encode("latin-1")
        self._buf += data
        while True:
            end = self._buf.find(self.ETX)
            if end < 0:
                return
            frame, self._buf = self._buf[:end], self._buf[end + 1 :]
            start = frame.rfind(self.STX)
            if start < 0:
                self.log_warn(f"_parse() : drop {bytes(frame).hex(' ')}")
                continue
            self._handle_frame(frame[start + 1 :])

    def _handle_frame(self, frame):
        self.log_debug(f"_handle_frame() : {bytes(frame).hex(' ')}")
        if len(frame) < 3:
            return
        if frame[0] == self.CMD_SETTING and frame[1] == self.SETTING_MODE_NOM:
            self._handle_mode_nom(frame[2])
            return
        if frame[0] != self.CMD_MIC:
            return
        param = frame[1] & 0x0F
        mic_id = frame[2]
        if not mic_id:
            return
        if param in self.PARAM_ON:
            state = True
        elif param in self.PARAM_OFF:
            state = False
        else:
            self.log_warn(f"_handle_frame() : unknown param {param=:02X} {mic_id=}")
            return
        self.mics[mic_id] = state
        # emit: mic(mic_id: int, state: bool)
        self.emit("mic", mic_id=mic_id, state=state)


    def _handle_mode_nom(self, value):
        mode, nom_idx = value >> 4, value & 0x0F
        if nom_idx >= len(self.NOM_LIST):
            self.log_warn(f"_handle_mode_nom() : unknown {value=:02X}")
            return
        self.mode, self.nom = mode, self.NOM_LIST[nom_idx]
        # emit: mode_nom(mode: int, nom: int)
        self.emit("mode_nom", mode=self.mode, nom=self.nom)
