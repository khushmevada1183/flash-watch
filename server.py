"""Local bridge: serves web/ and talks to the watch through this PC's Bluetooth.

    python server.py             this PC only: http://localhost:8000
    python server.py --connect   connect to the watch immediately on startup
    python server.py --lan       any phone/browser on your Wi-Fi (prints a URL with a token)

Works on Linux (BlueZ via D-Bus/GLib) and Windows/macOS (via bleak).
No browser Bluetooth support needed: Chrome, Edge, Brave, Safari, Firefox all work
because the PC holds the Bluetooth link.
"""
import asyncio
import base64
import json
import os
import secrets
import socket
import struct
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
PORT = int(os.environ.get("PORT", 8000))
LAN = "--lan" in sys.argv
AUTO_CONNECT = "--connect" in sys.argv
TOKEN = secrets.token_urlsafe(12) if LAN else None

MAC = os.environ.get("WATCH_MAC", "08:7C:85:03:12:0F")
TX_UUID = "0000b002-0000-1000-8000-00805f9b34fb"
RX_UUID = "0000b001-0000-1000-8000-00805f9b34fb"
BAT_UUID = "00002a19-0000-1000-8000-00805f9b34fb"

# Hard allowlist (cmd, dataType). Reset(118), shutdown(119), OTA(201/202),
# pairing/bond, deletes etc. can never go out. 4 = ACK, any type.
# 131/132 = custom photo watch face upload/info, 23 = hardware LCD info, 26 = QR code slot, 3 = battery read.
ALLOWED = {(3, 2), (3, 3), (1, 11), (1, 104), (1, 107), (3, 4), (3, 5), (1, 109), (1, 115), (1, 127), (3, 23), (3, 132), (1, 131), (1, 26)}

events, lock = [], threading.Lock()
telemetry = {
    "firmware": None,
    "battery": None,
    "sport": None,
    "hardware": {"width": 240, "height": 240, "rgb": 0},
    "watchface_info": None,
    "watchface": {"uploading": False, "progress": 0, "offset": 0, "total": 0, "status": "idle", "error": None},
}


def pages(cmd, dtype, data=b"", n=0, ack_status=None):
    """20-byte pages: head [0,devType 1,pages,N,cmd,type,0,0,len LE,10 data] + [k, 19 data]."""
    if cmd != 4 and (cmd, dtype) not in ALLOWED:
        raise ValueError(f"blocked cmd={cmd} type={dtype}")
    head = bytearray(20)
    head[1], head[3], head[4], head[5] = 1, n, cmd, dtype
    if ack_status is not None:
        head[8], head[10] = 1, ack_status
        return [bytes(head)]
    rest = data[10:]
    count = -(-len(rest) // 19)
    if count > 255:
        raise ValueError("payload too long")
    head[2] = count
    head[8:10] = len(data).to_bytes(2, "little")
    head[10:10 + min(10, len(data))] = data[:10]
    out = [bytes(head)]
    for i in range(count):
        chunk = rest[i * 19:(i + 1) * 19]
        out.append(bytes([i + 1]) + chunk + bytes(19 - len(chunk)))
    return out


def cut(text, limit):
    if len(text.encode()) <= limit:
        return text.encode()
    while len((text + "...").encode()) > limit:
        text = text[:-1]
    return (text + "...").encode()


def notice(title, body, kind=2):
    name = cut(title, 52)
    content = cut(body, 150 - (len(name) + 2) - 8)
    return (int(time.time()).to_bytes(4, "little") + bytes([kind, 2])
            + bytes([1, len(name)]) + name + bytes([2, len(content)]) + content)


def timesync(fmt_24h=False):
    off = -time.altzone if time.localtime().tm_isdst else -time.timezone
    # K6_CESyncTime byte 8: bit0 = 0 (12-hour), 1 (24-hour); bit1 = month/day order
    flag = b"\x01" if fmt_24h else b"\x00"
    return int(time.time()).to_bytes(4, "little") + off.to_bytes(4, "little", signed=True) + flag


def decode(dtype, data):
    if dtype == 2 and len(data) >= 6:
        fw = ".".join(str(x) for x in data[1:6])
        telemetry["firmware"] = fw
        return {"firmware": fw}
    if dtype == 3 and data:
        telemetry["battery"] = data[0]
        return {"battery": data[0]}
    if dtype == 9 and len(data) >= 3:
        # K6_MixInfoStruct DEV_SYNC: u16 total_len-2 | u8 count | { u16 item_len | u8 sub_type | sub_data }*
        merged = {}
        pos, count = 3, data[2]
        for _ in range(count):
            if pos + 3 > len(data):
                break
            item_len = int.from_bytes(data[pos:pos + 2], "little")
            sub_type = data[pos + 2]
            if item_len < 3 or pos + item_len > len(data):
                break
            sub_data = data[pos + 3:pos + item_len]
            merged.update(decode(sub_type, sub_data))
            pos += item_len
        return merged
    if dtype == 11 and data:
        return {"find_phone": bool(data[0])}
    if dtype == 23 and len(data) >= 5:
        w = int.from_bytes(data[0:2], "little") or 240
        h = int.from_bytes(data[2:4], "little") or 240
        rgb = data[4]
        telemetry["hardware"] = {"width": w, "height": h, "rgb": rgb}
        return {"hardware": telemetry["hardware"]}
    if dtype == 132 and len(data) >= 17:
        wf_info = {
            "index": data[0],
            "time_pos": data[1],
            "time_up": data[2],
            "time_down": data[3],
            "color": int.from_bytes(data[4:6], "little"),
            "picture": data[6],
            "all_len": int.from_bytes(data[9:13], "little"),
            "current_pos": int.from_bytes(data[13:17], "little"),
        }
        telemetry["watchface_info"] = wf_info
        return {"watchface_info": wf_info}
    if dtype in (4, 5) and len(data) >= 23:
        records = []
        for i in range(3, len(data) - 19, 20):
            start_time, steps, dist_raw, kcal_raw, dur_raw = struct.unpack_from("<IIIII", data, i)
            rec = {
                "startTime": start_time,
                "steps": steps,
                "distance": dist_raw & 0xFFFFFF,
                "calories": kcal_raw & 0xFFFFFF,
                "duration": dur_raw & 0xFFFFFF,
            }
            records.append(rec)
        if records:
            non_zero = [r for r in records if r["steps"] > 0 or r["distance"] > 0 or r["calories"] > 0]
            best = non_zero[-1] if non_zero else records[-1]
            if non_zero or telemetry["sport"] is None:
                telemetry["sport"] = best
            return {"sport": best, "records": records}
    return {}


COMMANDS = {
    "info": lambda **_: pages(3, 2),
    "battery": lambda **_: pages(3, 3),
    "hwinfo": lambda **_: pages(3, 23),
    "wfinfo": lambda **_: pages(3, 132),
    "find": lambda **_: pages(1, 11, b"\x01"),
    "time": lambda format="12h", **_: pages(1, 104, timesync(str(format).lower() in ("24h", "24", "true", "1"))),
    "notify": lambda title="", body="", kind=2, **_: pages(1, 107, notice(title, body, int(kind))),
    "sport": lambda **_: pages(1, 109, b"\x01") + pages(3, 4),
    "dnd": lambda on=True, startH=0, startM=0, endH=23, endM=59, **_: pages(
        1, 115, bytes([1 if on else 0, 1, int(startH) & 255, int(startM) & 255, int(endH) & 255, int(endM) & 255])
    ),
    "raise": lambda on=True, startH=0, startM=0, endH=23, endM=59, **_: pages(
        1, 127, bytes([1 if on else 0, int(startH) & 255, int(startM) & 255, int(endH) & 255, int(endM) & 255])
    ),
}


def record(ev):
    with lock:
        events.append(ev)
        del events[:-500]
    print(ev, flush=True)


BACKEND = None
try:
    from gi.repository import GLib  # type: ignore

    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "cli"))
    import flash as _flash  # noqa: E402

    BACKEND = "bluez"
    watch = _flash.Watch(on_event=record)

    def run_ble(fn):
        done, box = threading.Event(), {}

        def run():
            try:
                box["ok"] = fn()
            except Exception as e:
                box["err"] = str(e)
            done.set()
            return False

        GLib.idle_add(run)
        done.wait(30)
        if "err" in box:
            raise RuntimeError(box["err"])
        return box.get("ok")

    def ensure_connected():
        if not (watch.connected() and watch.tx):
            watch.connect()

    def connect_watch():
        run_ble(ensure_connected)

    def read_battery_watch():
        run_ble(lambda: (ensure_connected(), watch.write(pages(3, 3))))
        return telemetry["battery"]

    def disconnect_watch():
        pass

    def send_command(name, kw):
        run_ble(lambda: (ensure_connected(), watch.write(COMMANDS[name](**kw))))

    def is_connected():
        return watch.connected()

    def run_mainloop():
        GLib.MainLoop().run()

except ImportError:
    from bleak import BleakClient, BleakScanner

    BACKEND = "bleak"

    class BleakWatch:
        def __init__(self, on_event=print):
            self.on_event = on_event
            self.client = None
            self.buf = None
            self.loop = asyncio.new_event_loop()
            self._write_lock = None
            self._ack_events = {}
            self._wf_cancel = False
            self._thread = threading.Thread(target=self._run_loop, daemon=True)
            self._thread.start()

        def _run_loop(self):
            asyncio.set_event_loop(self.loop)
            self._write_lock = asyncio.Lock()
            self.loop.run_forever()

        def call(self, coro, timeout=30):
            fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
            return fut.result(timeout=timeout)

        def connected(self):
            return bool(self.client and self.client.is_connected)

        async def _connect(self):
            if self.client and self.client.is_connected:
                return
            device = await BleakScanner.find_device_by_address(MAC, timeout=10.0)
            if device is None:
                devices = await BleakScanner.discover(timeout=8.0)
                for d in devices:
                    if (d.name or "").upper().startswith("FLASH"):
                        device = d
                        break
            if device is None:
                raise RuntimeError(f"Watch {MAC} (FLASH) not found nearby. Make sure it's awake and not connected to another device.")
            self.client = BleakClient(device, disconnected_callback=self._on_disconnect)
            await self.client.connect(timeout=15.0)
            await self.client.start_notify(RX_UUID, self._on_notify)
            await self._read_gatt_battery()
            self.on_event({"info": f"Connected to {device.name or 'FLASH'} ({device.address})"})

        async def _read_gatt_battery(self):
            try:
                if self.client and self.client.is_connected:
                    raw = await self.client.read_gatt_char(BAT_UUID)
                    if raw:
                        pct = int(raw[0])
                        if 0 <= pct <= 100:
                            telemetry["battery"] = pct
                            self.on_event({"battery": pct})
                            return pct
            except Exception:
                pass
            return None

        def _on_disconnect(self, _client):
            self.on_event({"info": "Watch disconnected"})

        async def _disconnect(self):
            if self.client and self.client.is_connected:
                await self.client.disconnect()

        async def _write(self, pkts):
            async with self._write_lock:
                if not (self.client and self.client.is_connected):
                    await self._connect()
                for p in pkts:
                    self.on_event({"dir": "->", "hex": p.hex(" ")})
                    await self.client.write_gatt_char(TX_UUID, p, response=True)
                    await asyncio.sleep(0.03)

        def _on_notify(self, _sender, data: bytearray):
            v = bytes(data)
            self.on_event({"dir": "<-", "hex": v.hex(" ")})
            if not v:
                return
            if v[0] != 0:
                if self.buf:
                    self.buf["data"] += v[1:]
                    if len(self.buf["data"]) >= self.buf["len"]:
                        self._done()
                return
            cmd, dtype = v[4] & 0x0F, v[5]
            if cmd == 4:
                status = v[10]
                ok = status == 1
                self.on_event({"ack": dtype, "ok": ok, "status": status})
                waiter = self._ack_events.get(dtype)
                if waiter is not None:
                    waiter["ok"] = ok
                    waiter["status"] = status
                    waiter["ev"].set()
                return
            self.buf = {
                "cmd": cmd,
                "type": dtype,
                "n": v[3],
                "len": int.from_bytes(v[8:10], "little"),
                "data": bytearray(v[10:]),
            }
            if v[2] == 0 or len(self.buf["data"]) >= self.buf["len"]:
                self._done()

        def _done(self):
            b, self.buf = self.buf, None
            data = bytes(b["data"][:b["len"]])
            ack_pkts = pages(4, b["type"], n=b["n"], ack_status=1)
            asyncio.run_coroutine_threadsafe(self._write(ack_pkts), self.loop)
            decoded = decode(b["type"], data)
            self.on_event({"type": b["type"], "data": data.hex(" "), **decoded})
            waiter = self._ack_events.get(("data", b["type"]))
            if waiter is not None:
                waiter["ok"] = True
                waiter["ev"].set()

        async def _upload_watchface(self, raw_bytes: bytes, chunk_size: int = 200):
            total = len(raw_bytes)
            self._wf_cancel = False
            telemetry["watchface"] = {
                "uploading": True, "progress": 0, "offset": 0, "total": total, "status": "handshake", "error": None
            }
            try:
                if not (self.client and self.client.is_connected):
                    await self._connect()

                # Step 1: Query WATCHFACE_INFO (REQUEST 132) as FileTransControl.obtainFileSendStatus() does
                ev132 = asyncio.Event()
                self._ack_events[("data", 132)] = {"ev": ev132, "ok": False}
                await self._write(pages(3, 132))
                try:
                    await asyncio.wait_for(ev132.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    pass
                finally:
                    self._ack_events.pop(("data", 132), None)

                # Step 2: Stream 200-byte chunks via SEND 131 (cmd=2 photo watchface), waiting for ACK each chunk
                telemetry["watchface"]["status"] = "uploading"
                offset = 0
                while offset < total:
                    if self._wf_cancel:
                        telemetry["watchface"] = {
                            "uploading": False, "progress": 0, "offset": offset, "total": total, "status": "cancelled", "error": None
                        }
                        self.on_event({"info": "Watch face upload cancelled"})
                        return
                    chunk = raw_bytes[offset:offset + chunk_size]
                    payload = bytes([2]) + total.to_bytes(4, "little") + offset.to_bytes(4, "little") + chunk
                    pkts = pages(1, 131, payload)

                    acked = False
                    for attempt in range(4):
                        ev = asyncio.Event()
                        self._ack_events[131] = {"ev": ev, "ok": False}
                        try:
                            async with self._write_lock:
                                for p in pkts:
                                    await self.client.write_gatt_char(TX_UUID, p, response=True)
                                    await asyncio.sleep(0.012)
                            await asyncio.wait_for(ev.wait(), timeout=5.0)
                            if self._ack_events[131]["ok"]:
                                acked = True
                                break
                        except asyncio.TimeoutError:
                            pass
                        finally:
                            self._ack_events.pop(131, None)
                        await asyncio.sleep(0.25)

                    if not acked:
                        raise RuntimeError(f"Watch did not ACK chunk at offset {offset}/{total}")

                    offset += len(chunk)
                    pct = min(100, int((offset * 100) / total))
                    telemetry["watchface"]["offset"] = offset
                    telemetry["watchface"]["progress"] = pct

                telemetry["watchface"] = {
                    "uploading": False, "progress": 100, "offset": total, "total": total, "status": "done", "error": None
                }
                self.on_event({"info": f"Custom photo watch face uploaded ({total} bytes)"})
            except Exception as e:
                telemetry["watchface"] = {
                    "uploading": False, "progress": telemetry["watchface"]["progress"],
                    "offset": telemetry["watchface"]["offset"], "total": total, "status": "error", "error": str(e)
                }
                self.on_event({"info": f"Watch face upload error: {e}"})

    watch = BleakWatch(on_event=record)

    def start_watchface_upload(raw_bytes: bytes, chunk_size: int = 200):
        if telemetry["watchface"]["uploading"]:
            raise RuntimeError("A watch face upload is already in progress")
        asyncio.run_coroutine_threadsafe(watch._upload_watchface(raw_bytes, chunk_size), watch.loop)

    def cancel_watchface_upload():
        watch._wf_cancel = True

    def send_qr_native(index: int, qr_type: int, name: str, content: str):
        """Exact K6_DATA_TYPE_QR_CODE_INFO + sendQRInfo (type 26) chunked transfer."""
        name_b = name.encode("utf-8")[:20].ljust(20, b"\x00")
        content_b = content.encode("utf-8")
        item = bytes([index & 255, qr_type & 255]) + name_b + len(content_b).to_bytes(2, "little") + content_b
        total = len(item)

        async def _send():
            if not (watch.client and watch.client.is_connected):
                await watch._connect()
            offset = 0
            chunk_size = 200
            while offset < total:
                chunk = item[offset:offset + chunk_size]
                # K6SendDataManager.sendQRInfo: u16LE total | u16LE offset | u16LE chunk_len | chunk
                payload = (
                    total.to_bytes(2, "little")
                    + offset.to_bytes(2, "little")
                    + len(chunk).to_bytes(2, "little")
                    + chunk
                )
                ev = asyncio.Event()
                watch._ack_events[26] = {"ev": ev, "ok": False, "status": None}
                try:
                    await watch._write(pages(1, 26, payload))
                    await asyncio.wait_for(ev.wait(), timeout=5.0)
                    if not watch._ack_events[26]["ok"]:
                        st = watch._ack_events[26].get("status")
                        if st == 3:
                            raise RuntimeError("Native QR Slot (type 26) is not supported by this boAt FLASH firmware (status 3) — use Scannable QR Watch Face (type 131) instead.")
                        raise RuntimeError(f"Watch rejected QR packet (type 26, status {st}) at offset {offset}")
                finally:
                    watch._ack_events.pop(26, None)
                offset += len(chunk)
            watch.on_event({"info": f"QR slot {index} ({name}) sent via type 26 ({total} B)"})

        watch.call(_send(), timeout=30)

    def connect_watch():
        watch.call(watch._connect(), timeout=30)

    def read_battery_watch():
        async def _bat():
            if not (watch.client and watch.client.is_connected):
                await watch._connect()
            pct = await watch._read_gatt_battery()
            if pct is None:
                await watch._write(pages(3, 3))
            return telemetry["battery"]
        return watch.call(_bat(), timeout=15)

    def disconnect_watch():
        watch.call(watch._disconnect(), timeout=15)

    def send_command(name, kw):
        pkts = COMMANDS[name](**kw)
        watch.call(watch._write(pkts), timeout=30)

    def is_connected():
        return watch.connected()

    def run_mainloop():
        while True:
            time.sleep(1)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=WEB, **kw)

    def reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def authed(self):
        if TOKEN and not secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN):
            self.reply(403, {"error": "bad token: open the exact URL server.py printed"})
            return False
        return True

    def do_GET(self):
        if self.path.startswith("/api/") and not self.authed():
            return
        if self.path.startswith("/api/events"):
            since = int(self.path.partition("since=")[2] or 0)
            with lock:
                total = len(events)
                return self.reply(200, {"next": total, "events": events[since:] if since <= total else events})
        if self.path == "/api/status":
            return self.reply(200, {
                "bridge": True,
                "backend": BACKEND,
                "mac": MAC,
                "connected": is_connected(),
                "firmware": telemetry["firmware"],
                "battery": telemetry["battery"],
                "sport": telemetry["sport"],
                "hardware": telemetry["hardware"],
                "watchface_info": telemetry["watchface_info"],
                "watchface": telemetry["watchface"],
            })
        return super().do_GET()

    def do_POST(self):
        if not self.authed():
            return
        name = self.path.removeprefix("/api/")
        try:
            if name == "connect":
                connect_watch()
                return self.reply(200, {"connected": True})
            if name == "disconnect":
                disconnect_watch()
                return self.reply(200, {"connected": False})
            if name == "battery":
                pct = read_battery_watch()
                return self.reply(200, {"battery": pct})
            if name == "watchface":
                kw = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                b64 = kw.get("bin_b64") or ""
                if not b64:
                    return self.reply(400, {"error": "missing bin_b64"})
                raw = base64.b64decode(b64)
                if len(raw) < 6 or raw[5] not in (1, 2):
                    return self.reply(400, {"error": "invalid custom photo watch face binary"})
                start_watchface_upload(raw, int(kw.get("chunk_size", 200)))
                return self.reply(200, {"started": True, "total": len(raw)})
            if name == "watchface/cancel":
                cancel_watchface_upload()
                return self.reply(200, {"cancelled": True})
            if name == "qr-matrix":
                import qrcode
                kw = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                text = (kw.get("text") or "").strip()
                if not text:
                    return self.reply(400, {"error": "missing QR text"})
                qr = qrcode.QRCode(
                    error_correction=qrcode.constants.ERROR_CORRECT_M,
                    border=2,
                )
                qr.add_data(text)
                qr.make(fit=True)
                matrix = [[1 if cell else 0 for cell in row] for row in qr.get_matrix()]
                return self.reply(200, {"size": len(matrix), "matrix": matrix})
            if name == "qr":
                kw = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                content = (kw.get("content") or "").strip()
                if not content:
                    return self.reply(400, {"error": "missing QR content"})
                send_qr_native(
                    int(kw.get("index", 0)),
                    int(kw.get("qrType", 15)),
                    str(kw.get("name") or "UPI Pay"),
                    content,
                )
                return self.reply(200, {"sent": "qr"})
            if name not in COMMANDS:
                return self.reply(404, {"error": "unknown command"})
            kw = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            send_command(name, kw)
            return self.reply(200, {"sent": name})
        except Exception as e:
            return self.reply(500, {"error": str(e)})

    def log_message(self, *_):
        pass


def main():
    srv = ThreadingHTTPServer(("0.0.0.0" if LAN else "127.0.0.1", PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    if LAN:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
        print(f"open on any device on this Wi-Fi: http://{ip}:{PORT}/?t={TOKEN}  (backend={BACKEND})", flush=True)
    else:
        print(f"open http://localhost:{PORT}  (watch {MAC}, backend={BACKEND})", flush=True)

    if AUTO_CONNECT:
        try:
            print(f"connecting to {MAC}...", flush=True)
            connect_watch()
            send_command("time", {})
            send_command("info", {})
            print("CONNECTED AND SYNCED", flush=True)
        except Exception as e:
            print(f"auto-connect failed: {e}", flush=True)

    try:
        run_mainloop()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
