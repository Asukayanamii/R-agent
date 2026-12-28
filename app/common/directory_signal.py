"""非阻塞读取 Windows 目录变更通知，失败或超时让调用方重新扫描。"""

import os
from time import monotonic
from weakref import finalize

if os.name == "nt":
    from ctypes import WinDLL, c_int, c_uint, c_void_p, c_wchar_p

    kernel = WinDLL("kernel32")
    begin = kernel.FindFirstChangeNotificationW
    begin.argtypes = [c_wchar_p, c_int, c_uint]
    begin.restype = c_void_p
    wait = kernel.WaitForSingleObject
    wait.argtypes = [c_void_p, c_uint]
    wait.restype = c_uint
    reset = kernel.FindNextChangeNotification
    reset.argtypes = [c_void_p]
    close = kernel.FindCloseChangeNotification
    close.argtypes = [c_void_p]


class DirectorySignal:
    def __init__(self, path):
        self.path = path
        self.handle = None
        self.until = 0

    def close(self):
        if self.handle:
            self.release()
            self.handle = None

    def changed(self):
        if os.name != "nt" or self.path is None:
            return True
        now = monotonic()
        if now >= self.until:
            self.close()
        if not self.handle:
            # 文件名、目录名、属性、大小、最后写入和创建时间。
            handle = begin(str(self.path), True, 0x5F)
            if not handle or handle == c_void_p(-1).value:
                return True
            self.handle = handle
            self.release = finalize(self, close, handle)
            self.until = now + 10
            return True
        state = wait(self.handle, 0)
        if state == 258:
            return False
        if state != 0 or not reset(self.handle):
            self.close()
        return True
