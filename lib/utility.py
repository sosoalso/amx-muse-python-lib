# 마지막 수정일 : 20261217
"""라이브러리 전반에서 쓰는 공용 유틸리티 모음.

CommonLogger(공통 로깅 믹스인), Logger(모듈용 로거), 스레드 실행 헬퍼(start_thread/run_thread),
데코레이터(handle_exception/pulse/debounce), 문자열·리스트 헬퍼(atoi/safe_index)
를 제공한다. mojo(AMX MUSE) 런타임이 있으면 context.log 로,
없으면(PC 개발 환경 등) print 로 로그를 남긴다.

로그 규칙
- 형식 : "[태그] 함수명() : 내용 key=value"  (태그는 자동으로 붙으므로 메시지에 직접 쓰지 않는다)
    - 태그 : 클래스 로거는 "클래스명" 또는 "클래스명:name", 모듈 로거는 Logger(태그)
- 레벨
    - error : 실패, 예외 (예외는 {e=} 포함)
    - warn  : 동작은 계속되지만 비정상 (미연결로 전송 버림, 잘못된 입력/응답 무시 등)
    - info  : 상태 변화, 사용자 동작 (연결/해제, 전환, 저장, 전원 등)
    - debug : 원시 송수신, 스레드 시작/종료, 내부 흐름
- debug 출력은 인스턴스(또는 클래스)의 debug 를 True 로 바꾼 것만 나온다. 예) DV_PR0808.debug = True
"""

import functools
import inspect
import threading
from typing import Callable

# AMX MUSE 런타임 컨텍스트. 런타임 밖(PC 개발 환경)에서는 None 이 되어 print 로 대체된다.
try:
    from mojo import context as _mojo_context
except ImportError:
    _mojo_context = None


def log_emit(level: str, tag: str, message):
    """모든 로그의 단일 출력 지점. context.log 에 해당 레벨 함수가 있으면 사용, 없으면 print 폴백."""
    text = f"[{tag}] {message}" if tag else str(message)
    if _mojo_context is not None:
        log_fn = getattr(_mojo_context.log, level.strip().lower(), None)
        if log_fn:
            log_fn(text)
            return
    print(f"({level}) {text}", end="\n", flush=True)


class CommonLogger:
    """상속해서 쓰는 공통 로거 믹스인.

    로그 앞에 "[클래스명]" 태그가 붙고, name 속성이 있으면 "[클래스명:name]" 으로
    같은 클래스 인스턴스 여러 개를 구분한다.
    debug 를 True 로 바꾼 인스턴스/클래스만 log_debug 가 출력된다.

    주의 - 이 클래스에는 __init__ 을 만들지 않는다 (README "다중 상속과 __init__" 참고)
        class Foo(CommonLogger, EventManager) 에서 super().__init__(...) 은
        MRO(Foo → CommonLogger → EventManager) 순서로 찾아가서 EventManager.__init__ 에 도착한다.
        CommonLogger 에 __init__ 이 생기면 호출이 여기서 멈춰 EventManager 가 초기화되지 않는다.
        태그를 직접 정해야 하는 모듈용 로거는 __init__ 이 있는 Logger 를 쓴다.
    """

    debug: bool = False
    name: str = ""

    def log_tag(self) -> str:
        cls_name = self.__class__.__name__
        name = getattr(self, "name", None)
        return f"{cls_name}:{name}" if name else cls_name

    def _log_message(self, level: str, message):
        log_emit(level, self.log_tag(), message)

    def log_debug(self, message):
        if self.debug:
            self._log_message("DEBUG", message)

    def log_error(self, message):
        self._log_message("ERROR", message)

    def log_warn(self, message):
        self._log_message("WARN", message)

    def log_info(self, message):
        self._log_message("INFO", message)


class Logger(CommonLogger):
    """클래스가 아닌 모듈/기능 파일용 로거. 태그를 직접 지정한다.

    예) LOG = Logger("matrix") → LOG.log_info("switch() : in=1 out=2") → "[matrix] switch() : in=1 out=2"
    """

    def __init__(self, tag: str, debug: bool = False):
        self.tag = tag
        self.debug = debug

    def log_tag(self) -> str:
        return self.tag


def handler_loc(handler, path_parts: int = 3) -> str:
    """핸들러 함수의 qualname과 소스 위치(파일:줄번호)를 반환. path_parts: 경로 끝에서 남길 세그먼트 수"""
    try:
        src = inspect.getsourcefile(handler) or ""
        line = inspect.getsourcelines(handler)[1]
        name = getattr(handler, "__qualname__", repr(handler))
        parts = src.replace("\\", "/").split("/")
        src = "/".join(parts[-path_parts:])
        return f"{name} ({src}:{line})"
    except Exception:
        return repr(handler)


# ---------------------------------------------------------------------------- #
def start_thread(target, *args, **kwargs):
    """일회성 전송 스레드 시작"""
    try:
        thread = threading.Thread(target=target, args=args, kwargs=kwargs, daemon=True)
        thread.start()
        return thread
    except Exception as e:
        log_emit("ERROR", "utility", f"start_thread() : target={getattr(target, '__qualname__', target)} {e=}")
        return None


def run_thread(thread: threading.Thread | None, target: Callable, *args, **kwargs):
    """스레드가 None이거나 실행 중이 아니면 새 스레드를 시작 (스레드를 외부에서 관리)"""
    if not thread or not thread.is_alive():
        thread = threading.Thread(target=target, args=args, kwargs=kwargs, daemon=True)
        thread.start()
    return thread


def start_timer(duration_seconds: float, off_method, *off_args, **off_kwargs):
    try:
        threading.Timer(duration_seconds, off_method, args=off_args, kwargs=off_kwargs).start()
    except Exception as e:
        log_emit("ERROR", "utility", f"start_timer() : {e=}")


# ---------------------------------------------------------------------------- #


def handle_exception(func):
    """예외 발생 시 에러 로그를 출력하고 re-raise 하는 대신 무시하는 데코레이터"""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            # 예외가 난 실제 위치(파일:줄)를 남겨야 추적 가능
            tb = e.__traceback__
            while tb.tb_next:
                tb = tb.tb_next
            loc = f"{tb.tb_frame.f_code.co_filename.replace(chr(92), '/').split('/')[-1]}:{tb.tb_lineno}"
            log_emit("ERROR", func.__module__, f"{func.__qualname__}() : {e=} at {loc}")
            # raise

    return wrapper


# ---------------------------------------------------------------------------- #
def pulse(duration_seconds, off_method, *off_args, **off_kwargs):
    """함수 실행 후 지정된 시간 후에 off_method를 자동으로 호출하는 데코레이터"""

    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            result = func(*args, **kwargs)
            # Threading.Timer를 사용하여 비동기로 off_method 실행
            threading.Timer(duration_seconds, off_method, args=off_args, kwargs=off_kwargs).start()
            return result

        return wrapper

    return decorator


def debounce(timeout_ms: float):
    """마지막 호출로부터 지정된 시간 동안 동일한 함수 호출을 무시하는 데코레이터"""

    def decorator(func):
        lock = threading.Lock()
        func_timer = None

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            nonlocal func_timer
            with lock:
                # 이전 타이머가 실행 중이면 취소
                if func_timer and func_timer.is_alive():
                    func_timer.cancel()
                # 새로운 타이머 설정 (밀리초를 초로 변환)
                func_timer = threading.Timer(timeout_ms / 1000, func, args=args, kwargs=kwargs)
                func_timer.start()

        return wrapper

    return decorator


# ---------------------------------------------------------------------------- #


def atoi(s: str) -> int:
    """문자열을 정수로 변환 (숫자가 아닌 문자는 무시, 부호는 유지)"""
    s = s.strip()
    if not s:
        return 0
    # 부호 처리
    sign = 1
    if s[0] == "-":
        sign = -1
    elif s[0] == "+":
        sign = 1
    # 숫자만 추출
    digits = [ch for ch in s if ch.isdigit()]
    if not digits:
        return 0
    return sign * int("".join(digits))


# ---------------------------------------------------------------------------- #
def safe_index(lst, value, default=-1):
    """lst 에서 value 의 인덱스를 반환. 없으면 예외 대신 default(-1) 반환."""
    try:
        return lst.index(value)
    except ValueError:
        return default
