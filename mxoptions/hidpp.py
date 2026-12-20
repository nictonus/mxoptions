"""HID++ 2.0 transport: discovery, request/response matching, notifications.

The devices themselves are reached through the system's own HID access: hidraw nodes on Linux
(hid_linux.py), HID collections on Windows (hid_windows.py)."""

import logging
import sys
import threading
import time

if sys.platform == "win32":
    from . import hid_windows as hid
else:
    from . import hid_linux as hid

log = logging.getLogger(__name__)

LOGITECH_VID = 0x046D
REPORT_SHORT = 0x10
REPORT_LONG = 0x11
SHORT_LEN = 7
LONG_LEN = 20
DIRECT_INDEX = 0xFF  # device index used by Bluetooth / wired devices
RECEIVER_SLOTS = (1, 2, 3, 4, 5, 6)
SWID = 0x0D

ERROR_NAMES = {
    1: "unknown", 2: "invalid argument", 3: "out of range", 4: "hardware error",
    5: "internal error", 6: "invalid feature index", 7: "invalid function",
    8: "busy", 9: "unsupported",
}


class HidppError(Exception):
    pass


class HidppTimeout(HidppError):
    pass


class HidppFeatureError(HidppError):
    def __init__(self, code):
        super().__init__(f"HID++ error {code} ({ERROR_NAMES.get(code, '?')})")
        self.code = code


class HidppOffline(HidppError):
    """The receiver answered that nothing is reachable on that slot."""


class HidppClosed(HidppError):
    """The device went away (receiver unplugged, Bluetooth dropped)."""


class HidppCancelled(HidppError):
    """A background request gave way: it was called off, or its time ran out before it could be sent."""


find_hidpp_nodes = hid.find_hidpp_nodes
find_mouse_report_node = hid.find_mouse_report_node
read_descriptor = hid.read_descriptor


class Transport:
    """One open device that speaks HID++. A reader thread routes replies to the pending request and
    hands everything else to ``on_notification(devidx, sub_id, address, data)``."""

    def __init__(self, path, is_receiver, on_notification=None, on_closed=None):
        self.path = path
        self.is_receiver = is_receiver
        self.on_notification = on_notification
        self.on_closed = on_closed
        self._port = hid.Port(path)
        # One request at a time. Requests in the background (looking for a keyboard) only go when no other
        # request is waiting, so they never hold up the mouse by more than the one already on its way.
        self._admit = threading.Condition()
        self._busy = False
        self._waiting = 0  # foreground requests waiting for their turn
        self._pending = None  # (devidx, feat_idx, fn_byte)
        self._reply = None
        self._reply_ready = threading.Event()
        self._closed = False
        # A mouse connected directly (Bluetooth, cable) sends its ordinary reports on this node too:
        # ``on_report(data)`` gets them (see DirectWatcher). A receiver sends those on another node.
        self.on_report = None
        self._thread = threading.Thread(target=self._read_loop, name=f"hidpp-{hid.short_name(path)}", daemon=True)
        self._thread.start()

    @property
    def closed(self):
        return self._closed

    def slots(self):
        return RECEIVER_SLOTS if self.is_receiver else (DIRECT_INDEX,)

    def close(self):
        # Already closed by the reader when the device went away: the port is still open and closes here,
        # else each drop keeps a hidraw node and the kernel runs out of them (64), so devices go unseen.
        if not self._closed:
            self._closed = True
            self._port.wake()
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=1.0)
        self._port.close()
        self._reply_ready.set()
        self._wake_waiting()

    def _wake_waiting(self):
        with self._admit:
            self._admit.notify_all()

    def can_tell_keys(self):
        """Whether keys_held() can be asked here: a keyboard on a node of its own, of a kind whose answers are
        understood (see hid_linux.Port.keys_layout). Reads only what the system says of the node."""
        return not self.is_receiver and not self._closed and self._port.keys_layout() is not None

    def keys_held(self, stop):
        """Whether a key of the keyboard on this node is down now: True, False, or None when that cannot be told
        (see hid_linux.Port.keys_held; ``stop()`` ends the asking). Takes no turn of the HID++ requests: it is not
        one. Blocks: call it on the keyboard's thread only."""
        if not self.can_tell_keys():
            return None
        try:
            return self._port.keys_held(stop)
        except (OSError, ValueError):
            return None

    def _read_loop(self):
        while not self._closed:
            try:
                data = self._port.read()
            except (OSError, ValueError):
                data = b""
            if not data:
                if not self._closed:
                    log.info("%s went away", self.path)
                    self._closed = True
                    self._reply_ready.set()
                    self._wake_waiting()
                    if self.on_closed:
                        self.on_closed(self)
                return
            try:
                self._dispatch(data)
            except Exception:
                log.exception("failed to handle packet %s", data.hex(" "))

    def _dispatch(self, data):
        if data[0] not in (REPORT_SHORT, REPORT_LONG):
            on_report = self.on_report
            if on_report:
                on_report(data)
            return
        if len(data) < 4:
            return
        devidx, sub_id, address = data[1], data[2], data[3]
        pending = self._pending
        if pending and devidx == pending[0]:
            # HID++ 2.0 error: FF, feature index, function|swid, error code
            if sub_id == 0xFF and len(data) >= 6 and (data[3], data[4]) == pending[1:]:
                self._deliver(("error", data[5]))
                return
            # HID++ 1.0 error (how a receiver reports an empty/unreachable slot)
            if sub_id == 0x8F and len(data) >= 6 and (data[3], data[4]) == pending[1:]:
                self._deliver(("error1", data[5]))
                return
            if (sub_id, address) == pending[1:]:
                self._deliver(("ok", bytes(data[4:])))
                return
        if sub_id in (0x8F, 0xFF):
            return  # an error for someone else's request
        # Feature notifications carry software id 0; receiver notifications (>= 0x40) use
        # the address byte for other purposes.
        if sub_id >= 0x40 or (address & 0x0F) == 0:
            if self.on_notification:
                self.on_notification(devidx, sub_id, address, bytes(data[4:]))

    def _deliver(self, reply):
        self._reply = reply
        self._pending = None
        self._reply_ready.set()

    def request(self, devidx, feat_idx, function, params=b"", timeout=1.5, no_reply=False,
                background=False, deadline=None, cancel=None):
        """Send a feature request and return the reply payload (16 bytes for long reports).

        One request is in flight per transport. A foreground request (the default) waits for its turn
        however long that takes, as it always has. A ``background`` one goes only while no foreground
        request waits, and raises HidppCancelled instead once ``cancel`` (an Event) is set or ``deadline``
        (time.monotonic) has passed; its wait for the reply ends at the deadline too."""
        fn_byte = ((function & 0x0F) << 4) | SWID
        packet = bytes([REPORT_LONG, devidx, feat_idx, fn_byte]) + bytes(params)
        if len(packet) > LONG_LEN:
            raise ValueError("HID++ payload too long")
        packet = packet.ljust(LONG_LEN, b"\0")
        self._take_turn(background, deadline, cancel)
        try:
            if background and deadline is not None:
                timeout = min(timeout, deadline - time.monotonic())
                if timeout <= 0:
                    raise HidppCancelled("out of time")
            if cancel is not None and cancel.is_set():
                raise HidppCancelled("called off")  # while it got its turn: the last moment it can be held back
            self._reply = None
            self._reply_ready.clear()
            self._pending = None if no_reply else (devidx, feat_idx, fn_byte)
            try:
                self._port.write(packet)
            except OSError as e:
                self._pending = None
                raise HidppClosed(f"{self.path}: {e}") from e
            if no_reply:
                return None
            if not self._reply_ready.wait(timeout):
                self._pending = None
                if background and deadline is not None and time.monotonic() >= deadline:
                    raise HidppCancelled("out of time")
                raise HidppTimeout(f"no reply from device {devidx} feature index {feat_idx:#04x} fn {function}")
            if self._closed and self._reply is None:
                raise HidppClosed(self.path)
            kind, value = self._reply
        finally:
            with self._admit:
                self._busy = False
                self._admit.notify_all()
        if kind == "ok":
            return value
        if kind == "error1":
            raise HidppOffline(f"slot {devidx}: error {value:#04x}")
        raise HidppFeatureError(value)

    def _take_turn(self, background, deadline, cancel):
        """Wait until this request may go, and reserve the transport for it (see request)."""
        with self._admit:
            if not background:
                self._waiting += 1
                try:
                    while self._busy and not self._closed:
                        self._admit.wait()
                finally:
                    self._waiting -= 1
                if self._closed:
                    raise HidppClosed(self.path)
                self._busy = True
                return
            while True:
                if self._closed:
                    raise HidppClosed(self.path)
                if cancel is not None and cancel.is_set():
                    raise HidppCancelled("called off")
                left = None if deadline is None else deadline - time.monotonic()
                if left is not None and left <= 0:
                    raise HidppCancelled("out of time")
                if not self._busy and not self._waiting:
                    self._busy = True
                    return
                self._admit.wait(left)

    def ping(self, devidx, timeout=1.0, retries=0):
        """Return the (major, minor) HID++ protocol version, or None if nothing answers.

        A sleeping device often swallows the packet that wakes it, hence ``retries``;
        an empty receiver slot is reported at once and never retried."""
        for _attempt in range(retries + 1):
            mark = int(time.monotonic() * 1000) & 0xFF or 1
            try:
                reply = self.request(devidx, 0x00, 1, bytes([0, 0, mark]), timeout=timeout)
            except HidppTimeout:
                continue
            except (HidppOffline, HidppFeatureError):
                return None
            return reply[0], reply[1]
        return None


class ProbeTransport:
    """``transport`` as the thread that looks for a keyboard sees it: every request goes in the background
    (see Transport.request), waits at most ``timeout`` s for its reply, and gives way with HidppCancelled once
    ``cancel`` is set or ``deadline`` (time.monotonic) has passed."""

    def __init__(self, transport, timeout, cancel, deadline):
        self.transport = transport
        self.timeout = timeout
        self.cancel = cancel
        self.deadline = deadline

    path = property(lambda self: self.transport.path)
    is_receiver = property(lambda self: self.transport.is_receiver)
    closed = property(lambda self: self.transport.closed)

    def slots(self):
        return self.transport.slots()

    def can_tell_keys(self):
        return self.transport.can_tell_keys()

    def keys_held(self, until):
        """Transport.keys_held, given up (None) once ``cancel`` is set or ``until`` or the deadline (time.monotonic)
        has passed: checked before each read."""
        limit = min(self.deadline, until)

        def stop():
            return self.cancel.is_set() or time.monotonic() > limit
        return None if stop() else self.transport.keys_held(stop)

    def request(self, devidx, feat_idx, function, params=b"", timeout=1.5, no_reply=False):
        return self.transport.request(devidx, feat_idx, function, params, timeout=min(timeout, self.timeout),
                                      no_reply=no_reply, background=True, deadline=self.deadline, cancel=self.cancel)

    ping = Transport.ping


def mouse_layout(desc):
    """Where things sit in the mouse reports (report ID 2) a descriptor describes: {"wheel": index of
    the wheel's byte in a report, counting the report ID, "x" and "y": (first bit after the report
    ID, number of bits)}, each None if not found. Receivers and Bluetooth differ in how wide X and Y are."""
    found = {"wheel": None, "x": None, "y": None}
    page = size = count = report = 0
    usages, bits, i = [], {}, 0
    while i < len(desc):
        head = desc[i]
        length = (head & 3) if (head & 3) < 3 else 4
        value = int.from_bytes(desc[i + 1:i + 1 + length], "little")
        tag = head & 0xFC
        if tag == 0x04:
            page = value
        elif tag == 0x74:
            size = value
        elif tag == 0x94:
            count = value
        elif tag == 0x84:
            report = value
        elif tag == 0x08:
            usages.append(value)
        elif tag == 0x80:  # an input field: which of its items are X, Y and the wheel of Generic Desktop?
            start = bits.get(report, 0)
            for item in range(count):
                usage = usages[min(item, len(usages) - 1)] if usages else None
                offset = start + item * size
                if report != 2 or page != 0x01:
                    continue
                if usage == 0x38 and size == 8 and offset % 8 == 0 and found["wheel"] is None:
                    found["wheel"] = 1 + offset // 8
                elif usage in (0x30, 0x31) and 8 <= size <= 16:
                    axis = "x" if usage == 0x30 else "y"
                    if found[axis] is None:
                        found[axis] = (offset, size)
            bits[report] = start + count * size
        if tag in (0x80, 0x90, 0xB0, 0xA0, 0xC0):  # main items end the local usage list
            usages = []
        i += 1 + length
    return found


def wheel_index(mouse_node):
    """Where the scroll wheel sits in the mouse reports of ``mouse_node``: the index of its byte in a
    report (counting the report ID), or None."""
    return mouse_layout(read_descriptor(mouse_node))["wheel"]


def _signed(report, field):
    """The value of a (first bit, number of bits) field of a report, as the signed number it is."""
    offset, size = field
    value = (int.from_bytes(report[1:], "little") >> offset) & ((1 << size) - 1)
    return value - (1 << size) if value >> (size - 1) else value


class MouseReports:
    """Makes sense of the mouse's ordinary reports (report ID 2, which starts with the buttons): calls
    ``on_change(self, bitmask)`` when a button changes and, if asked, ``on_wheel(self, notches, when)``
    for every movement of the scroll wheel. Bit 0 is the left button, then right, middle, back, forward.
    While ``on_motion`` is set, it is called with (self, dx, dy, when) for every movement of the mouse,
    in its own counts (right and down are positive).

    ``node`` is the hidraw node the reports come from; its descriptor says where things are."""

    def __init__(self, node, on_change, on_wheel=None):
        layout = mouse_layout(read_descriptor(node))
        self._on_change = on_change
        self._on_wheel = on_wheel
        self._wheel = layout["wheel"] if on_wheel else None
        self._xy = (layout["x"], layout["y"]) if layout["x"] and layout["y"] else None
        self._buttons = 0
        self.on_motion = None
        self.last_input = None  # when the mouse last moved, clicked or scrolled (None until it does)

    @property
    def tracks_motion(self):
        return self._xy is not None

    def feed(self, data):
        if data[0] != 0x02 or len(data) < 3:
            return
        self.last_input = time.monotonic()
        buttons = data[1] | (data[2] << 8)
        if buttons != self._buttons:
            self._buttons = buttons
            self._on_change(self, buttons)
        if self._wheel is not None and len(data) > self._wheel and data[self._wheel]:
            notches = data[self._wheel]
            self._on_wheel(self, notches - 256 if notches > 127 else notches, self.last_input)
        on_motion = self.on_motion
        if on_motion is not None and self._xy is not None:
            dx, dy = _signed(data, self._xy[0]), _signed(data, self._xy[1])
            if dx or dy:
                on_motion(self, dx, dy, self.last_input)


class DirectWatcher(MouseReports):
    """The reports of a mouse connected over Bluetooth or a cable, taken from the transport that
    already reads its node."""

    def __init__(self, transport, on_change, on_wheel=None):
        super().__init__(transport.path, on_change, on_wheel)
        self._transport = transport
        transport.on_report = self.feed

    def close(self):
        if self._transport.on_report == self.feed:
            self._transport.on_report = None


class ButtonWatcher(MouseReports):
    """The reports of a mouse on a receiver, read from the receiver's mouse node. Reading hidraw
    only copies the reports; the desktop still receives them."""

    def __init__(self, path, on_change, on_wheel=None):
        super().__init__(path, on_change, on_wheel)
        self.path = path
        self._port = hid.Port(path, write=False)
        self._closed = False
        self._thread = threading.Thread(target=self._loop, name="buttons", daemon=True)
        self._thread.start()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._port.wake()
        self._thread.join(timeout=1.0)
        self._port.close()

    def _loop(self):
        while not self._closed:
            try:
                data = self._port.read()
            except (OSError, ValueError):
                return
            if not data:
                return
            self.feed(data)


def watch_mouse(transport, on_change, on_wheel=None):
    """Follow what the mouse on ``transport`` itself reports of its buttons, wheel and movement (see MouseReports
    for what is called when). Returns the watcher, to be closed when no longer needed, or None if there is no
    way of following that mouse; raises OSError if the way there is could not be opened."""
    if sys.platform == "win32":  # Windows keeps a mouse's own reports to itself, and hands out their content otherwise
        from . import rawmouse_windows

        return rawmouse_windows.RawMouse(transport.path, on_change, on_wheel)
    if transport.is_receiver:  # the receiver sends them on a node of their own
        path = find_mouse_report_node(transport.path)
        return ButtonWatcher(path, on_change, on_wheel) if path else None
    return DirectWatcher(transport, on_change, on_wheel)  # Bluetooth or a cable: they arrive where the HID++ traffic does
