"""Native visible Windows consoles only. No piped or fallback key input."""
from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
import msvcrt
import sys


class ConsoleError(ValueError):
    pass


def check(ok):
    if not ok:
        raise ConsoleError("请使用可见的 Windows Terminal 或传统控制台，禁止重定向及后台确认。")


def visible(k,u):
    k.GetConsoleWindow.restype = w.HWND
    u.GetWindow.argtypes = [w.HWND,w.UINT]
    u.GetWindow.restype = w.HWND
    u.GetClassNameW.argtypes = [w.HWND,w.LPWSTR,c.c_int]
    u.IsWindowVisible.argtypes = [w.HWND]
    def kind(hwnd):
        name = c.create_unicode_buffer(128)
        check(hwnd and u.GetClassNameW(hwnd,name,len(name)))
        return name.value
    window = k.GetConsoleWindow()
    cls = kind(window)
    if cls=="ConsoleWindowClass":
        check(u.IsWindowVisible(window))
    else:
        check(cls=="PseudoConsoleWindow")
        owner = u.GetWindow(window,4)  # GW_OWNER. No WT_SESSION or process-name shortcut.
        check(kind(owner)=="CASCADIA_HOSTING_WINDOW_CLASS" and u.IsWindowVisible(owner))


def console():
    k = c.WinDLL("kernel32")
    k.GetStdHandle.argtypes = [w.DWORD]
    k.GetStdHandle.restype = w.HANDLE
    k.GetConsoleMode.argtypes = [w.HANDLE,c.POINTER(w.DWORD)]
    k.SetConsoleMode.argtypes = [w.HANDLE,w.DWORD]
    k.ReadConsoleW.argtypes = [w.HANDLE,c.c_void_p,w.DWORD,c.POINTER(w.DWORD),c.c_void_p]
    for idx,stream in enumerate((sys.stdin,sys.stdout,sys.stderr)):
        check(stream is not None and stream.isatty() and stream.fileno()==idx)
        handle = k.GetStdHandle(-10-idx)
        mode = w.DWORD()
        check(handle and handle==msvcrt.get_osfhandle(idx) and k.GetConsoleMode(handle,c.byref(mode)))
        if idx==0:
            source,original = handle,mode.value
    visible(k,c.WinDLL("user32"))
    return k,original,source


@contextmanager
def no_echo():
    k,mode,handle = console()
    raw = mode & ~(1|2|4|0x200)  # processed, line, echo, virtual terminal input
    try:
        check(k.SetConsoleMode(handle,raw))
        check(console()[1]==raw)
        yield k,handle
    finally:
        check(k.SetConsoleMode(handle,mode))


def read_key():
    # Individual wide code units. No readline, history, immutable key or echo.
    key = bytearray(514)
    ch,received = w.WORD(),w.DWORD()
    size = 0
    invalid = False
    try:
        with no_echo() as (k,handle):
            print("仅在此控制台输入 DeepSeek 密钥（无回显），回车保存，Esc 取消。",flush=True)
            while True:
                check(k.ReadConsoleW(handle,c.byref(ch),1,c.byref(received),None) and received.value==1)
                if ch.value==13:
                    if invalid:
                        raise ConsoleError("密钥字符或长度不合法，未保存。")
                    break
                if ch.value in (3,27):
                    raise ConsoleError("已取消密钥录入。")
                if ch.value==8:
                    if size:
                        size -= 1
                        key[size] = 0
                elif 33<=ch.value<=126 and size<len(key):
                    key[size] = ch.value
                    size += 1
                else:
                    # Consume the rest of this line without echo, even after invalid input.
                    invalid = True
        return key[:size]
    finally:
        ch.value = 0
        key[:] = bytes(len(key))
