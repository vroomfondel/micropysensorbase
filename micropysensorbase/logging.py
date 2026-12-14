# https://github.com/micropython/micropython-lib/blob/master/python-stdlib/logging/logging.py

import io
import sys

if sys.implementation.name != 'micropython':
    from typing import TypeAlias
    StrPath: TypeAlias = str | bytes
    MaybeNone: TypeAlias = None | object
    def const(indata: int) -> int:
        return indata
else:
    from micropython import const  # type: ignore

from . import time

CRITICAL = const(50)
ERROR = const(40)
WARNING = const(30)
INFO = const(20)
DEBUG = const(10)
NOTSET = const(0)

_DEFAULT_LEVEL = const(WARNING)

_level_dict: dict[int, str] = {
    CRITICAL: "CRITICAL",
    ERROR: "ERROR",
    WARNING: "WARNING",
    INFO: "INFO",
    DEBUG: "DEBUG",
    NOTSET: "NOTSET",
}

_loggers: dict[str, "Logger"] = {}
_stream: io.TextIOBase = sys.stderr  #type: ignore
_default_fmt = "%(levelname)s:%(name)s:%(message)s"
_default_datefmt = "%Y-%m-%d %H:%M:%S"

def get_log_level_by_name(loglevelname: str) -> int|None:
    for k, v in _level_dict.items():
        if v == loglevelname:
            return k

    return None


class LogRecord:
    def set(self, name: str, level: int, message: object) -> None:
        self.name: str = name
        self.levelno: int = level
        self.levelname: str = _level_dict[level]
        self.message = message
        self.ct: float = time.time()  # type: ignore[attr-defined]
        self.msecs: int = int((self.ct - int(self.ct)) * 1000)
        self.asctime: str|None = None
        # line as formatted for the first handler, reused by the others if they share the formatter
        self.formatted: str|None = None
        self.formatted_by: object = None


class Handler:
    def __init__(self, level: int=NOTSET) -> None:
        self.level: int = level
        self.formatter: Formatter|None = None

    def close(self) -> None:
        pass

    def setLevel(self, level: int) -> None:
        self.level = level

    def set_formatter(self, formatter: "Formatter") -> None:
        self.formatter = formatter

    def format(self, record: LogRecord) -> str:
        assert self.formatter is not None
        if record.formatted is not None and record.formatted_by is self.formatter:
            return record.formatted
        line: str = self.formatter.format(record)
        record.formatted = line
        record.formatted_by = self.formatter
        return line


class StreamHandler(Handler):
    def __init__(self, stream: io.TextIOBase|None=None) -> None:
        super().__init__()
        self.stream: io.TextIOBase = _stream if stream is None else stream
        self.terminator: str = "\n"

    def close(self) -> None:
        if hasattr(self.stream, "flush"):
            self.stream.flush()

    def emit(self, record: LogRecord) -> None:
        if record.levelno >= self.level:
            self.stream.write(self.format(record) + self.terminator)


class UDPHandler(Handler):
    """Fire-and-forget copy of every log line to host:port via UDP (e.g. nc -ul 5140).

    Never blocks and never raises: a node without network just loses the lines.
    Unlike a WebREPL session it does not change the timing of the node."""

    def __init__(self, host: str, port: int, prefix: str = "") -> None:
        super().__init__()
        import socket
        self.addr = socket.getaddrinfo(host, port)[0][-1]
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        self.prefix: str = prefix
        self.sent: int = 0
        self.fails: int = 0
        self.last_err: str = ""

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass

    def emit(self, record: LogRecord) -> None:
        if record.levelno >= self.level:
            try:
                self.sock.sendto((self.prefix + self.format(record)).encode(), self.addr)
                self.sent += 1
            except Exception as ex:
                self.fails += 1
                self.last_err = str(ex)


def udp_stats() -> str:
    """'sent/failed/last error' of the udp log, '-' if there is none"""
    for h in get_logger().handlers:
        if isinstance(h, UDPHandler):
            return f"{h.sent}/{h.fails}/{h.last_err}"
    return "-"


def set_udp_target(host: str, port: int, prefix: str = "") -> None:
    """send all log output additionally to host:port; called again (e.g. after a
    wifi change) it only moves the existing handler to the new target"""
    import socket
    root = get_logger()
    for h in root.handlers:
        if isinstance(h, UDPHandler):
            h.addr = socket.getaddrinfo(host, port)[0][-1]
            h.prefix = prefix
            return
    h = UDPHandler(host, port, prefix)
    # same format as the console handler
    if root.handlers and root.handlers[0].formatter is not None:
        h.set_formatter(root.handlers[0].formatter)
    else:
        h.set_formatter(Formatter())
    root.add_handler(h)


class FileHandler(StreamHandler):
    def __init__(self, filename: StrPath, mode: str="a", encoding: str="UTF-8"):
        super().__init__(stream=io.open(filename, mode=mode, encoding=encoding))

    def close(self) -> None:
        super().close()
        self.stream.close()


class Formatter:
    def __init__(self, fmt: str|None=None, datefmt: str|None=None):
        super().__init__()
        self.fmt = _default_fmt if fmt is None else fmt
        self.datefmt = _default_datefmt if datefmt is None else datefmt
        # (second, formatted time): localtime()+strftime() only once per second, not per line.
        # One tuple, swapped as a whole, because the mqtt worker thread logs too.
        self._tcache: tuple[int, str|None] = (-1, None)

    def uses_time(self) -> bool:
        return "asctime" in self.fmt

    def format_time(self, datefmt: str, record: LogRecord) -> str|None:
        if hasattr(time, "strftime"):
            sec: int = int(record.ct)
            cached = self._tcache
            if cached[0] == sec:
                return cached[1]
            asctime: str = time.strftime(datefmt, time.localtime(record.ct)) # type: ignore
            self._tcache = (sec, asctime)
            return asctime
        return None

    def format(self, record: LogRecord) -> str:
        if self.uses_time():
            record.asctime = self.format_time(self.datefmt, record)
        return self.fmt % {
            "name": record.name,
            "message": record.message,
            "msecs": record.msecs,
            "asctime": record.asctime,
            "levelname": record.levelname,
        }


class Logger:
    def __init__(self, name: str, level: int=NOTSET):
        self.name: str = name
        self.level: int = level
        self.handlers: list[Handler] = []
        self.record: LogRecord = LogRecord()

    def setLevel(self, level: int) -> None:
        self.level = level

    def is_enabled_for(self, level: int) -> bool:
        return level >= self.get_effective_level()

    def get_effective_level(self) -> int:
        return self.level or get_logger().level or _DEFAULT_LEVEL

    def log(self, level: int, msg: str, *args: object|list[object]|None) -> None:
        if self.is_enabled_for(level):
            if args and isinstance(args, list):
                if isinstance(args[0], dict):
                    args = args[0]
                msg = msg % args
            self.record.set(self.name, level, msg)
            handlers = self.handlers
            if not handlers:
                handlers = get_logger().handlers
            for h in handlers:
                if hasattr(h, "emit"):
                    h.emit(self.record)

    def debug(self, msg: str, *args: None|object|list[object]) -> None:
        self.log(DEBUG, msg, *args)

    def info(self, msg: str, *args: None|object|list[object]) -> None:
        self.log(INFO, msg, *args)

    def warning(self, msg: str, *args: None|object|list[object]) -> None:
        self.log(WARNING, msg, *args)

    def error(self, msg: str, *args: None|object|list[object]) -> None:
        self.log(ERROR, msg, *args)

    def critical(self, msg: str, *args: None|object|list[object]) -> None:
        self.log(CRITICAL, msg, *args)

    def exception(self, msg: str, *args: None|object|list[object], exc_info: BaseException|None=None) -> None:
        self.log(ERROR, msg, *args)
        tb = None
        if isinstance(exc_info, BaseException):
            tb = exc_info
        elif hasattr(sys, "exc_info"):
            tb = sys.exc_info()[1]
        if tb:
            buf = io.StringIO()
            sys.print_exception(tb, buf)
            self.log(ERROR, buf.getvalue())

    def add_handler(self, handler: Handler) -> None:
        self.handlers.append(handler)

    def has_handlers(self) -> bool:
        return len(self.handlers) > 0


def get_logger(name: str|None = None) -> Logger:
    if name is None:
        name = "root"
    if name not in _loggers:
        _loggers[name] = Logger(name)
        if name == "root":
            basic_config()
    return _loggers[name]


def log(level: int, msg: str, *args: None|list[object]) -> None:
    get_logger().log(level, msg, *args)


def debug(msg: str, *args: None|list[object]) -> None:
    get_logger().debug(msg, *args)


def info(msg: str, *args: None|list[object]) -> None:
    get_logger().info(msg, *args)


def warning(msg: str, *args: None|list[object]) -> None:
    get_logger().warning(msg, *args)


def error(msg: str, *args: None|list[object]) -> None:
    get_logger().error(msg, *args)


def critical(msg: str, *args: None|list[object]) -> None:
    get_logger().critical(msg, *args)


def exception(msg: str, *args: None|list[object]) -> None:
    get_logger().exception(msg, *args)


def shutdown() -> None:
    for k, logger in _loggers.items():
        for h in logger.handlers:
            h.close()

        # _loggers.pop(logger, None)
        _loggers.pop(k, None)


def add_level_name(level: int, name: str) -> None:
    _level_dict[level] = name


def basic_config(
    filename: str|None=None,
    filemode: str="a",
    format: str|None=None,
    datefmt: str|None=None,
    level: int=WARNING,
    stream: io.TextIOWrapper|io.IOBase|None=None,
    encoding: str="UTF-8",
    force: bool=False,
) -> None:
    if "root" not in _loggers:
        _loggers["root"] = Logger("root")

    logger = _loggers["root"]

    if force or not logger.handlers:
        for h in logger.handlers:
            h.close()
        logger.handlers = []

        if filename is None:
            handler = StreamHandler(stream)
        else:
            handler = FileHandler(filename, filemode, encoding)

        handler.setLevel(level)
        handler.set_formatter(Formatter(format, datefmt))

        logger.setLevel(level)
        logger.add_handler(handler)


if hasattr(sys, "atexit"):
    sys.atexit(shutdown)