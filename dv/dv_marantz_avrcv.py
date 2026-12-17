# 마지막 수정일 : 20261217
from lib.event_manager import EventManager
from lib.utility import CommonLogger, handle_exception

# 마란츠 텔넷 포트 23 쓰면 됨


# SECTION - 제어 장비
class MarantzAvrcv(CommonLogger, EventManager):
    VOL_MIN_DB = -60
    VOL_MAX_DB = 0
    VOL_BASE = 80

    def __init__(self, dv, name):
        super().__init__("volume", "source", "mute")
        self.dv = dv
        self.name = name
        self.volume: float
        self.mute: bool
        self.source: str
        self.buffer = ""

    @handle_exception
    def init(self):
        self.dv.receive.listen(self.parse_response)

    @handle_exception
    def send(self, cmd):
        self.dv.send(f"{cmd}\r")

    @handle_exception
    def set_input(self, source):
        self.send(f"SI{source}")
        self.source = source

    def power_on(self):
        self.send("PWON")

    def power_off(self):
        self.send("PWSTANDBY")

    def set_mute(self, mute: bool):
        self.send(f"MU{'ON' if mute else 'OFF'}")
        self.mute = mute

    def set_volume(self, volume: float):
        level = int((volume + self.VOL_BASE) * 2)
        level_str = f"{level // 2:02}{'5' if level % 2 else ''}"
        self.send(f"MV{level_str}")
        self.volume = volume

    def volume_up(self, step: float = 1.0):
        self.set_volume(min(self.VOL_MAX_DB, self.volume + step))

    def volume_down(self, step: float = 1.0):
        self.set_volume(max(self.VOL_MIN_DB, self.volume - step))

    def mute_toggle(self):
        self.set_mute(not self.mute)

    def parse_response(self, *args):
        msg = args[0].arguments.get("data", b"").decode("ascii")
        self.buffer += msg

        while "\r" in self.buffer:
            line, self.buffer = self.buffer.split("\r", 1)
            self.handle_line(line.strip())

    def handle_line(self, txt):
        self.log_debug(f"handle_line() : {txt=}")
        if txt.startswith("MV"):
            level = txt[2:]
            if level.isdigit() and len(level) in (2, 3):
                self.volume = int(level[:2]) - self.VOL_BASE + (0.5 if level.endswith("5") else 0)
                self.emit("volume", self.volume)
        elif txt.startswith("MU"):
            self.mute = txt[2:] == "ON"
            self.emit("mute", self.mute)
        elif txt.startswith("SI"):
            self.source = txt[2:]
            self.emit("source", self.source)
