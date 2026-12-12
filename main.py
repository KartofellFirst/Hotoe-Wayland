import base64
import fcntl
import json
import math
import mimetypes
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import zmq
from PySide6.QtCore import QFile, QIODevice, QObject, QSocketNotifier, QStandardPaths, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QGuiApplication, QRegion
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickWindow
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineQuick import QtWebEngineQuick

HERE = Path(__file__).resolve().parent
BUS_ADDR = "ipc://hotoe-bus.ipc"

NOTHING = QRegion(-1, -1, 1, 1)

SHIM = """
(() => {
  const queue = [];
  let bridge = null;
  window.webkit = window.webkit || {};
  window.webkit.messageHandlers = { busMessage: {
    postMessage(msg) {
      msg = String(msg);
      bridge ? bridge.post(msg) : queue.push(msg);
    }
  }};
  new QWebChannel(qt.webChannelTransport, channel => {
    bridge = channel.objects.bridge;
    queue.splice(0).forEach(m => bridge.post(m));
  });
})();
"""


def shim_source():
    f = QFile(":/qtwebchannel/qwebchannel.js")
    if not f.open(QIODevice.OpenModeFlag.ReadOnly):
        sys.exit("qwebchannel.js not found in Qt resources")
    return bytes(f.readAll()).decode("utf-8") + "\n" + SHIM


class Engine(QObject):
    script = Signal(str)
    control = Signal(object)

    def __init__(self):
        super().__init__()
        self.window = None
        self.pub_lock = threading.Lock()
        self.storage_lock = threading.RLock()
        self.frames = {} # id -> {"app_id", "model", "dir", "rects"}, in z-order
        self.next_frame = 1
        self.active = None
        self.registry = None
        self.control.connect(self.on_control)

    # ===== frames =====
    def add_frame(self, folder):
        folder = os.path.abspath(folder)
        page = os.path.join(folder, "execute", "hotoe-execute.html")
        if not os.path.isfile(page):
            raise FileNotFoundError(f"not a built app: {folder}")
        manifest = read_manifest(folder)
        frame = self.next_frame
        self.next_frame += 1
        self.frames[frame] = {"app_id": manifest.get("id", "com.github.random-app"), "model": manifest.get("model", "independent"), "dir": folder, "rects": []}
        url = QUrl.fromLocalFile(page).toString()
        self.script.emit(f"hotoe.add({frame}, {json.dumps(url)});")
        self.publish_registry()
        return frame

    def close_frame(self, frame):
        info = self.frames.get(frame)
        if info is None:
            return
        if info["model"] != "lightweight":
            QGuiApplication.quit()
            return
        del self.frames[frame]
        if self.active == frame:
            self.active = None
        self.script.emit(f"hotoe.remove({frame});")
        self.apply_mask()
        self.publish_registry()
        if not self.frames:
            QGuiApplication.quit()

    def publish_registry(self):
        if self.registry is None:
            return
        handle, info = self.registry
        info["frames"] = [{"frame": k, "id": v["app_id"], "model": v["model"], "dir": v["dir"]} for k, v in self.frames.items()]
        handle.seek(0)
        handle.truncate()
        json.dump(info, handle)
        handle.flush()

    def setup_control(self, path): # CLI
        sock = self.context.socket(zmq.REP)
        sock.bind(f"ipc://{path}")
        threading.Thread(target=self._control_loop, args=(sock,), daemon=True).start()

    def _control_loop(self, sock):
        while True:
            try:
                request = {"data": sock.recv_json(), "done": threading.Event(), "reply": None}
            except ValueError:
                sock.send_json({"ok": False, "error": "bad request"})
                continue
            self.control.emit(request)  # handled on the Qt main thread
            request["done"].wait(5)
            sock.send_json(request["reply"] or {"ok": False, "error": "engine is busy"})

    @Slot(object)
    def on_control(self, request):
        try:
            data = request["data"]
            if data["cmd"] == "open":
                request["reply"] = {"ok": True, "frame": self.add_frame(data["dir"])}
            elif data["cmd"] == "close":
                targets = [k for k, v in self.frames.items() if v["app_id"] == data["id"]]
                request["reply"] = {"ok": bool(targets), "closed": len(targets)}
                QTimer.singleShot(100, lambda: [self.close_frame(k) for k in targets])
            else:
                request["reply"] = {"ok": False, "error": "unknown command"}
        except Exception as e:
            request["reply"] = {"ok": False, "error": str(e)}
        finally:
            request["done"].set()

    @Slot(float, float)
    def pointer(self, x, y):
        target = None
        for frame, info in reversed(list(self.frames.items())):
            if any(rx <= x < rx + w and ry <= y < ry + h for rx, ry, w, h in info["rects"]):
                target = frame
                break
        self.activate(target)

    def activate(self, frame):
        if frame == self.active:
            return
        previous, self.active = self.active, frame
        self.script.emit(f"hotoe.activate({json.dumps(frame)});")
        if previous in self.frames:
            self.call_event_js("focusEvent", "false", previous)
        if frame is not None:
            self.call_event_js("focusEvent", "true", frame)

    # ===== fx API =====

    def setup_message_bus(self):
        self.context = ctx = zmq.Context()
        self.pub_socket = ctx.socket(zmq.PUB)
        self.pub_socket.bind(BUS_ADDR)
        self.sub_socket = ctx.socket(zmq.SUB)
        self.sub_socket.connect(BUS_ADDR)
        self.sub_socket.setsockopt_string(zmq.SUBSCRIBE, "")
        self.xpub = ctx.socket(zmq.XPUB)
        self.xpub.bind("ipc://sub.ipc")
        self.xsub = ctx.socket(zmq.XSUB)
        self.xsub.bind("ipc://pub.ipc")
        self.xsub.send(b"\x01")
        threading.Thread(target=self._forward, daemon=True).start()
        threading.Thread(target=self._listen, daemon=True).start()
        print("Local message buses running on ipc://pub.ipc and ipc://sub.ipc")

    def _forward(self):
        while True:
            msg = self.xsub.recv()
            with self.pub_lock:
                self.pub_socket.send(msg)

    def _listen(self):
        while True:
            try:
                message = self.sub_socket.recv_string()
                data = json.loads(message)
                print(f"[BUS RECEIVED] {data}")
                self.xpub.send_string(message)
                self.call_event_js("busMessage", data)
            except Exception as e:
                print(f"Message listener error: {e}")

    #> JS to ENGINE <#
    @Slot(str)
    def post(self, message):
        try:
            envelope = json.loads(message)
            frame, raw = envelope["frame"], envelope["msg"]
            if frame not in self.frames:
                return
            data = json.loads(raw)
            if isinstance(data, dict) and "fxAPICall" in data:
                self.api(frame, data["fxAPICall"])
            else:
                with self.pub_lock:
                    self.pub_socket.send_string(json.dumps(data))
        except Exception as e:
            print(f"webview message error: {e}")

    def api(self, frame, data):
        base = self.frames[frame]["dir"]
        if "SIRs" in data:
            self.set_regions(frame, data["SIRs"])
        elif "CLOSE" in data:
            self.close_frame(frame)
        elif "BROWSE" in data:
            QDesktopServices.openUrl(QUrl(data["BROWSE"]))
        elif "STORE" in data:
            item = data["STORE"]
            with self.storage_lock:
                store = self.load_storage()
                store["cache"][item["key"]] = item.get("data")
                self.save_storage(store)
        elif "action" in data and "callId" in data:
            args = (frame, base, data["action"], data["callId"], data.get("payload") or {})
            threading.Thread(target=self.run_action, args=args, daemon=True).start()

    def set_regions(self, frame, rects):
        if self.window is None:
            return
        clean = []
        for rect in rects:
            try:
                x, y, w, h = rect
                x0, y0 = max(0, math.floor(x)), max(0, math.floor(y))
                x1 = min(self.window.width(), math.ceil(x + w))
                y1 = min(self.window.height(), math.ceil(y + h))
            except (TypeError, ValueError, OverflowError):
                continue
            if x1 > x0 and y1 > y0:
                clean.append((x0, y0, x1 - x0, y1 - y0))
        self.frames[frame]["rects"] = clean
        self.apply_mask()

    def apply_mask(self):
        region = QRegion()
        for info in self.frames.values():
            for rect in info["rects"]:
                region += QRegion(*rect)
        self.window.setMask(NOTHING if region.isEmpty() else region)
        self.window.update()

    def run_action(self, frame, base, action, call_id, payload):
        try:
            handler = getattr(self, f"fx_{action}", None)
            if handler is None:
                raise ValueError(f"action '{action}' is not supported by this engine")
            # relative paths and commands belong to the calling app's folder
            for key in ("filePath", "dirPath"):
                if payload.get(key):
                    payload[key] = resolve_path(payload[key], base)
            payload["cwd"] = base
            self.resolve(frame, call_id, result=handler(payload))
        except subprocess.TimeoutExpired as e:
            self.resolve(frame, call_id, error=f"Execution thread has timed out after {int(e.timeout * 1000)}ms")
        except Exception as e:
            self.resolve(frame, call_id, error=str(e) or type(e).__name__)

    def fx_readFile(self, p):
        path = resolve_path(p.get("filePath"))
        if not path or not os.path.exists(path):
            raise FileNotFoundError(f"File not found: {path}")
        mime, _ = mimetypes.guess_type(path)
        if mime and (mime.startswith("text/") or mime in ("application/json", "application/javascript")):
            with open(path, "r", encoding="utf-8") as f:
                return {"type": "text", "mime": mime, "content": f.read()}
        with open(path, "rb") as f:
            encoded = base64.b64encode(f.read()).decode("ascii")
        mime = mime or "application/octet-stream"
        return {"type": "binary", "mime": mime, "encoded": encoded,
                "content": f"data:{mime};base64,{encoded}"}

    def fx_writeFile(self, p):
        path = resolve_path(p.get("filePath"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        content = p.get("content", "")
        if p.get("isBase64"):
            with open(path, "wb") as f:
                f.write(base64.b64decode(content))
        else:
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
        return {"success": True, "path": path}

    def fx_removeFile(self, p):
        path = resolve_path(p.get("filePath"))
        if not path or not os.path.exists(path):
            raise FileNotFoundError("File does not exist")
        os.remove(path)
        return {"success": True}

    def fx_scanDirectory(self, p):
        path = resolve_path(p.get("dirPath"))
        if not path or not os.path.isdir(path):
            raise NotADirectoryError(f"Directory not found: {path}")
        with os.scandir(path) as entries:
            items = [{"name": e.name, "path": e.path, "isDir": e.is_dir(),
                      "size": e.stat().st_size if e.is_file() else 0} for e in entries]
        return {"directory": path, "items": items}

    def fx_execute(self, p):
        cmd = p["cmd"]
        if p.get("daemon"):
            proc = subprocess.Popen(cmd, shell=isinstance(cmd, str), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    start_new_session=True, cwd=p.get("cwd"))
            with self.storage_lock:
                store = self.load_storage()
                store["daemons"].append(proc.pid)
                self.save_storage(store)
            return proc.pid
        timeout = p.get("timeout", 30000)
        proc = subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True, text=True,
                              timeout=timeout / 1000 if timeout else None, cwd=p.get("cwd"))
        return {"stdout": proc.stdout, "stderr": proc.stderr, "exitCode": proc.returncode}

    def fx_killDaemon(self, p):
        pid = int(p["id"])
        if pid <= 1:
            raise ValueError("bad pid")
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
        with self.storage_lock:
            store = self.load_storage()
            if pid in store["daemons"]:
                store["daemons"].remove(pid)
                self.save_storage(store)
        return "Job done"

    def fx_getDaemons(self, p):
        with self.storage_lock:
            return self.load_storage()["daemons"]

    def fx_getKeyValues(self, p):
        with self.storage_lock:
            return list(self.load_storage()["cache"])

    def fx_getValueFromCache(self, p):
        with self.storage_lock:
            return self.load_storage()["cache"].get(p["key"])

    def fx_deleteFromCache(self, p):
        with self.storage_lock:
            store = self.load_storage()
            store["cache"].pop(p["key"], None)
            self.save_storage(store)
        return True

    # ===== storage =====
    def storage_path(self):
        base = os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache"))
        return os.path.join(base, "hotoe", "storage.json")

    def load_storage(self):
        try:
            with open(self.storage_path()) as f:
                return json.load(f)
        except FileNotFoundError:
            return {"daemons": [], "cache": {}}

    def save_storage(self, store):
        path = self.storage_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(store, f)

    #> ENGINE to JS <#
    def send_js(self, frame, packet):
        self.script.emit(f"hotoe.send({json.dumps(frame)}, {json.dumps(packet)});")

    def call_event_js(self, name, detail, frame=None):
        self.send_js(frame, {"event": name, "detail": detail})

    def resolve(self, frame, call_id, error=None, result=None):
        self.send_js(frame, {"resolve": call_id, "error": error, "result": result})

    @Slot()
    def pageLoaded(self):
        if not self.frames:
            self.add_frame(os.getcwd())

    @Slot(bool)
    def hover(self, inside):
        if not inside:
            self.activate(None)


def read_manifest(folder):
    with open(os.path.join(folder, "manifest.json")) as f:
        return json.load(f)


def resolve_path(path, base=None):
    if not path:
        return path
    loc = QStandardPaths.StandardLocation
    shortcuts = {
        "$DOWNLOADS": loc.DownloadLocation, "$DOCUMENTS": loc.DocumentsLocation,
        "$DESKTOP": loc.DesktopLocation, "$MUSIC": loc.MusicLocation,
        "$PICTURES": loc.PicturesLocation, "$VIDEOS": loc.MoviesLocation,
        "$CONFIG": loc.GenericConfigLocation, "$DATA": loc.GenericDataLocation,
        "$CACHE": loc.GenericCacheLocation, "$HOME": loc.HomeLocation,
    }
    for key, location in shortcuts.items():
        if path.upper().startswith(key):
            path = QStandardPaths.writableLocation(location) + path[len(key):]
            break
    return os.path.abspath(os.path.join(base or os.getcwd(), os.path.expanduser(path)))


def register(app_id):
    base = os.environ.get("XDG_RUNTIME_DIR") or os.path.expanduser("~/.cache")
    folder = os.path.join(base, "hotoe", "apps")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{os.getpid()}.json")
    ctl = os.path.join(base, "hotoe", f"{os.getpid()}.ipc")
    info = {"id": app_id, "pid": os.getpid(), "dir": os.getcwd(), "ctl": ctl, "started": time.time(), "frames": []}
    handle = open(path + ".tmp", "w")
    fcntl.flock(handle, fcntl.LOCK_EX)
    json.dump(info, handle)
    handle.flush()
    os.replace(path + ".tmp", path)
    return path, handle, info


def quit_on_signals(app):
    reader, writer = socket.socketpair()
    reader.setblocking(False)
    writer.setblocking(False)
    signal.set_wakeup_fd(writer.fileno())
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: app.quit())
    notifier = QSocketNotifier(reader.fileno(), QSocketNotifier.Type.Read, app)
    notifier.activated.connect(lambda *_: reader.recv(64))
    return reader, writer


def main():
    with open("manifest.json") as f:
        manifest = json.load(f)
    app_id = manifest.get("id", "com.github.random-app")
    if manifest.get("debug"):
        os.environ.setdefault("QTWEBENGINE_REMOTE_DEBUGGING", "127.0.0.1:9222")
        os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--remote-allow-origins=*")
        print("devtools: open http://127.0.0.1:9222 in Chromium")

    QtWebEngineQuick.initialize()
    app = QGuiApplication(sys.argv)
    app.setApplicationName(app_id)
    sockets = quit_on_signals(app)

    bridge = Engine()
    bridge.setup_message_bus()
    qml = QQmlApplicationEngine()
    ctx = qml.rootContext()
    ctx.setContextProperty("bridge", bridge)
    ctx.setContextProperty("appId", app_id)
    ctx.setContextProperty("shimSource", shim_source())
    ctx.setContextProperty("pageUrl", QUrl.fromLocalFile(str(HERE / "host.html")))
    qml.load(QUrl.fromLocalFile(str(HERE / "main.qml")))
    if not qml.rootObjects():
        sys.exit("QML failed to load, see errors above")

    bridge.window = qml.rootObjects()[0]
    bridge.window.setMask(NOTHING)
    entry, lock, info = register(app_id)
    bridge.registry = (lock, info)
    bridge.setup_control(info["ctl"])
    try:
        code = app.exec()
    finally:
        os.remove(entry)
        lock.close()
        if os.path.exists(info["ctl"]):
            os.remove(info["ctl"])
    del qml
    sys.exit(code)


if __name__ == "__main__":
    main()
