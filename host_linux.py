"""
Linux Mint（X11）用の部品：マウス・キーボードの入力、カーソルの画像、音声の録音。

server.py から読み込まれる。必要なのは python-xlib と、Mint に最初から入っている
libX11 / libXfixes、音声用の parec（pulseaudio-utils）だけ。
"""
import ctypes
import io
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import OrderedDict, namedtuple


def _check_session():
    """画面の撮影と操作ができる環境かを、起動してすぐに確かめる。"""
    if os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland":
        sys.exit("Wayland のセッションには対応していません。いったんログアウトして、ログイン画面で "
                 "「Cinnamon（既定）」など、Wayland と書かれていないセッションを選んでください。")
    if not os.environ.get("DISPLAY"):
        sys.exit("画面（DISPLAY）が見つかりません。SSH などではなく、"
                 "Linux Mint のデスクトップにログインして、その中の端末から起動してください。")


_check_session()

import Xlib.threaded  # noqa: F401,E402  ほかの Xlib より先に読み込む（複数スレッドで使うため）
import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402
from Xlib import X, display, error  # noqa: E402
from Xlib.ext import xinput, xtest  # noqa: E402


def _open_display():
    try:
        d = display.Display()
    except (error.DisplayError, OSError) as e:
        sys.exit(f"画面（{os.environ.get('DISPLAY')}）に接続できません: {e}")
    if not d.query_extension("XTEST"):
        sys.exit("この X サーバーは XTEST に対応していないため、操作を送れません。")
    return d


# ---------------- マウス ----------------
class Button:
    left, middle, right = 1, 2, 3


class MouseController:
    def __init__(self):
        self._d = _open_display()
        self._root = self._d.screen().root

    @property
    def position(self):
        p = self._root.query_pointer()
        return p.root_x, p.root_y

    @position.setter
    def position(self, pos):
        x, y = (max(0, min(32767, int(v))) for v in pos)
        xtest.fake_input(self._d, X.MotionNotify, x=x, y=y)
        self._d.sync()

    def move(self, dx, dy):
        x, y = self.position
        self.position = (x + dx, y + dy)  # モニターのない場所には、X サーバーが止めてくれる

    def press(self, btn):
        xtest.fake_input(self._d, X.ButtonPress, btn)
        self._d.sync()

    def release(self, btn):
        xtest.fake_input(self._d, X.ButtonRelease, btn)
        self._d.sync()

    def click(self, btn, count=1):
        for _ in range(count):
            self.press(btn)
            self.release(btn)

    def scroll(self, _dx, dy):
        self.click(4 if dy > 0 else 5, abs(dy))

    def left_button_down(self):
        return bool(self._root.query_pointer().mask & X.Button1Mask)


# ---------------- キーボード ----------------
# raw  : キーボードの「そのキー」の keysym（Shift などは押されているまま）
# char : 入力したい文字の keysym（必要なら Shift を補う）。なければ None
Key = namedtuple("Key", "raw char", defaults=(None,))

SHIFT, CTRL, ALT, SUPER, ALTGR = 0xFFE1, 0xFFE3, 0xFFE9, 0xFFEB, 0xFE03
MODIFIERS = {SHIFT, CTRL, ALT, SUPER, ALTGR}
ZENKAKU_HANKAKU = 0xFF2A

SPECIAL = {
    "Enter": 0xFF0D, "Backspace": 0xFF08, "Tab": 0xFF09, "Escape": 0xFF1B,
    "ArrowUp": 0xFF52, "ArrowDown": 0xFF54, "ArrowLeft": 0xFF51, "ArrowRight": 0xFF53,
    "Delete": 0xFFFF, "Home": 0xFF50, "End": 0xFF57, "PageUp": 0xFF55,
    "PageDown": 0xFF56, "Insert": 0xFF63, "CapsLock": 0xFFE5,
    "Shift": SHIFT, "Control": CTRL, "Alt": ALT, "Meta": SUPER, "AltGraph": ALTGR,
    " ": 0x20, "PrintScreen": 0xFF61, "ContextMenu": 0xFF67, "Pause": 0xFF13,
    "ScrollLock": 0xFF14, "NumLock": 0xFF7F,
    # 日本語キーボードのキー
    "Convert": 0xFF23, "NonConvert": 0xFF22, "KanaMode": 0xFF27, "Hiragana": 0xFF27,
}
SPECIAL.update({f"F{i}": 0xFFBD + i for i in range(1, 13)})
SPECIAL.update(dict.fromkeys(("IME", "Zenkaku", "Hankaku", "HankakuZenkaku", "KanjiMode"),
                             ZENKAKU_HANKAKU))


def char_keysym(ch):
    if ch in "\r\n":
        return 0xFF0D
    if ch == "\t":
        return 0xFF09
    cp = ord(ch)
    if 0x20 <= cp <= 0x7E or 0xA0 <= cp <= 0xFF:
        return cp
    return None if cp < 0x20 or cp == 0x7F else 0x01000000 | cp


def to_key(name, code=None):
    """ブラウザのキー名を Key に変える。"""
    if not isinstance(name, str):
        return None
    if name in SPECIAL:
        return Key(SPECIAL[name])
    if isinstance(code, str):
        if len(code) == 4 and code.startswith("Key") and "A" <= code[3] <= "Z":
            return Key(ord(code[3].lower()))
        if len(code) == 6 and code.startswith("Digit") and code[5].isdigit():
            # 手元と PC で配列（日本語／英語）が違っても、見えている記号がそのまま入るようにする
            sym = len(name) == 1 and not name.isalnum()
            return Key(ord(code[5]), char_keysym(name) if sym else None)
    if len(name) == 1:
        if name.isascii() and name.isalnum():
            return Key(ord(name.lower()))
        ks = char_keysym(name)
        return None if ks is None else Key(ks, ks)
    return None


class KeyController:
    REUSE_WAIT = 0.08  # 空きキーを別の文字に使い回す前に、アプリが前の文字を読み終えるのを待つ秒数

    def __init__(self):
        self._d = _open_display()
        self._lock = threading.RLock()
        self._down = {}                  # 押している Key -> キーコード
        self._borrowed = OrderedDict()   # 空きキーに割り当てた keysym -> キーコード（古い順）
        self._last_text = 0.0
        self._load_map()
        self._stop_server_repeat()

    def _stop_server_repeat(self):
        """この入力用デバイスだけ、X サーバー側のキーリピートを止める（リピートはブラウザから届く）。

        止めないと、通信が詰まって「離した」が遅れたときに、Backspace などが押されっぱなしになる。
        PC につないだ本物のキーボードのリピートには影響しない。
        """
        try:
            devs = self._d.xinput_query_device(xinput.AllDevices).devices
            dev = next(v.deviceid for v in devs if "XTEST keyboard" in str(v.name))
            x11 = ctypes.CDLL("libX11.so.6")
            x11.XOpenDisplay.restype = ctypes.c_void_p
            dpy = ctypes.c_void_p(x11.XOpenDisplay(None))
            x11.XkbChangeEnabledControls(dpy, dev, 1, 0)  # 1 = XkbRepeatKeysMask
            x11.XCloseDisplay(dpy)
        except Exception as e:
            print("キーリピートの設定を変えられませんでした:", e)

    def _load_map(self):
        lo, hi = self._d.display.info.min_keycode, self._d.display.info.max_keycode
        rows = self._d.get_keyboard_mapping(lo, hi - lo + 1)
        self._width = len(rows[0])
        # 配列（グループ）ごとに keysym -> (キーコード, Shift が要るか)
        self._groups = [{}, {}]
        for g in (0, 1):
            for level in (0, 1):
                for i, row in enumerate(rows):
                    col = g * 2 + level
                    if col < len(row) and row[col]:
                        self._groups[g].setdefault(row[col], (lo + i, level))
        for ks, kc in list(self._borrowed.items()):
            if rows[kc - lo][0] != ks:  # 配列の切り替えなどで消えた
                del self._borrowed[ks]
        self._spare = [lo + i for i, row in enumerate(rows) if not any(row)]

    def _refresh(self):
        """キーボードの配列が変わっていたら読み直す。"""
        changed = False
        while self._d.pending_events():
            if self._d.next_event().type == X.MappingNotify:
                changed = True
        if changed:
            self._load_map()

    def _state(self):
        return self._d.screen().root.query_pointer().mask

    def _find(self, ks, group):
        """keysym を打てるキーを (キーコード, Shift が要るか) で返す。要るかが None ならどちらでもよい。"""
        if ks in self._borrowed:
            return self._borrowed[ks], None
        return self._groups[min(group, 1)].get(ks)

    def _assign(self, kc, ks):
        self._d.change_keyboard_mapping(kc, [[ks] * self._width])

    def _borrow(self, ks):
        """キーボードにない文字（漢字など）を、使われていないキーに一時的に割り当てる。"""
        if self._spare:
            kc = self._spare.pop(0)
        else:
            busy = set(self._down.values())
            old = next((k for k, c in self._borrowed.items() if c not in busy), None)
            if old is None:
                raise RuntimeError("空いているキーがないため、この文字を入力できません")
            kc = self._borrowed.pop(old)
        self._assign(kc, ks)
        self._borrowed[ks] = kc
        return kc

    def _fake(self, press, kc):
        xtest.fake_input(self._d, X.KeyPress if press else X.KeyRelease, kc)

    def _with_shift(self, need, state, action):
        """Shift の状態を need に合わせて action を行い、元に戻す。"""
        have = bool(state & X.ShiftMask)
        shift = self._down.get(Key(SHIFT)) or self._groups[0].get(SHIFT, (None,))[0]
        # PC の本物のキーボードで押されている Shift は離せないので、そのままにする
        flip = (need is not None and bool(need) != have and shift is not None
                and (not have or Key(SHIFT) in self._down))
        if flip:
            self._fake(not have, shift)
        action()
        if flip:
            self._fake(have, shift)

    def press(self, key):
        with self._lock:
            self._refresh()
            if key in self._down:  # ブラウザから届いたキーリピート
                if key.raw in MODIFIERS:
                    return
                self._fake(False, self._down[key])
                self._fake(True, self._down[key])
                self._d.sync()
                return
            state = self._state()
            group = state >> 13 & 3
            shortcut = any(Key(m) in self._down for m in (CTRL, ALT, SUPER))
            ks, need = key.raw, None
            if key.char is not None and not (shortcut and key.raw != key.char):
                ks = key.char
            hit = self._find(ks, group)
            if hit is None:
                hit = (self._borrow(ks), None)
            kc = hit[0]
            if ks == key.char:
                need = hit[1]
            self._down[key] = kc
            self._with_shift(need, state, lambda: self._fake(True, kc))
            self._d.sync()

    def release(self, key):
        with self._lock:
            kc = self._down.pop(key, None)
            if kc is not None:
                self._fake(False, kc)
                self._d.sync()

    def type(self, text):
        """文字列を入力する。キーボードにない文字は空きキーに割り当てて打つ。"""
        syms = [ks for ks in map(char_keysym, text.replace("\r\n", "\n")) if ks is not None]
        with self._lock:
            self._refresh()
            group = self._state() >> 13 & 3
            i = 0
            while i < len(syms):
                # 空きキーで足りるところまでを 1 まとまりにして、先に割り当ててから続けて打つ
                room = len(self._spare) + len(self._borrowed)
                used, fresh, j = set(), [], i
                while j < len(syms):
                    ks = syms[j]
                    if ks not in used and (ks in self._borrowed or self._find(ks, group) is None):
                        if len(used) >= room:
                            break
                        used.add(ks)
                        if ks in self._borrowed:
                            self._borrowed.move_to_end(ks)
                        else:
                            fresh.append(ks)
                    j += 1
                if j == i:
                    raise RuntimeError("空いているキーがないため、この文字を入力できません")
                if len(fresh) > len(self._spare):
                    self._d.sync()
                    time.sleep(max(0.0, self._last_text + self.REUSE_WAIT - time.monotonic()))
                for ks in fresh:
                    self._borrow(ks)
                self._d.sync()
                for ks in syms[i:j]:
                    kc, need = self._find(ks, group)
                    state = self._state()
                    if state & X.LockMask and need is not None and chr(ks & 0xFFFF).isalpha():
                        need = not need  # CapsLock がオンでも、文字どおりに入力する

                    def tap(kc=kc):
                        self._fake(True, kc)
                        self._fake(False, kc)
                    self._with_shift(need, state, tap)
                self._d.sync()
                self._last_text = time.monotonic()
                i = j

    def close(self):
        """押したままのキーを離し、借りた空きキーを元の「割り当てなし」に戻す。"""
        with self._lock:
            for key in list(self._down):
                self.release(key)
            if self._borrowed:
                time.sleep(self.REUSE_WAIT)
                for kc in self._borrowed.values():
                    self._assign(kc, 0)
                self._borrowed.clear()
            self._d.sync()


# ---------------- カーソルの形 ----------------
class _XFixesCursorImage(ctypes.Structure):
    _fields_ = [("x", ctypes.c_short), ("y", ctypes.c_short),
                ("width", ctypes.c_ushort), ("height", ctypes.c_ushort),
                ("xhot", ctypes.c_ushort), ("yhot", ctypes.c_ushort),
                ("cursor_serial", ctypes.c_ulong), ("pixels", ctypes.POINTER(ctypes.c_ulong)),
                ("atom", ctypes.c_ulong), ("name", ctypes.c_char_p)]


# カーソルテーマの名前 → ブラウザのカーソル名（名前が同じものは書かない）
_CURSOR_NAMES = {
    "xterm": "text", "ibeam": "text", "watch": "wait", "left_ptr_watch": "progress",
    "half-busy": "progress", "cross": "crosshair", "tcross": "crosshair", "fleur": "move",
    "size_all": "move", "all-scroll": "move", "grabbing": "move", "hand1": "pointer",
    "hand2": "pointer", "pointing_hand": "pointer", "question_arrow": "help",
    "crossed_circle": "not-allowed", "forbidden": "not-allowed",
    "size_hor": "ew-resize", "sb_h_double_arrow": "ew-resize", "left_side": "ew-resize",
    "right_side": "ew-resize", "col-resize": "ew-resize", "e-resize": "ew-resize",
    "w-resize": "ew-resize", "h_double_arrow": "ew-resize",
    "size_ver": "ns-resize", "sb_v_double_arrow": "ns-resize", "top_side": "ns-resize",
    "bottom_side": "ns-resize", "row-resize": "ns-resize", "n-resize": "ns-resize",
    "s-resize": "ns-resize", "v_double_arrow": "ns-resize",
    "size_fdiag": "nwse-resize", "top_left_corner": "nwse-resize",
    "bottom_right_corner": "nwse-resize", "nw-resize": "nwse-resize", "se-resize": "nwse-resize",
    "size_bdiag": "nesw-resize", "top_right_corner": "nesw-resize",
    "bottom_left_corner": "nesw-resize", "ne-resize": "nesw-resize", "sw-resize": "nesw-resize",
}
_CSS_NAMES = set(_CURSOR_NAMES.values())


class CursorReader:
    INTERVAL = 1 / 60  # 形を確かめる間隔（位置とは別に、これより細かくは調べない）

    def __init__(self):
        self._dpy = None
        self._next = 0.0
        self._last = ("default", None)
        self._img = None
        try:
            x11, xf = ctypes.CDLL("libX11.so.6"), ctypes.CDLL("libXfixes.so.3")
            x11.XOpenDisplay.restype = ctypes.c_void_p
            x11.XFree.argtypes = [ctypes.c_void_p]
            xf.XFixesGetCursorImage.restype = ctypes.POINTER(_XFixesCursorImage)
            xf.XFixesGetCursorImage.argtypes = [ctypes.c_void_p]
            xf.XFixesQueryExtension.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(ctypes.c_int)] * 2
            dpy = x11.XOpenDisplay(None)
            a, b = ctypes.c_int(), ctypes.c_int()
            if dpy and xf.XFixesQueryExtension(dpy, ctypes.byref(a), ctypes.byref(b)):
                self._x11, self._xf, self._dpy = x11, xf, dpy
        except (OSError, AttributeError) as e:
            print("カーソルの形を取り出せません（矢印だけで表示します）:", e)

    def info(self):
        """(形の名前, カーソルの番号) を返す。"""
        now = time.monotonic()
        if self._dpy is None or now < self._next:
            return self._last
        self._next = now + self.INTERVAL
        p = self._xf.XFixesGetCursorImage(self._dpy)
        if not p:
            return self._last
        try:
            c = p.contents
            if c.cursor_serial != self._last[1]:
                w, h = c.width, c.height
                # 1 ピクセルが unsigned long（64 ビット）に入っている
                px = np.ctypeslib.as_array(c.pixels, (h, w)).astype(np.uint32)
                self._img = (c.cursor_serial, px, c.xhot, c.yhot)
                name = (c.name or b"").decode("latin-1")
                shape = _CURSOR_NAMES.get(name, name if name in _CSS_NAMES else "default")
                if not (px >> 24).any():
                    shape = "none"  # 動画やゲームが、透明なカーソルにして隠している
                self._last = (shape, c.cursor_serial)
        finally:
            self._x11.XFree(p)
        return self._last

    def image(self, serial):
        if self._img is None or self._img[0] != serial:
            return None
        _, px, hx, hy = self._img
        h, w = px.shape
        if not (0 < w <= 256 and 0 < h <= 256):
            return None
        a = px >> 24
        div = np.maximum(a, 1)
        # 色には透明度が掛けてあるので、割り戻す
        ch = [np.minimum(((px >> s) & 0xFF) * 255 // div, 255) for s in (16, 8, 0)]
        out = io.BytesIO()
        Image.fromarray(np.dstack(ch + [a]).astype(np.uint8), "RGBA").save(out, "PNG")
        return {"png": out.getvalue(), "hx": int(hx), "hy": int(hy), "w": w, "h": h}


# ---------------- 音声 ----------------
AUDIO_RATE, AUDIO_CH = 24000, 2


def open_audio():
    """PC で鳴っている音（既定の出力のモニター）を録るプロセスを起動する。"""
    exe = shutil.which("parec")
    if not exe:
        raise RuntimeError("parec がありません（sudo apt install pulseaudio-utils で入ります）")
    return subprocess.Popen(
        [exe, "-d", "@DEFAULT_MONITOR@", "--format=s16le", f"--rate={AUDIO_RATE}",
         f"--channels={AUDIO_CH}", "--latency-msec=40", "--client-name=RemoteDesktop"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)


# ---------------- デスクトップごとの違い ----------------
def open_task_manager():
    for exe in ("gnome-system-monitor", "mate-system-monitor", "xfce4-taskmanager"):
        path = shutil.which(exe)
        if path:
            subprocess.Popen([path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
            return
    raise RuntimeError("システムモニターが見つかりません")
