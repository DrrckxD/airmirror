"""Kontrol iPhone lewat kabel USB tanpa ESP32.

Memakai layanan sentuhan CoreDevice milik Apple (com.apple.coredevice.hid.universalhidservice)
lewat library pymobiledevice3 dan terowongan userspace (tidak butuh admin). Sentuhan bersifat ABSOLUT
(0..65535 di seluruh layar), jadi tidak perlu kalibrasi.

Antarmukanya sengaja sama dengan phonectl.MouseLink supaya overlay klik di airmirror.py bisa dipakai ulang:
press / drag_to / release / tap / scroll / home.
"""
import asyncio
import threading

MAXV = 65535
DOWN_UP_GAP = 0.05  # jeda antara contact dan release untuk tap


class UsbLink:
    def __init__(self, backend_factory=None):
        # backend_factory: async context manager yang menghasilkan objek berisi
        #   touch(down: bool, x, y), button_home(), version  (dipakai juga untuk tes)
        self._backend_factory = backend_factory or _pmd3_backend
        self.loop = None
        self.thread = None
        self.q = None
        self.stop_evt = None
        self.ready = threading.Event()
        self.error = None
        self.version = None
        self.phone_connected = False  # tersambung & siap menerima sentuhan
        self.port = "USB"
        self.last = (0.5, 0.5)
        self.dragging = False
        self.screen_w = 390.0  # hanya untuk rasio aspek overlay; sentuhan sendiri absolut
        self.screen_h = 844.0

    # ---------- siklus hidup ----------
    @property
    def usb_ok(self):
        return self.phone_connected

    @staticmethod
    def available():
        try:
            import pymobiledevice3  # noqa: F401
            return True
        except ImportError:
            return False

    def connect(self, timeout=60):
        """Buka terowongan + sesi sentuhan. Blokir sampai siap atau gagal (lempar RuntimeError)."""
        self.close()
        self.error = None
        self.ready.clear()
        self.thread = threading.Thread(target=self._thread_main, daemon=True)
        self.thread.start()
        if not self.ready.wait(timeout):
            self.close()
            raise RuntimeError("Timeout membuka sesi kabel. Cek iPhone terbuka kuncinya dan sudah Trust.")
        if self.error:
            raise RuntimeError(self.error)
        return self.version or "iPhone"

    def close(self):
        if self.loop and self.stop_evt:
            self.loop.call_soon_threadsafe(self.stop_evt.set)
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=5)
        self.thread = self.loop = self.q = self.stop_evt = None
        self.phone_connected = False

    def _thread_main(self):
        loop = asyncio.new_event_loop()
        self.loop = loop
        try:
            loop.run_until_complete(self._main())
        except Exception as e:  # noqa: BLE001
            self.error = self.error or _explain(e)
        finally:
            self.phone_connected = False
            self.ready.set()
            try:
                loop.close()
            except RuntimeError:
                pass

    async def _main(self):
        self.q = asyncio.Queue()
        self.stop_evt = asyncio.Event()
        async with self._backend_factory() as be:
            self.version = getattr(be, "version", None)
            self.phone_connected = True
            self.ready.set()
            sender = asyncio.create_task(self._sender(be))
            try:
                await self.stop_evt.wait()
            finally:
                sender.cancel()
                try:
                    await sender
                except asyncio.CancelledError:
                    pass

    async def _sender(self, be):
        """Kirim perintah berurutan; gerakan drag lama dibuang kalau antrean menumpuk."""
        while True:
            cmd = await self.q.get()
            if cmd[0] == "move":
                while not self.q.empty():  # ambil move terbaru, tapi jangan melewati down/up
                    nxt = self.q._queue[0]  # noqa: SLF001
                    if nxt[0] != "move":
                        break
                    cmd = self.q.get_nowait()
            try:
                if cmd[0] in ("down", "move"):
                    await be.touch(True, cmd[1], cmd[2])
                elif cmd[0] == "up":
                    await be.touch(False, cmd[1], cmd[2])
                elif cmd[0] == "sleep":
                    await asyncio.sleep(cmd[1])
                elif cmd[0] == "home":
                    await be.button_home()
            except Exception as e:  # noqa: BLE001
                self.error = _explain(e)

    def _put(self, *cmd):
        loop, q = self.loop, self.q
        if loop and q is not None:
            loop.call_soon_threadsafe(q.put_nowait, cmd)

    # ---------- API sama dengan MouseLink ----------
    @staticmethod
    def _xy(fx, fy):
        return (round(min(max(fx, 0.0), 1.0) * MAXV), round(min(max(fy, 0.0), 1.0) * MAXV))

    def home(self):
        """(MouseLink: homing kursor) Di mode kabel tidak ada drift, jadi tidak melakukan apa-apa."""

    def press(self, fx, fy):
        self.last = self._xy(fx, fy)
        self.dragging = True
        self._put("down", *self.last)

    def drag_to(self, fx, fy):
        self.last = self._xy(fx, fy)
        self._put("move", *self.last)

    def release(self):
        self.dragging = False
        self._put("up", *self.last)

    def tap(self, fx, fy):
        self.press(fx, fy)
        self._put("sleep", DOWN_UP_GAP)
        self.release()

    def scroll(self, n):
        """n > 0: scroll ke atas (jari geser ke bawah), n < 0: ke bawah."""
        steps = 8
        y0, y1 = (0.35, 0.65) if n > 0 else (0.65, 0.35)
        self._put("down", *self._xy(0.5, y0))
        for i in range(1, steps + 1):
            self._put("sleep", 0.012)
            self._put("move", *self._xy(0.5, y0 + (y1 - y0) * i / steps))
        self._put("up", *self._xy(0.5, y1))

    def press_home(self):
        self._put("home")


def _explain(e):
    msg = f"{type(e).__name__}: {e}"
    low = msg.lower()
    if "nodevice" in low or "no device" in low or "not found" in low:
        return "iPhone tidak ditemukan lewat USB. Colok kabel, buka kunci iPhone, dan tekan Trust."
    if "developer" in low and "mode" in low:
        return "Mode Developer belum aktif di iPhone (Settings > Privacy & Security > Developer Mode)."
    if "image" in low or "ddi" in low or "mount" in low:
        return "Developer Disk Image belum terpasang. Jalankan: py -m pymobiledevice3 mounter auto-mount"
    return msg


# ---------- backend asli (pymobiledevice3) ----------
class _Pmd3Backend:
    def __init__(self, hid, indigo, version):
        self.hid, self.indigo, self.version = hid, indigo, version

    async def touch(self, down, x, y):
        from pymobiledevice3.remote.core_device.hid_service import (
            TOUCHSCREEN_STATE_CONTACT, TOUCHSCREEN_STATE_RELEASE)
        await self.hid.send_touchscreen(TOUCHSCREEN_STATE_CONTACT if down else TOUCHSCREEN_STATE_RELEASE, x, y)

    async def button_home(self):
        from pymobiledevice3.remote.core_device.hid_service import HID_BUTTON_STATE_DOWN, HID_BUTTON_STATE_UP
        await self.indigo.send_button(0x0C, 0x40, HID_BUTTON_STATE_DOWN)  # Consumer / Menu = Home
        await asyncio.sleep(0.05)
        await self.indigo.send_button(0x0C, 0x40, HID_BUTTON_STATE_UP)


class _pmd3_backend:  # noqa: N801  (dipakai sebagai async context manager)
    async def __aenter__(self):
        from pymobiledevice3.remote.core_device.hid_service import IndigoHIDService, touch_session
        from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
        self._tunnel = UserspaceRsdTunnel(serial=None)
        rsd = await self._tunnel.aopen()
        self._hid_cm = touch_session(rsd)
        hid = await self._hid_cm.__aenter__()
        self._indigo = IndigoHIDService(rsd)
        await self._indigo.__aenter__()
        version = getattr(rsd, "product_version", None)
        return _Pmd3Backend(hid, self._indigo, str(version) if version else None)

    async def __aexit__(self, *exc):
        for fn in (lambda: self._indigo.__aexit__(None, None, None),
                   lambda: self._hid_cm.__aexit__(None, None, None),
                   self._tunnel.aclose):
            try:
                await fn()
            except Exception:  # noqa: BLE001
                pass
