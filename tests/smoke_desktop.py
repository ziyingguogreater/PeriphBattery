"""Windows desktop smoke: python tests/smoke_desktop.py path/to/PeriphBattery.exe

Use a fresh portable installation. This runs real device monitoring and notifications.
"""
import ctypes as c
from ctypes import wintypes as wt
from pathlib import Path
import subprocess
import sys
import time

user = c.windll.user32
WM_NOTIFY = 0x40B


class IconId(c.Structure):
    _fields_ = [('size', wt.DWORD), ('window', wt.HWND), ('uid', wt.UINT),
                ('guid', c.c_byte * 16)]


def rect(hwnd):
    icon = IconId(c.sizeof(IconId), hwnd, 0)
    box = wt.RECT()
    if c.windll.shell32.Shell_NotifyIconGetRect(c.byref(icon), c.byref(box)) >= 0:
        return box.left, box.top, box.right, box.bottom


def app_pids(pid):
    # PyInstaller onefile 的启动器负责解压，实际窗口属于同名子进程。
    class Entry(c.Structure):
        _fields_ = [('size', wt.DWORD), ('usage', wt.DWORD), ('pid', wt.DWORD),
                    ('heap', c.c_size_t), ('module', wt.DWORD), ('threads', wt.DWORD),
                    ('parent', wt.DWORD), ('priority', wt.LONG), ('flags', wt.DWORD),
                    ('name', wt.WCHAR * 260)]

    kernel = c.windll.kernel32
    kernel.CreateToolhelp32Snapshot.restype = wt.HANDLE
    snapshot = wt.HANDLE(kernel.CreateToolhelp32Snapshot(2, 0))
    if snapshot.value == wt.HANDLE(-1).value:
        raise c.WinError()
    result = {pid}
    try:
        entry = Entry(c.sizeof(Entry))
        more = kernel.Process32FirstW(snapshot, c.byref(entry))
        while more:
            if entry.parent == pid and entry.name.lower() == 'periphbattery.exe':
                result.add(entry.pid)
            more = kernel.Process32NextW(snapshot, c.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    return result


def windows(pid):
    owners = app_pids(pid)
    result = []

    @c.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def visit(hwnd, unused):
        owner = wt.DWORD()
        user.GetWindowThreadProcessId(hwnd, c.byref(owner))
        if owner.value in owners:
            cls, title = c.create_unicode_buffer(256), c.create_unicode_buffer(256)
            user.GetClassNameW(hwnd, cls, 256)
            user.GetWindowTextW(hwnd, title, 256)
            result.append((hwnd, cls.value, title.value))
        return True

    user.EnumWindows(visit, 0)
    return result


def wait(fn, name, timeout=6):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        value = fn()
        if value:
            print('PASS', name, value, flush=True)
            return value
        time.sleep(.08)
    raise AssertionError(name)


def exercise(pid, exe):
    def find(cls, title=''):
        return next((h for h, kind, text in windows(pid)
                     if kind == cls and title in text and user.IsWindowVisible(h)), None)

    hwnd = wait(lambda: next((h for h, kind, _ in windows(pid)
                              if kind.endswith('SystemTrayIcon') and rect(h)), None), 'registered')
    wait(lambda: rect(hwnd), 'system icon rectangle')
    user.PostMessageW(hwnd, WM_NOTIFY, 0, 0x202)
    settings = wait(lambda: find('TkTopLevel', '设置'), 'tray settings')
    user.PostMessageW(settings, 0x10, 0, 0)
    wait(lambda: not user.IsWindowVisible(settings), 'settings closed')
    user.SendMessageW(hwnd, user.RegisterWindowMessageW('TaskbarCreated'), 0, 0)
    wait(lambda: rect(hwnd), 'taskbar broadcast')
    user.SendMessageW(hwnd, 0x7E, 0, 0)
    wait(lambda: rect(hwnd), 'display change')
    def select(label, checked=None):
        user.PostMessageW(hwnd, WM_NOTIFY, 0, 0x205)
        menu = wait(lambda: find('#32768'), 'context menu')
        handle = user.SendMessageW(menu, 0x1E1, 0, 0)  # MN_GETHMENU
        text = c.create_unicode_buffer(128)
        for index in range(user.GetMenuItemCount(handle)):
            user.GetMenuStringW(handle, index, text, 128, 0x400)
            if text.value.startswith(label):
                break
        else:
            raise AssertionError(label)
        state = user.GetMenuState(handle, index, 0x400)
        if state & 3 or (checked is not None and bool(state & 8) != checked):
            raise AssertionError((label, state))
        user.SendMessageW(menu, 0x1E5, index, 0)  # MN_SELECTITEM
        wait(lambda: user.GetMenuState(handle, index, 0x400) & 0x80, label)
        user.PostMessageW(menu, 0x100, 13, 0)
        wait(lambda: not user.IsWindowVisible(menu), 'menu closed')

    second = subprocess.Popen([str(exe)], cwd=exe.parent)
    try:
        dialog = wait(lambda: next((h for h, cls, title in windows(second.pid)
                                    if cls == '#32770' and title == '启动失败'), None), 'duplicate')
        user.PostMessageW(dialog, 0x10, 0, 0)
        if second.wait(timeout=5) != 0 or not rect(hwnd):
            raise AssertionError('duplicate exit')
    finally:
        if second.poll() is None:
            second.terminate()
            second.wait(timeout=5)
    select('立即刷新')
    select('临时停用', False)
    select('临时停用', True)
    select('运行自检')
    check = wait(lambda: find('#32770', '自检'), 'self check', 15)
    user.PostMessageW(check, 0x10, 0, 0)
    wait(lambda: not user.IsWindow(check), 'self check closed')
    select('退出')
    wait(lambda: not user.IsWindow(hwnd) and rect(hwnd) is None, 'icon removed')


if __name__ == '__main__':
    exe = Path(sys.argv[1]).resolve(strict=True)
    proc = subprocess.Popen([str(exe)], cwd=exe.parent)
    try:
        exercise(proc.pid, exe)
        if proc.wait(timeout=8) != 0:
            raise AssertionError('exit status')
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)
