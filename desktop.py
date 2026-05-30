#!/usr/bin/env python3
"""ModBox — 原生桌面应用入口"""
import os
import sys
import fcntl
import threading
import tempfile
import webview

from server import ModBoxHandler, PORT
from http.server import ThreadingHTTPServer

_g_window = None
LOCKFILE = os.path.join(tempfile.gettempdir(), "modbox_instance.lock")


def acquire_instance_lock():
    """使用文件锁防止重复启动"""
    global _lock_fd
    _lock_fd = open(LOCKFILE, "w")
    try:
        fcntl.flock(_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _lock_fd.write(str(os.getpid()))
        _lock_fd.flush()
        return True
    except BlockingIOError:
        return False


def start_server():
    server = ThreadingHTTPServer(("127.0.0.1", PORT), ModBoxHandler)
    server.serve_forever()


class ModBoxApi:
    def __init__(self, window=None):
        self._window = window

    def quit_app(self):
        os._exit(0)

    def show_save_dialog(self, default_filename):
        """Show native save dialog via AppleScript (reliable), return path."""
        try:
            import subprocess, os
            script = f'''set theFile to (choose file name with prompt "选择备份位置" default name "{default_filename}")'''
            result = subprocess.run(['osascript', '-e', script, '-e', 'POSIX path of theFile'],
                                  capture_output=True, text=True, timeout=30)
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip()
        except Exception:
            pass
        return ""

    def save_to_path(self, path, base64_data):
        """Save base64-encoded data to specified path."""
        import base64
        try:
            data = base64.b64decode(base64_data)
            with open(path, "wb") as f:
                f.write(data)
            return {"ok": True, "path": path}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def save_file(self, filename, base64_data):
        """Save to Downloads folder (reliable fallback)."""
        import base64
        downloads = os.path.join(os.path.expanduser("~"), "Downloads")
        os.makedirs(downloads, exist_ok=True)
        path = os.path.join(downloads, filename)
        counter = 1
        while os.path.exists(path):
            name, ext = os.path.splitext(filename)
            path = os.path.join(downloads, f"{name}_{counter}{ext}")
            counter += 1
        try:
            data = base64.b64decode(base64_data)
            with open(path, "wb") as f:
                f.write(data)
            return {"ok": True, "path": path}
        except Exception as e:
            return {"ok": False, "error": str(e)}


if __name__ == "__main__":
    if not acquire_instance_lock():
        print("ModBox 已在运行中，请使用已有的窗口。")
        sys.exit(0)

    t = threading.Thread(target=start_server, daemon=True)
    t.start()

    window = webview.create_window(
        title="MOD BOX — 3D 模型管理器",
        url=f"http://127.0.0.1:{PORT}",
        width=1280,
        height=820,
        min_size=(900, 600),
        text_select=True,
        js_api=ModBoxApi(),
    )
    _g_window = window

    webview.start(private_mode=False)
