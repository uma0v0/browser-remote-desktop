"""
ブラウザ用リモートデスクトップ（Windows 側で動かすサーバー）

起動:  python server.py
表示された URL を Chrome や iPad の Safari で開くと、この PC を操作できます。

環境変数（任意）:
  RD_PORT     待ち受けポート（既定 8765）
  RD_TOKEN    接続用トークン（未指定なら token.txt に保存したものを使い回す。
              token.txt を消すと次の起動で新しいトークンになる）
  RD_MONITOR  最初に映すモニター番号（0 = すべて、1 = メイン、2 = 2 枚目 …）
  RD_FPS      最初のフレームレート（既定 30、画面のメニューで 15〜60 に変更可）
"""
import asyncio
import base64
import ctypes
import hashlib
import io
import json
import os
import secrets
import socket
import struct
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

# 高 DPI 環境で座標がずれないよう、ほかのライブラリより先に設定する
if sys.platform == "win32":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

import mss
from aiohttp import WSMsgType, web
import numpy as np
from PIL import Image
from pynput.keyboard import Controller as KeyController
from pynput.keyboard import Key, KeyCode
from pynput.mouse import Button
from pynput.mouse import Controller as MouseController

PORT = int(os.environ.get("RD_PORT", "8765"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PIN_FILE = os.path.join(BASE_DIR, "pin.txt")
CERT_FILE = os.path.join(BASE_DIR, "cert.pem")
KEY_FILE = os.path.join(BASE_DIR, "key.pem")
HTTPS_PORT = int(os.environ.get("RD_HTTPS_PORT", "8443"))


# ---------------- https（Tailscale の証明書を使う） ----------------
def find_tailscale():
    import shutil
    p = shutil.which("tailscale")
    if p:
        return p
    for c in (r"C:\Program Files\Tailscale\tailscale.exe",
              r"C:\Program Files (x86)\Tailscale\tailscale.exe"):
        if os.path.exists(c):
            return c
    return None


def fetch_tailscale_cert():
    """Tailscale から、この PC の xxx.ts.net 用の証明書を取ってくる（期限が近ければ更新される）。"""
    import subprocess
    ts = find_tailscale()
    if not ts:
        return None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        st = subprocess.run([ts, "status", "--json"], capture_output=True, text=True,
                            encoding="utf-8", timeout=15, creationflags=flags)
        name = (json.loads(st.stdout).get("Self") or {}).get("DNSName", "").rstrip(".")
        if not name:
            return None
        r = subprocess.run([ts, "cert", "--cert-file", CERT_FILE, "--key-file", KEY_FILE, name],
                           capture_output=True, text=True, encoding="utf-8", timeout=90,
                           creationflags=flags)
        if r.returncode != 0:
            msg = (r.stderr or r.stdout).strip().splitlines()
            print(" https の証明書を取得できませんでした:", msg[-1] if msg else r.returncode)
            print("   （Tailscale の管理画面で MagicDNS と HTTPS Certificates をオンにしてください）")
        return name
    except Exception as e:
        print(" https の証明書の確認中にエラー:", e)
        return None


def make_ssl_context():
    import ssl
    if not (os.path.exists(CERT_FILE) and os.path.exists(KEY_FILE)):
        return None
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(CERT_FILE, KEY_FILE)
    return ctx


async def cert_renewer(ctx):
    """半日ごとに証明書を更新して読み込み直す。"""
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(12 * 3600)
        await loop.run_in_executor(None, fetch_tailscale_cert)
        try:
            ctx.load_cert_chain(CERT_FILE, KEY_FILE)
        except Exception as e:
            print("証明書の読み込み直しに失敗しました:", e)


# ---------------- PIN（開いたときに聞く 4 桁の数字） ----------------
def _pin_hash(pin, salt):
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, 200_000)


def load_pin():
    try:
        with open(PIN_FILE, encoding="utf-8") as f:
            salt_hex, hash_hex = f.read().strip().split(":")
        return bytes.fromhex(salt_hex), bytes.fromhex(hash_hex)
    except (FileNotFoundError, ValueError):
        return None


def set_pin_interactive():
    import unicodedata
    print("リモートデスクトップの PIN（数字 4 桁）を設定します。")
    print("日本語入力はオフ（半角）にしてから入力してください。")
    while True:
        try:
            a = input("新しい PIN を入力して Enter: ")
        except EOFError:
            return
        # 日本語入力がオンのままの全角数字（１２３４）も半角にそろえる
        a = unicodedata.normalize("NFKC", a).strip()
        if len(a) != 4 or not (a.isascii() and a.isdigit()):
            print("数字 4 桁で入力してください。")
            continue
        b = unicodedata.normalize("NFKC", input("確認のため、もう一度入力して Enter: ")).strip()
        if b != a:
            print("一致しませんでした。もう一度どうぞ。")
            continue
        break
    salt = secrets.token_bytes(16)
    with open(PIN_FILE, "w", encoding="utf-8") as f:
        f.write(salt.hex() + ":" + _pin_hash(a, salt).hex() + "\n")
    print("PIN を保存しました。サーバーを起動し直すと有効になります。")


PIN = None  # main() で読み込む
MAX_FAILS = 5        # この回数続けて間違えると
LOCK_SECONDS = 300   # この秒数だけ、その端末からは入力できない
FAILS = {}           # IP アドレス -> [失敗回数, ロック解除時刻]


def check_pin(pin):
    if not (isinstance(pin, str) and len(pin) == 4 and pin.isdigit()):
        return False
    salt, h = PIN
    return secrets.compare_digest(_pin_hash(pin, salt), h)


async def authenticate(ws, ip):
    """PIN が設定されていれば、正しく入力されるまで待つ。"""
    if PIN is None:
        return True
    rec = FAILS.get(ip)
    if rec and rec[1] > time.monotonic():
        await ws.send_str(json.dumps({"t": "auth_locked", "sec": int(rec[1] - time.monotonic())}))
        return False
    await ws.send_str(json.dumps({"t": "auth_required"}))
    while True:
        try:
            msg = await ws.receive(timeout=600)
        except asyncio.TimeoutError:
            return False
        if msg.type != WSMsgType.TEXT:
            return False
        try:
            m = json.loads(msg.data)
        except ValueError:
            continue
        if m.get("t") != "auth":
            continue
        loop = asyncio.get_running_loop()
        ok = await loop.run_in_executor(None, check_pin, m.get("pin"))
        if ok:
            FAILS.pop(ip, None)
            await ws.send_str(json.dumps({"t": "auth_ok"}))
            return True
        rec = FAILS.setdefault(ip, [0, 0.0])
        rec[0] += 1
        print(f"PIN の入力ミス: {ip}（{rec[0]} 回目）")
        await asyncio.sleep(1)  # 総当たりを遅くする
        if rec[0] >= MAX_FAILS:
            rec[0], rec[1] = 0, time.monotonic() + LOCK_SECONDS
            print(f"{ip} を {LOCK_SECONDS // 60} 分間ロックしました")
            await ws.send_str(json.dumps({"t": "auth_locked", "sec": LOCK_SECONDS}))
            return False
        await ws.send_str(json.dumps({"t": "auth_ng", "left": MAX_FAILS - rec[0]}))


def load_token():
    """RD_TOKEN があればそれを使い、なければ token.txt を使う（なければ作る）。"""
    env = os.environ.get("RD_TOKEN")
    if env:
        return env
    path = os.path.join(BASE_DIR, "token.txt")
    try:
        with open(path, encoding="utf-8") as f:
            tok = f.read().strip()
        if len(tok) >= 12:
            return tok
    except FileNotFoundError:
        pass
    tok = secrets.token_urlsafe(18)
    with open(path, "w", encoding="utf-8") as f:
        f.write(tok + "\n")
    return tok


TOKEN = load_token()
MONITOR_INDEX = int(os.environ.get("RD_MONITOR", "1"))
FPS = max(1, min(60, int(os.environ.get("RD_FPS", "30"))))

# mss 10 以降は mss.MSS、それより前は mss.mss
MSS = getattr(mss, "MSS", None) or mss.mss

with MSS() as _s:
    # 0 = すべてのモニターをまとめた画面、1 以降 = 各モニター
    MONITORS = [dict(m) for m in _s.monitors]
if not 0 <= MONITOR_INDEX < len(MONITORS):
    sys.exit(f"RD_MONITOR={MONITOR_INDEX} のモニターがありません（0〜{len(MONITORS) - 1}）")

mouse = MouseController()
kb = KeyController()

BUTTONS = {0: Button.left, 1: Button.middle, 2: Button.right}

SPECIAL = {
    "Enter": "enter", "Backspace": "backspace", "Tab": "tab", "Escape": "esc",
    "ArrowUp": "up", "ArrowDown": "down", "ArrowLeft": "left", "ArrowRight": "right",
    "Delete": "delete", "Home": "home", "End": "end", "PageUp": "page_up",
    "PageDown": "page_down", "Insert": "insert", "CapsLock": "caps_lock",
    "Shift": "shift", "Control": "ctrl", "Alt": "alt", "Meta": "cmd", " ": "space",
    "PrintScreen": "print_screen",
}
SPECIAL.update({f"F{i}": f"f{i}" for i in range(1, 13)})
SPECIAL = {k: getattr(Key, v) for k, v in SPECIAL.items() if hasattr(Key, v)}
# 日本語入力の切り替え（VK_KANJI）
IME_KEY = KeyCode.from_vk(0x19)
for name in ("IME", "Zenkaku", "Hankaku", "HankakuZenkaku", "KanjiMode"):
    SPECIAL[name] = IME_KEY


def to_key(name, code=None):
    """ブラウザのキー名を pynput のキーに変える。

    アルファベットと数字は「文字」ではなく「キーボードのそのキー」として送る。
    文字として送ると、Shift を押しながらのときに大文字の文字が直接入力されてしまい、
    Win+Shift+S や Ctrl+Shift+T のようなショートカットとして認識されないため。
    """
    if not isinstance(name, str):
        return None
    if name in SPECIAL:
        return SPECIAL[name]
    if isinstance(code, str):
        if len(code) == 4 and code.startswith("Key") and "A" <= code[3] <= "Z":
            return KeyCode.from_vk(ord(code[3]))
        if len(code) == 6 and code.startswith("Digit") and code[5].isdigit():
            return KeyCode.from_vk(ord(code[5]))
    if len(name) == 1:
        if name.isascii() and name.isalnum():
            return KeyCode.from_vk(ord(name.upper()))  # A〜Z / 0〜9 の仮想キーコード
        return KeyCode.from_char(name)
    return None


# ---------------- 画面キャプチャ ----------------
CAP_EXEC = ThreadPoolExecutor(max_workers=1)  # mss はスレッドごとに使う必要がある
_local = threading.local()


def get_sct():
    sct = getattr(_local, "sct", None)
    if sct is None:
        sct = _local.sct = MSS()
    return sct


def reset_sct():
    sct = getattr(_local, "sct", None)
    _local.sct = None
    if sct is not None:
        try:
            sct.close()
        except Exception:
            pass


# 撮影方式: 既定は GPU（Windows の Desktop Duplication、dxcam）。使えなければ mss（CPU）。
# RD_CAPTURE=mss で、いつでも CPU 方式に固定できる。
try:
    import dxcam
except Exception:
    dxcam = None
USE_DX = dxcam is not None and os.environ.get("RD_CAPTURE", "").lower() != "mss"


def mon_key(mon):
    return (mon["left"], mon["top"], mon["width"], mon["height"])


def dx_camera_for(mon):
    """モニターの位置と大きさが一致する GPU の出力を探してカメラを作る。"""
    # dxcam が読み込み時に作った 1 つだけの DXFactory を使う（2 つ目は作れない）
    factory = getattr(dxcam, "__factory", None)
    if factory is None:
        factory = dxcam.DXFactory()
    # まずモニターの「ハンドル」で探す（座標の数え方の違いに左右されない）。だめなら座標で探す
    hmon = None
    if sys.platform == "win32":
        try:
            from ctypes import wintypes
            u32 = ctypes.windll.user32
            u32.MonitorFromPoint.restype = wintypes.HANDLE
            u32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
            pt = wintypes.POINT(mon["left"] + mon["width"] // 2, mon["top"] + mon["height"] // 2)
            hmon = u32.MonitorFromPoint(pt, 0)
        except Exception:
            hmon = None
    found = []
    for di, outs in enumerate(factory.outputs):
        for oi, out in enumerate(outs):
            try:
                out.update_desc()
            except Exception:
                pass
            r = out.desc.DesktopCoordinates
            geo = (r.left, r.top, r.right - r.left, r.bottom - r.top)
            h = out.desc.Monitor
            h = getattr(h, "value", h)
            found.append(f"GPU{di}-出力{oi}: 位置 {geo[0]},{geo[1]} 大きさ {geo[2]}x{geo[3]}")
            same_size = (geo[2], geo[3]) == (mon["width"], mon["height"])
            if same_size and ((hmon and h and int(h) == int(hmon)) or geo == mon_key(mon)):
                return dxcam.create(device_idx=di, output_idx=oi, output_color="BGRA")
    print(f"  探したモニター: 位置 {mon['left']},{mon['top']} 大きさ {mon['width']}x{mon['height']}")
    print("  GPU 側に見えている画面:", " / ".join(found) or "なし")
    return None


DX_LOCK = threading.Lock()


def refresh_dx_factory():
    """dxcam が持っている GPU と画面の一覧を作り直す（画面の状態が変わった後に使う）。"""
    f = getattr(dxcam, "__factory", None)
    if f is None:
        return
    # ほかのモニターが使っている撮影部品には触らない（自分の分はもう片付けてある）
    try:
        f.__init__()
    except Exception as e:
        print("GPU の画面一覧を取り直せませんでした:", e)


class Grabber:
    """1 つのモニターを撮影し続ける。同じモニターを見ている端末で共有する。"""

    def __init__(self, mon):
        self.mon = dict(mon)
        self.key = mon_key(mon)
        self.subs = {}          # 端末 -> 欲しいフレームレート
        self.wakes = {}         # 端末 -> (イベントループ, 新しい画面を知らせる Event)
        self.lock = threading.Lock()
        self.latest = None      # 最新の画面（高さ×幅×4 の BGRA）
        self.version = 0        # 画面が変わるたびに増える
        self.error = None
        self.method = None
        self.published = 0
        # 「すべて」（複数モニターをまとめた画面）は GPU 側に対応する画面がないので CPU で撮る
        combined = len(MONITORS) > 2 and self.key == mon_key(MONITORS[0])
        self.use_dx = USE_DX and not combined
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def subscribe(self, sid, fps, loop, wake):
        with self.lock:
            self.subs[sid] = fps
            self.wakes[sid] = (loop, wake)

    def unsubscribe(self, sid):
        with self.lock:
            self.subs.pop(sid, None)
            self.wakes.pop(sid, None)

    def _mss_frame(self):
        shot = get_sct().grab(self.mon)
        return np.frombuffer(shot.bgra, dtype=np.uint8).reshape(shot.height, shot.width, 4)

    def _publish(self, frame):
        self.latest = frame
        self.version += 1
        self.published += 1  # 統計用（撮影できた枚数）
        with self.lock:
            wakes = list(self.wakes.values())
        for loop, wake in wakes:
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass  # サーバーの終了中

    def run(self):
        cam, dx_fail, idle_since, dx_next = None, 0, None, 0.0
        DX_GIVE_UP = 6  # この回数続けて失敗したら、このモニターは CPU のままにする
        try:
            while True:
                with self.lock:
                    fps = max(self.subs.values(), default=0)
                if not fps:  # 誰も見ていない状態が続いたら止める
                    idle_since = idle_since or time.monotonic()
                    if time.monotonic() - idle_since > 5:
                        break
                    time.sleep(0.2)
                    continue
                idle_since = None
                t0 = time.monotonic()
                try:
                    frame = None
                    if self.use_dx and dx_fail < DX_GIVE_UP and t0 >= dx_next:
                        try:
                            if cam is None:
                                with DX_LOCK:
                                    if dx_fail:
                                        refresh_dx_factory()  # 画面の一覧を取り直す
                                    cam = dx_camera_for(self.mon)
                                if cam is None:
                                    raise RuntimeError("GPU の出力が見つかりません")
                                if dx_fail:
                                    print("GPU での撮影を作り直しました")
                            frame = cam.grab()  # 変化がなければ None
                            if frame is not None:
                                self.method = "GPU"
                            dx_fail = 0
                        except Exception as e:
                            # 全画面アプリの切り替え・UAC・解像度変更などで「撮影の権利」を失うことがある
                            dx_fail += 1
                            print(f"GPU での撮影に失敗しました（{dx_fail} 回目）:", e)
                            try:
                                cam.release()
                            except Exception:
                                pass
                            cam = None
                            dx_next = time.monotonic() + min(30, 2 * dx_fail)  # 少し待ってから作り直す
                            if dx_fail >= DX_GIVE_UP:
                                print("このモニターは CPU（mss）で撮影します")
                    cpu_now = (not self.use_dx) or dx_fail >= DX_GIVE_UP or cam is None
                    if frame is None and (self.latest is None or cpu_now):
                        # CPU 方式、GPU を作り直すまでのつなぎ、または GPU 方式の最初の 1 枚
                        frame = self._mss_frame()
                        if self.latest is not None and np.array_equal(frame, self.latest):
                            frame = None
                        elif cpu_now:
                            self.method = "CPU"
                    if frame is not None:
                        self._publish(np.ascontiguousarray(frame))
                    self.error = None
                except Exception as e:
                    # ロック画面・UAC の確認画面などでは撮影できない
                    if self.error is None:
                        print("画面を撮影できません（ロック画面や UAC の確認画面の可能性）:", e)
                    self.error = str(e)
                    reset_sct()
                    if cam is not None:
                        try:
                            cam.release()
                        except Exception:
                            pass
                        cam = None
                    time.sleep(1)
                    continue
                time.sleep(max(0.0, 1 / fps - (time.monotonic() - t0)))
        finally:
            with GRABBERS_LOCK:
                if GRABBERS.get(self.key) is self:
                    del GRABBERS[self.key]
            if cam is not None:
                try:
                    cam.release()
                except Exception:
                    pass
            reset_sct()


GRABBERS = {}
GRABBERS_LOCK = threading.Lock()


def get_grabber(mon):
    with GRABBERS_LOCK:
        g = GRABBERS.get(mon_key(mon))
        if g is None or not g.thread.is_alive():
            g = GRABBERS[mon_key(mon)] = Grabber(mon)
        return g


TILE = 64  # 変化を調べるマス目の大きさ（JPEG のブロックにそろえて 16 の倍数）


def _jpeg(img, quality):
    buf = io.BytesIO()
    # 最高画質では色を間引かず（4:4:4）、文字のにじみを減らす
    img.save(buf, "JPEG", quality=quality, subsampling=0 if quality >= 90 else 2)
    return buf.getvalue()


class Encoder:
    """端末ごとに「前に送った画面」を覚えておき、変わったマス目だけを送る。"""

    def __init__(self):
        self.prev = None

    def encode(self, frame, scale, quality):
        h, w = frame.shape[:2]
        img = Image.frombuffer("RGB", (w, h), frame, "raw", "BGRX", 0, 1)
        if scale < 0.999:
            img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))),
                             Image.BILINEAR, reducing_gap=2.0)
        arr = np.asarray(img)
        prev, self.prev = self.prev, arr
        W, H = img.width, img.height
        if prev is None or prev.shape != arr.shape:
            return b"\x10" + _jpeg(img, quality)  # 画面全体

        # マス目ごとに変化を調べる
        th, tw = -(-H // TILE), -(-W // TILE)
        # 色の 3 要素を横に並べたまま比べる（axis=2 でまとめるより 5 倍以上速い）
        diff = np.zeros((th * TILE, tw * TILE * 3), dtype=bool)
        diff[:H, :W * 3] = (arr != prev).reshape(H, W * 3)
        tiles = diff.reshape(th, TILE, tw, TILE * 3).any(axis=(1, 3))
        n = int(tiles.sum())
        if n == 0:
            return None
        if n > tiles.size * 0.45:
            return b"\x10" + _jpeg(img, quality)  # 大きく変わったら全体を送るほうが軽い

        # 横に続くマスをまとめ、さらに真下に同じ幅で続くものを縦にもまとめる
        rects, open_ = [], {}
        for r in range(th):
            row = tiles[r]
            runs, c = [], 0
            while c < tw:
                if row[c]:
                    c0 = c
                    while c < tw and row[c]:
                        c += 1
                    runs.append((c0, c))
                else:
                    c += 1
            new_open = {}
            for run in runs:
                if run in open_:
                    rect = open_.pop(run)
                    rect[3] += 1
                else:
                    rect = [run[0], r, run[1] - run[0], 1]
                    rects.append(rect)
                new_open[run] = rect
            open_ = new_open
        if len(rects) > 64:
            return b"\x10" + _jpeg(img, quality)

        out = [b"\x11", struct.pack("<HHH", W, H, len(rects))]
        for cx, cy, cw, ch in rects:
            x, y = cx * TILE, cy * TILE
            x1, y1 = min(W, (cx + cw) * TILE), min(H, (cy + ch) * TILE)
            j = _jpeg(img.crop((x, y, x1, y1)), quality)
            out.append(struct.pack("<HHHHI", x, y, x1 - x, y1 - y, len(j)))
            out.append(j)
        return b"".join(out)


# ---------------- H.264（動画用の圧縮方式） ----------------
# 変わった部分だけでなく「前の画面との違い」をまとめて送るので、動画やスクロールで通信量がずっと少ない。
# PyAV（pip install av）が入っていれば使える。GPU の圧縮機能を順に試し、だめなら CPU（libx264）を使う。
try:
    import av
    from av.video.frame import PictureType
    from fractions import Fraction
except Exception:
    av = None

H264_ORDER = ["h264_nvenc", "h264_qsv", "h264_amf", "h264_mf", "libx264"]
# RD_H264=libx264 のように指定すると、その方式だけを使う（うまく再生できないときの切り分け用）
if os.environ.get("RD_H264"):
    H264_ORDER = [x.strip() for x in os.environ["RD_H264"].split(",") if x.strip()]
H264_BAD = set()          # 開けなかった方式（PC ごとに一度だけ試す）
H264_VARIANT = {}         # 方式ごとに、開けた設定の番号
H264_LOCK = threading.Lock()
# 画質メニューの quality → (ビットレート, libx264 の crf)
H264_RATE = {50: (1_500_000, 32), 65: (4_000_000, 28), 85: (8_000_000, 23), 93: (16_000_000, 19)}


def _nal_units(data):
    """Annex B 形式（00 00 01 区切り）の NAL を (種類, 区切り込みのバイト列) で返す。"""
    out, i, n = [], 0, len(data)
    starts = []
    while i < n - 3:
        if data[i] == 0 and data[i + 1] == 0 and (data[i + 2] == 1 or (data[i + 2] == 0 and data[i + 3] == 1)):
            starts.append(i)
            i += 3 if data[i + 2] == 1 else 4
        else:
            i += 1
    for k, st in enumerate(starts):
        end = starts[k + 1] if k + 1 < len(starts) else n
        hdr = st + (3 if data[st + 2] == 1 else 4)
        if hdr < n:
            out.append((data[hdr] & 0x1F, data[st:end]))
    return out


class _Bits:
    """SPS を 1 ビットずつ読む。"""

    def __init__(self, data):
        self.s = "".join(f"{b:08b}" for b in data)
        self.p = 0

    def u(self, n):
        v = self.s[self.p:self.p + n]
        if len(v) < n:
            raise ValueError("SPS が途中で終わっています")
        self.p += n
        return int(v, 2) if n else 0

    def ue(self):
        z = 0
        while self.u(1) == 0:
            z += 1
            if z > 32:
                raise ValueError("SPS の値が正しくありません")
        return (1 << z) - 1 + self.u(z)


def _ue(v):
    b = f"{v + 1:b}"
    return "0" * (len(b) - 1) + b


def sps_no_reorder(nal, reorder=0):
    """SPS（区切り込み）に「画面の順番の入れ替えはない」と書き込んで返す。

    GPU の圧縮機能によってはこれが書かれず、再生側が入れ替えに備えて 1〜2 枚待つので、その分遅れる。
    B フレームは使わない（max_b_frames=0）ので、入れ替えは起きない。読めない形なら ValueError。
    """
    n = 4 if nal[2] == 0 else 3
    b = _Bits(nal[n:n + 1] + nal[n + 1:].replace(b"\0\0\3", b"\0\0"))
    b.u(8)
    profile = b.u(8)
    b.u(16)
    b.ue()
    if profile in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
        if b.ue() == 3:
            b.u(1)
        b.ue(), b.ue(), b.u(1)
        if b.u(1):
            raise ValueError("量子化行列つきの SPS には対応していません")
    b.ue()
    poc = b.ue()
    if poc == 0:
        b.ue()
    elif poc == 1:
        b.u(1), b.ue(), b.ue()
        for _ in range(b.ue()):
            b.ue()
    refs = b.ue()
    b.u(1), b.ue(), b.ue()
    if not b.u(1):
        b.u(1)
    b.u(1)
    if b.u(1):
        b.ue(), b.ue(), b.ue(), b.ue()
    if b.u(1):  # VUI がある。bitstream_restriction の手前まで読み進める
        if b.u(1) and b.u(8) == 255:
            b.u(32)
        if b.u(1):
            b.u(1)
        if b.u(1):
            b.u(4)
            if b.u(1):
                b.u(24)
        if b.u(1):
            b.ue(), b.ue()
        if b.u(1):
            b.u(65)
        hrd = 0
        for _ in range(2):
            if b.u(1):
                hrd = 1
                cnt = b.ue() + 1
                b.u(8)
                for _ in range(cnt):
                    b.ue(), b.ue(), b.u(1)
                b.u(20)
        if hrd:
            b.u(1)
        b.u(1)
        head = b.s[:b.p]
    else:
        head = b.s[:b.p - 1] + "1" + "0" * 8  # VUI あり、中身の各項目はなし
    # restriction あり、mv はみ出し可、サイズ制限は標準値、入れ替え枚数、ためる枚数
    bits = head + "11" + _ue(2) + _ue(1) + _ue(15) + _ue(15) + _ue(reorder) + _ue(max(refs, reorder, 1)) + "1"
    bits += "0" * (-len(bits) % 8)
    raw = int(bits, 2).to_bytes(len(bits) // 8, "big")
    out, zeros = bytearray(nal[:n]), 0
    for c in raw:  # 00 00 0x が区切りと間違われないように 03 をはさむ
        if zeros >= 2 and c <= 3:
            out.append(3)
            zeros = 0
        out.append(c)
        zeros = zeros + 1 if c == 0 else 0
    return bytes(out)


class H264Encoder:
    def __init__(self):
        self.ctx = None
        self.cfg = None
        self.name = None
        self.t0 = time.monotonic()
        self.last_pts = -1
        self.headers = b""  # SPS と PPS（キーフレームに付いていなければ付け足す）

    def _option_sets(self, name, rate, crf):
        """その方式で試す設定を、低遅延の設定が多い順に並べる。GPU の世代によっては一部の機能に
        対応しておらず、開くこと自体が失敗するので、だめなら設定を減らして試し直す。"""
        if name == "libx264":
            return [{"preset": "ultrafast", "tune": "zerolatency", "crf": str(crf),
                     "maxrate": str(rate * 2), "bufsize": str(rate),
                     "x264-params": "repeat-headers=1"}]
        if name == "h264_qsv":
            # max_dec_frame_buffering=1: 再生側に「何枚もためずにすぐ出してよい」と伝える
            # forced_idr=1: 画面全体を送るときは必ず IDR にする（Chrome は IDR からしか再生できない）
            return [
                {"preset": "veryfast", "async_depth": "1", "max_dec_frame_buffering": "1",
                 "low_delay_brc": "1", "look_ahead": "0", "forced_idr": "1"},
                {"preset": "veryfast", "async_depth": "1", "max_dec_frame_buffering": "1",
                 "forced_idr": "1"},
                {"preset": "veryfast", "async_depth": "1", "forced_idr": "1"},
                {"preset": "veryfast", "async_depth": "1"},
            ]
        if name == "h264_nvenc":
            return [{"preset": "p1", "tune": "ull", "zerolatency": "1", "rc": "cbr",
                     "forced-idr": "1", "delay": "0"},
                    {"preset": "p1", "zerolatency": "1", "forced-idr": "1"}, {}]
        if name == "h264_amf":
            return [{"usage": "ultralowlatency", "quality": "speed", "rc": "cbr", "forced_idr": "1"},
                    {"usage": "lowlatency"}, {}]
        if name == "h264_mf":
            return [{"scenario": "display_remoting", "rate_control": "cbr"}, {}]
        return [{}]

    def _open(self, w, h, quality, fps):
        rate, crf = H264_RATE.get(quality, (8_000_000, 23))
        for name in H264_ORDER:
            with H264_LOCK:
                if name in H264_BAD:
                    continue
                start_at = H264_VARIANT.get(name, 0)  # 前に開けた設定から試す
            sets = self._option_sets(name, rate, crf)
            last_err = None
            for i in range(start_at, len(sets)):
                try:
                    c = av.CodecContext.create(name, "w")
                    c.width, c.height = w, h
                    c.time_base = Fraction(1, 1000)
                    c.framerate = Fraction(max(1, fps), 1)
                    c.pix_fmt = "yuv420p" if name == "libx264" else "nv12"
                    c.gop_size = 600
                    c.max_b_frames = 0
                    if name != "libx264":
                        c.bit_rate = rate
                    c.options = dict(sets[i])
                    c.open()
                    with H264_LOCK:
                        H264_VARIANT[name] = i
                    note = "" if i == 0 else f"（設定を {len(sets) - i} 段階に減らして）"
                    print(f"H.264 の圧縮に {name} を使います{note}（{w}x{h}）")
                    return c, name
                except Exception as e:
                    last_err = e
            with H264_LOCK:
                H264_BAD.add(name)
            print(f"  H.264 の {name} は使えません:", str(last_err).splitlines()[0][:100])
        return None, None

    def encode(self, frame, scale, quality, fps, force):
        h0, w0 = frame.shape[:2]
        w = max(16, int(w0 * scale) // 2 * 2)
        h = max(16, int(h0 * scale) // 2 * 2)
        cfg = (w, h, quality)
        if self.ctx is None or self.cfg != cfg:
            self.ctx, self.name = self._open(w, h, quality, fps)
            self.cfg = cfg
            self.headers = b""
            force = True
            if self.ctx is None:
                raise RuntimeError("H.264 の圧縮方式がどれも使えません")
        vf = av.VideoFrame.from_ndarray(frame, format="bgra")
        vf = vf.reformat(width=w, height=h, format=self.ctx.pix_fmt)
        pts = int((time.monotonic() - self.t0) * 1000)
        self.last_pts = pts = max(pts, self.last_pts + 1)
        vf.pts = pts
        if force:
            vf.pict_type = PictureType.I
        try:
            packets = self.ctx.encode(vf)
        except Exception:
            # 圧縮の途中で失敗したら、その方式は使わずに作り直す
            with H264_LOCK:
                H264_BAD.add(self.name)
            self.ctx = None
            raise
        data = b"".join(bytes(pk) for pk in packets)
        if not data:
            return None
        nals = _nal_units(data)
        if self.name != "libx264" and any(t == 7 for t, _ in nals):  # libx264 は初めから書いてくれる
            try:
                nals = [(t, sps_no_reorder(b) if t == 7 else b) for t, b in nals]
                data = b"".join(b for _, b in nals)
            except (ValueError, IndexError) as e:
                print("  SPS を書き換えられないので、そのまま送ります:", e)
        # キーフレームかどうかは、中身に IDR（NAL の種類 5）があるかで決める。
        # 圧縮の部品によっては、IDR ではない I フレームもキーフレームと申告するため
        key = any(t == 5 for t, _ in nals)
        hdrs = b"".join(b for t, b in nals if t in (7, 8))
        if hdrs:
            self.headers = hdrs
        elif key and self.headers:
            data = self.headers + data
        # 先頭: 0x12、キーフレームか、幅、高さ
        return b"\x12" + struct.pack("<BHH", 1 if key else 0, w, h) + data



# このファイルの中身から作る版の番号。統計に出して、新しい版で動いているかを確かめられるようにする
with open(os.path.abspath(__file__), "rb") as _f:
    APP_VER = hashlib.sha256(_f.read().replace(b"\r\n", b"\n")).hexdigest()[:6]

MON_VER = 0  # モニター構成が変わるたびに増える


def enum_monitors():
    # キャプチャと同じ mss を使い回し、モニター一覧のキャッシュだけ消して数え直す。
    # （別の mss を作って閉じると、キャプチャ側の部品まで解放されて映像が止まるため）
    sct = get_sct()
    try:
        sct._monitors = None  # mss のどのバージョンでも「未取得」として数え直される
    except Exception:
        pass
    return [dict(m) for m in sct.monitors]


def mon_of(state):
    return MONITORS[min(state["mon"], len(MONITORS) - 1)]


def info_message():
    return json.dumps({
        "t": "info",
        "default": min(MONITOR_INDEX, len(MONITORS) - 1),
        "h264": av is not None,
        "clip": CLIP_OK,
        "ver": APP_VER,
        "monitors": [{"w": m["width"], "h": m["height"], "l": m["left"], "t": m["top"]}
                     for m in MONITORS],
    })


async def monitor_watcher():
    """解像度や配置の変更を 2 秒ごとに確認する。"""
    global MONITORS, MON_VER
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(2)
        try:
            new = await loop.run_in_executor(CAP_EXEC, enum_monitors)
        except Exception as e:
            print("モニター確認エラー:", e)
            continue
        if len(new) >= 2 and new != MONITORS:
            MONITORS = new
            MON_VER += 1
            print("モニター構成が変わりました:",
                  ", ".join(f"[{i}] {m['width']}x{m['height']}" for i, m in enumerate(new)))


FRAME_CHUNK = 16 * 1024


async def sender(ws, state):
    loop = asyncio.get_running_loop()
    enc = Encoder()
    ver = MON_VER
    sid = id(state)
    grabber, seen, failing = None, -1, False
    h264, h264_dead, was_h264, last_change = None, False, False, 0.0
    wake, due = asyncio.Event(), loop.time()
    try:
        while not ws.closed:
            wake.clear()
            if ver != MON_VER:
                ver = MON_VER
                state["mon"] = min(state["mon"], len(MONITORS) - 1)
                async with state["lock"]:
                    await ws.send_str(info_message())
                state["force"] = True
            mon = mon_of(state)
            if grabber is None or grabber.key != mon_key(mon) or not grabber.thread.is_alive():
                if grabber is not None:
                    grabber.unsubscribe(sid)
                grabber = get_grabber(mon)
                seen = -1
                state["force"] = True
            grabber.subscribe(sid, state["fps"], loop, wake)
            state["grabber"] = grabber

            if grabber.error and not failing:
                failing = True
                async with state["lock"]:
                    await ws.send_str(json.dumps({"t": "blocked"}))
            elif not grabber.error and failing:
                failing = False
                print("画面の撮影を再開しました")
                async with state["lock"]:
                    await ws.send_str(json.dumps({"t": "unblocked"}))

            force = state.pop("force", False)
            if force:
                enc.prev = None
            use_h264 = state.get("codec") == "h264" and av is not None and not h264_dead
            if use_h264 and h264 is None:
                h264 = H264Encoder()
            if use_h264 != was_h264:  # 方式を切り替えたら、最初は画面全体から
                force, was_h264 = True, use_h264
            frame = grabber.latest
            now = loop.time()
            changed = frame is not None and grabber.version != seen
            if changed:
                last_change = now
            # H.264 は、変化が止まったあとも少しの間だけ同じ画面を送り続けて、画質を仕上げる
            settle = use_h264 and frame is not None and now - last_change < 0.5
            if frame is not None and (changed or force or settle):
                seen = grabber.version
                t_enc = loop.time()
                data = None
                if use_h264:
                    try:
                        data = await loop.run_in_executor(
                            state["exec"], h264.encode, frame, state["scale"], state["quality"],
                            state["fps"], force)
                        state["codec_name"] = "H.264 " + (h264.name or "")
                    except Exception as e:
                        print("H.264 の圧縮に失敗しました。JPEG に切り替えます:", e)
                        h264_dead = True
                        state["force"] = True
                        async with state["lock"]:
                            await ws.send_str(json.dumps({"t": "codec", "name": "jpeg"}))
                        continue
                else:
                    data = await loop.run_in_executor(
                        state["exec"], enc.encode, frame, state["scale"], state["quality"])
                    state["codec_name"] = "JPEG"
                if data:
                    st = state["st"]
                    st["frames"] += 1
                    st["bytes"] += len(data)
                    st["enc"] += (loop.time() - t_enc) * 1000
                    # 映像を小分けにして送り、合間にカーソル位置や音声を割り込ませる。
                    # 先頭 1 バイト: 3 = 映像の途中、1 = 映像の最後
                    for i in range(0, len(data), FRAME_CHUNK):
                        part = data[i:i + FRAME_CHUNK]
                        head = b"\x01" if i + FRAME_CHUNK >= len(data) else b"\x03"
                        async with state["lock"]:
                            await ws.send_bytes(head + part)
            # 次の画面が撮れたら、すぐに起きて送る。時間を決めて待つと、Windows では約 16ms 刻みでしか
            # 待てないため、毎回寝過ごして 30fps のはずが 22fps ほどに落ちる。
            # 変化がないときは少し長めの間隔で回る（仕上げの同じ画面が、次の新しい画面を待たせないように）
            period = 1 / state["fps"]
            due = max(due + period, loop.time() - period)
            try:
                await asyncio.wait_for(wake.wait(), max(period * 1.5, 0.06))
            except asyncio.TimeoutError:
                continue
            # ほかの端末がもっと高い fps で見ているときは、この端末の fps まで間引く
            ahead = due - loop.time()
            if ahead > period / 2:
                await asyncio.sleep(ahead)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    except Exception as e:
        print("映像の送信エラー:", e)
    finally:
        if grabber is not None:
            grabber.unsubscribe(sid)


# ---------------- 音声（PC で鳴っている音をそのまま送る） ----------------
try:
    import numpy as np
    import pyaudiowpatch as pyaudio
except Exception:
    pyaudio = None


def _offer(q, pkt):
    if q.full():  # 遅れているときは古い音を捨てて、遅延をためない
        try:
            q.get_nowait()
        except asyncio.QueueEmpty:
            pass
    q.put_nowait(pkt)


def mulaw_encode(a):
    """16 ビットの音を、電話と同じ μ-law 方式で 8 ビットに圧縮する（データ量が半分になる）。"""
    x = a.astype(np.int32)
    sign = (x < 0).astype(np.int32) << 7
    x = np.minimum(np.abs(x), 32635) + 132
    exp = np.floor(np.log2(x)).astype(np.int32) - 7
    mant = (x >> (exp + 3)) & 0x0F
    return (~(sign | (exp << 4) | mant) & 0xFF).astype(np.uint8)


class AudioHub:
    """WASAPI ループバックで既定のスピーカーの音を録り、接続中の各ブラウザに配る。"""

    def __init__(self):
        self.subs = set()
        self.lock = threading.Lock()
        self.thread = None
        self.ready = threading.Event()
        self.fmt = None
        self.error = None
        self.loop = None

    def subscribe(self, q, loop):
        self.loop = loop
        with self.lock:
            self.subs.add(q)
            if self.thread is None or not self.thread.is_alive():
                self.ready.clear()
                self.error = None
                self.thread = threading.Thread(target=self.run, daemon=True)
                self.thread.start()

    def unsubscribe(self, q):
        with self.lock:
            self.subs.discard(q)

    def run(self):
        try:
            if pyaudio is None:
                raise RuntimeError("pyaudiowpatch / numpy がインストールされていません")
            p = pyaudio.PyAudio()
            wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
            dev = p.get_device_info_by_index(wasapi["defaultOutputDevice"])
            if not dev.get("isLoopbackDevice"):
                for lb in p.get_loopback_device_info_generator():
                    if dev["name"] in lb["name"]:
                        dev = lb
                        break
                else:
                    raise RuntimeError("スピーカーのループバック録音ができません")
            nch = int(dev["maxInputChannels"])
            ch = min(2, nch)
            rate = int(dev["defaultSampleRate"])
            dec = 2 if rate >= 44100 else 1  # 48kHz → 24kHz に落として通信量を半分に
            chunk = rate * 60 // 1000  # 60ms ごとにまとめて送る（細かすぎると映像の邪魔になる）
            stream = p.open(format=pyaudio.paInt16, channels=nch, rate=rate, input=True,
                            input_device_index=dev["index"], frames_per_buffer=chunk)
            self.fmt = {"rate": rate // dec, "ch": ch, "codec": "mulaw"}
            print(f"音声: {dev['name']} を {rate // dec}Hz {ch}ch で送信")
            self.ready.set()
            while True:
                data = stream.read(chunk, exception_on_overflow=False)
                with self.lock:
                    subs = list(self.subs)
                if not subs:
                    continue
                a = np.frombuffer(data, dtype=np.int16).reshape(-1, nch)[:, :ch]
                if dec == 2:
                    n = len(a) // 2 * 2
                    a = ((a[0:n:2].astype(np.int32) + a[1:n:2]) // 2).astype(np.int16)
                # 先頭 2 バイト = 音声（2 バイト目の 1 は μ-law で圧縮済みの印）
                pkt = b"\x02\x01" + mulaw_encode(a).tobytes()
                for q in subs:
                    self.loop.call_soon_threadsafe(_offer, q, pkt)
        except Exception as e:
            self.error = str(e)
            print("音声エラー:", e)
            self.ready.set()


AUDIO = AudioHub()


async def audio_sender(ws, state, q):
    try:
        while not ws.closed:
            pkt = await q.get()
            async with state["lock"]:
                await ws.send_bytes(pkt)
    except (ConnectionResetError, asyncio.CancelledError):
        pass


# ---------------- カーソルの形 ----------------
if sys.platform == "win32":
    from ctypes import wintypes

    class CURSORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                    ("hCursor", wintypes.HANDLE), ("ptScreenPos", wintypes.POINT)]

    _u32 = ctypes.windll.user32
    _u32.LoadCursorW.restype = wintypes.HANDLE
    _u32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
    _u32.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
    # Windows 標準カーソル → ブラウザのカーソル名
    _IDC = {32512: "default", 32513: "text", 32514: "wait", 32515: "crosshair",
            32642: "nwse-resize", 32643: "nesw-resize", 32644: "ew-resize",
            32645: "ns-resize", 32646: "move", 32648: "not-allowed",
            32649: "pointer", 32650: "progress", 32651: "help"}
    CURSOR_MAP = {}
    for _id, _name in _IDC.items():
        _h = _u32.LoadCursorW(None, ctypes.c_void_p(_id))
        if _h:
            CURSOR_MAP[_h] = _name

    def cursor_info():
        """(形の名前, カーソルのハンドル) を返す。"""
        ci = CURSORINFO()
        ci.cbSize = ctypes.sizeof(CURSORINFO)
        if not _u32.GetCursorInfo(ctypes.byref(ci)):
            return "default", None
        if not ci.flags & 1:  # 文字入力中などでカーソルが隠れている
            # マウスがつながっていない PC では Windows がずっとカーソルを隠すので、
            # その場合は隠さずに矢印として扱う
            if _u32.GetSystemMetrics(19):  # 19 = SM_MOUSEPRESENT
                return "none", None
            return "default", None
        # 標準以外のカーソル（ドラッグ中のアイコン付きなど）は "custom"
        return CURSOR_MAP.get(ci.hCursor, "custom"), ci.hCursor

    # --- カーソルの本物の画像を取り出す ---
    class ICONINFO(ctypes.Structure):
        _fields_ = [("fIcon", wintypes.BOOL), ("xHotspot", wintypes.DWORD),
                    ("yHotspot", wintypes.DWORD), ("hbmMask", wintypes.HBITMAP),
                    ("hbmColor", wintypes.HBITMAP)]

    class BITMAP(ctypes.Structure):
        _fields_ = [("bmType", wintypes.LONG), ("bmWidth", wintypes.LONG),
                    ("bmHeight", wintypes.LONG), ("bmWidthBytes", wintypes.LONG),
                    ("bmPlanes", wintypes.WORD), ("bmBitsPixel", wintypes.WORD),
                    ("bmBits", ctypes.c_void_p)]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                    ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                    ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                    ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD)]

    _g32 = ctypes.windll.gdi32
    _H = wintypes.HANDLE
    _u32.GetIconInfo.argtypes = [_H, ctypes.POINTER(ICONINFO)]
    _u32.GetDC.restype = _H
    _u32.GetDC.argtypes = [_H]
    _u32.ReleaseDC.argtypes = [_H, _H]
    _u32.FillRect.argtypes = [_H, ctypes.POINTER(wintypes.RECT), _H]
    _u32.DrawIconEx.argtypes = [_H, ctypes.c_int, ctypes.c_int, _H, ctypes.c_int, ctypes.c_int,
                                wintypes.UINT, _H, wintypes.UINT]
    _g32.CreateCompatibleDC.restype = _H
    _g32.CreateCompatibleDC.argtypes = [_H]
    _g32.CreateCompatibleBitmap.restype = _H
    _g32.CreateCompatibleBitmap.argtypes = [_H, ctypes.c_int, ctypes.c_int]
    _g32.SelectObject.restype = _H
    _g32.SelectObject.argtypes = [_H, _H]
    _g32.CreateSolidBrush.restype = _H
    _g32.CreateSolidBrush.argtypes = [wintypes.DWORD]
    _g32.DeleteObject.argtypes = [_H]
    _g32.DeleteDC.argtypes = [_H]
    _g32.GetObjectW.argtypes = [_H, ctypes.c_int, ctypes.c_void_p]
    _g32.GetDIBits.argtypes = [_H, _H, wintypes.UINT, wintypes.UINT, ctypes.c_void_p,
                               ctypes.c_void_p, wintypes.UINT]

    def _render_cursor(hcur, w, h, bg):
        screen = _u32.GetDC(None)
        dc = _g32.CreateCompatibleDC(screen)
        bmp = _g32.CreateCompatibleBitmap(screen, w, h)
        old = _g32.SelectObject(dc, bmp)
        try:
            brush = _g32.CreateSolidBrush(bg)
            _u32.FillRect(dc, ctypes.byref(wintypes.RECT(0, 0, w, h)), brush)
            _g32.DeleteObject(brush)
            _u32.DrawIconEx(dc, 0, 0, hcur, w, h, 0, None, 3)  # 3 = DI_NORMAL
            bih = BITMAPINFOHEADER(biSize=ctypes.sizeof(BITMAPINFOHEADER), biWidth=w,
                                   biHeight=-h, biPlanes=1, biBitCount=32, biCompression=0)
            buf = (ctypes.c_ubyte * (w * h * 4))()
            _g32.SelectObject(dc, old)
            _g32.GetDIBits(dc, bmp, 0, h, buf, ctypes.byref(bih), 0)
            return np.frombuffer(bytes(buf), dtype=np.uint8).reshape(h, w, 4)[:, :, :3].astype(np.int32)
        finally:
            _g32.DeleteObject(bmp)
            _g32.DeleteDC(dc)
            _u32.ReleaseDC(None, screen)

    def cursor_image(hcur):
        """カーソルを黒と白の背景に描いて比べ、透明度つきの PNG にする。"""
        ii = ICONINFO()
        if not _u32.GetIconInfo(hcur, ctypes.byref(ii)):
            return None
        try:
            bm = BITMAP()
            _g32.GetObjectW(ii.hbmColor or ii.hbmMask, ctypes.sizeof(BITMAP), ctypes.byref(bm))
            w = bm.bmWidth
            h = bm.bmHeight if ii.hbmColor else bm.bmHeight // 2  # 白黒カーソルは上下 2 枚組
            if not (0 < w <= 256 and 0 < h <= 256):
                return None
            black = _render_cursor(hcur, w, h, 0x000000)
            white = _render_cursor(hcur, w, h, 0xFFFFFF)
            alpha = np.clip(255 - (white - black).mean(axis=2), 0, 255)
            a = np.maximum(alpha, 1)[..., None]
            color = np.clip(black * 255 / a, 0, 255)  # 黒背景の色を透明度で割り戻す
            rgba = np.dstack([color[..., 2], color[..., 1], color[..., 0], alpha]).astype(np.uint8)
            out = io.BytesIO()
            Image.fromarray(rgba, "RGBA").save(out, "PNG")
            return {"png": out.getvalue(), "hx": int(ii.xHotspot), "hy": int(ii.yHotspot),
                    "w": w, "h": h}
        finally:
            for hb in (ii.hbmMask, ii.hbmColor):
                if hb:
                    _g32.DeleteObject(hb)

    def left_button_down():
        return bool(_u32.GetAsyncKeyState(0x01) & 0x8000)  # 0x01 = VK_LBUTTON
else:
    def cursor_info():
        return "default", None

    def cursor_image(hcur):
        return None

    def left_button_down():
        return False


CURSOR_IMAGES = {}  # カーソルのハンドル -> 番号と画像（形が変わったときだけ作って送る）
_CURSOR_IDS = __import__("itertools").count(1)


def get_cursor_image(hcur):
    if not hcur:
        return None
    hit = CURSOR_IMAGES.get(hcur)
    if hit is None:
        if len(CURSOR_IMAGES) > 64:
            CURSOR_IMAGES.clear()
        try:
            img = cursor_image(hcur)
        except Exception as e:
            print("カーソルの画像を取り出せませんでした:", e)
            img = None
        hit = CURSOR_IMAGES[hcur] = (next(_CURSOR_IDS), img)
    return hit


async def stats_sender(ws, state):
    """統計表示がオンのとき、1 秒ごとに Windows 側の数字を送る。"""
    last_pub, last_t = None, time.monotonic()
    try:
        while not ws.closed:
            await asyncio.sleep(1)
            now = time.monotonic()
            st = state["st"]
            g = state.get("grabber")
            pub = g.published if g else 0
            if state.get("stats"):
                dt = max(1e-3, now - last_t)
                msg = {"t": "stats",
                       "sent_fps": round(st["frames"] / dt, 1),
                       "kbps": round(st["bytes"] * 8 / 1000 / dt),
                       "enc_ms": round(st["enc"] / st["frames"], 1) if st["frames"] else 0,
                       "cap_fps": round((pub - last_pub) / dt, 1) if last_pub is not None and g else 0,
                       "method": (g.method if g else None) or "-",
                       "codec": state.get("codec_name", "-"),
                       "target_fps": state["fps"]}
                async with state["lock"]:
                    await ws.send_str(json.dumps(msg))
            st["frames"] = st["bytes"] = 0
            st["enc"] = 0.0
            last_pub, last_t = pub, now
    except (ConnectionResetError, asyncio.CancelledError):
        pass


async def cursor_sender(ws, state):
    """カーソル位置だけを小さなデータで頻繁に送る（映像より速く届く）。"""
    last = None
    sent_imgs = set()
    try:
        while not ws.closed:
            await asyncio.sleep(1 / 120)
            mon = mon_of(state)
            try:
                cx, cy = mouse.position
            except Exception:
                continue
            if mon["left"] <= cx < mon["left"] + mon["width"] and mon["top"] <= cy < mon["top"] + mon["height"]:
                p = [round((cx - mon["left"]) / mon["width"], 5), round((cy - mon["top"]) / mon["height"], 5)]
            else:
                p = None
            try:
                shape, hcur = cursor_info()
            except Exception:
                shape, hcur = "default", None
            ci = None
            hit = get_cursor_image(hcur) if shape != "none" else None
            if hit and hit[1]:
                ci = hit[0]
                if ci not in sent_imgs:  # 初めての形なら、先に画像を送る
                    sent_imgs.add(ci)
                    img = hit[1]
                    async with state["lock"]:
                        await ws.send_str(json.dumps({
                            "t": "curimg", "id": ci, "hx": img["hx"], "hy": img["hy"],
                            "w": img["w"], "h": img["h"],
                            "png": base64.b64encode(img["png"]).decode()}))
            try:
                held = left_button_down()
            except Exception:
                held = False
            key = (tuple(p) if p else None, state.get("ack", 0), shape, held, ci)
            if key == last:
                continue
            last = key
            async with state["lock"]:
                await ws.send_str(json.dumps({"t": "cur", "p": p, "ack": state.get("ack", 0),
                                              "c": shape, "b": 1 if held else 0, "ci": ci}))
    except (ConnectionResetError, asyncio.CancelledError):
        pass


async def set_audio(ws, state, on):
    if on and state.get("audio_task") is None:
        q = asyncio.Queue(maxsize=4)  # 0.24 秒分より古い音はためずに捨てる
        AUDIO.subscribe(q, asyncio.get_running_loop())
        await asyncio.to_thread(AUDIO.ready.wait, 5)
        if AUDIO.error or not AUDIO.fmt:
            AUDIO.unsubscribe(q)
            msg = {"t": "audio_err", "msg": AUDIO.error or "音声の準備がタイムアウトしました"}
        else:
            state["audio_q"] = q
            state["audio_task"] = asyncio.create_task(audio_sender(ws, state, q))
            msg = {"t": "audio", **AUDIO.fmt}
        async with state["lock"]:
            await ws.send_str(json.dumps(msg))
    elif not on and state.get("audio_task") is not None:
        state["audio_task"].cancel()
        AUDIO.unsubscribe(state["audio_q"])
        state["audio_task"] = state["audio_q"] = None


# ---------------- コピー＆ペーストの共有（文字だけ） ----------------
CLIP_MAX = 300_000  # これより長い文字は共有しない（映像や操作が止まらないように）
CLIP_EXEC = ThreadPoolExecutor(max_workers=1)
CLIENTS = {}        # 認証の済んだ接続：ws -> state

if sys.platform == "win32":
    _cu = ctypes.WinDLL("user32", use_last_error=True)
    _ck = ctypes.WinDLL("kernel32", use_last_error=True)
    _cu.OpenClipboard.argtypes = [wintypes.HWND]
    _cu.GetClipboardData.restype = wintypes.HANDLE
    _cu.GetClipboardData.argtypes = [wintypes.UINT]
    _cu.SetClipboardData.restype = wintypes.HANDLE
    _cu.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    _cu.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    _cu.RegisterClipboardFormatW.restype = wintypes.UINT
    _cu.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    _cu.GetClipboardSequenceNumber.restype = wintypes.DWORD
    _cu.CreateWindowExW.restype = wintypes.HWND
    _cu.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                    wintypes.DWORD] + [ctypes.c_int] * 4 + [
                                    wintypes.HWND, wintypes.HANDLE, wintypes.HANDLE, ctypes.c_void_p]
    _cu.DestroyWindow.argtypes = [wintypes.HWND]
    _ck.GlobalAlloc.restype = wintypes.HGLOBAL
    _ck.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    _ck.GlobalLock.restype = ctypes.c_void_p
    _ck.GlobalSize.restype = ctypes.c_size_t
    for _f in (_ck.GlobalLock, _ck.GlobalUnlock, _ck.GlobalFree, _ck.GlobalSize):
        _f.argtypes = [wintypes.HGLOBAL]
    CF_UNICODETEXT = 13
    # パスワード管理アプリなどが「記録しないで」と付ける印。これが付いた内容は送らない
    CLIP_PRIVATE = _cu.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing")

    def clip_seq():
        """クリップボードの中身が変わるたびに増える番号。"""
        return _cu.GetClipboardSequenceNumber()

    def _clip_open(hwnd):
        for _ in range(15):  # ほかのアプリが使っている間は開けないので、少し待って試し直す
            if _cu.OpenClipboard(hwnd):
                return
            time.sleep(0.02)
        raise RuntimeError("ほかのアプリがクリップボードを使用中です")

    def clip_read():
        """クリップボードの文字を返す（文字がない・共有しない印がある場合は None）。"""
        if not _cu.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        _clip_open(None)
        try:
            if _cu.IsClipboardFormatAvailable(CLIP_PRIVATE):
                return None
            h = _cu.GetClipboardData(CF_UNICODETEXT)
            p = _ck.GlobalLock(h) if h else None
            if not p:
                return None
            try:
                raw = ctypes.string_at(p, _ck.GlobalSize(h) // 2 * 2)
            finally:
                _ck.GlobalUnlock(h)
        finally:
            _cu.CloseClipboard()
        return raw.decode("utf-16-le", "replace").split("\0", 1)[0].replace("\r\n", "\n")

    def clip_write(text):
        """文字をクリップボードに入れ、入れた後の番号を返す。"""
        text = text.replace("\0", "").replace("\r\n", "\n").replace("\n", "\r\n")
        raw = text.encode("utf-16-le", "replace") + b"\0\0"
        # 書き込みには持ち主のウィンドウが要るので、見えないものを一時的に作る（-3 = HWND_MESSAGE）
        hwnd = _cu.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, wintypes.HWND(-3), None, None, None)
        try:
            _clip_open(hwnd)
            try:
                h = _ck.GlobalAlloc(0x0002, len(raw))  # GMEM_MOVEABLE
                p = _ck.GlobalLock(h) if h else None
                if not p:
                    raise MemoryError("メモリを確保できません")
                ctypes.memmove(p, raw, len(raw))
                _ck.GlobalUnlock(h)
                _cu.EmptyClipboard()
                if not _cu.SetClipboardData(CF_UNICODETEXT, h):
                    _ck.GlobalFree(h)
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                _cu.CloseClipboard()
            return clip_seq()
        finally:
            if hwnd:
                _cu.DestroyWindow(hwnd)
    CLIP_OK = True
else:
    CLIP_OK = False


CLIP_SEEN = None  # 最後に確認した（または自分で書き込んだ）番号


async def clip_watcher():
    """PC でコピーされたら、その文字を共有オンの端末に送る。"""
    global CLIP_SEEN
    loop = asyncio.get_running_loop()
    CLIP_SEEN = clip_seq()
    while True:
        await asyncio.sleep(0.1)
        try:
            seq = clip_seq()
            if seq == CLIP_SEEN:
                continue
            CLIP_SEEN = seq
            targets = [(ws, st) for ws, st in CLIENTS.items() if st.get("clip")]
            if not targets:
                continue
            text = await loop.run_in_executor(CLIP_EXEC, clip_read)
            if CLIP_SEEN != seq:  # 読んでいる間に、端末側から新しい内容が届いた
                continue
            # 画像や共有しない内容（文字が None）でも「PC 側が新しくなった」ことは知らせる。
            # 知らせないと、次の Ctrl+V で端末の古い文字に置き換わってしまう
            big = bool(text) and len(text) > CLIP_MAX
            msg = json.dumps({"t": "clip", "s": None if big else (text or None), "big": big})
        except Exception as e:
            print("クリップボードを読めませんでした:", e)
            continue
        for ws, st in targets:
            try:
                async with st["lock"]:
                    await asyncio.wait_for(ws.send_str(msg), 5)
            except Exception:
                pass  # 切れかけの端末。ほかの端末には影響させない


async def paste_from_client(m, ws, state, pressed):
    """端末のクリップボードの文字を PC に入れてから、貼り付けのキーを押す。"""
    global CLIP_SEEN
    s = m.get("s")
    if not (CLIP_OK and state.get("clip") and isinstance(s, str) and 0 < len(s) <= CLIP_MAX):
        return
    try:
        CLIP_SEEN = await asyncio.get_running_loop().run_in_executor(CLIP_EXEC, clip_write, s)
    except Exception as e:
        # 古い中身を貼り付けてしまわないように、キーは押さない
        print("クリップボードに書き込めませんでした:", e)
        async with state["lock"]:
            await ws.send_str(json.dumps({"t": "clip_err", "retry": True,
                                          "msg": f"貼り付けできませんでした: {e}"}))
        return
    handle({"t": "kd", "key": m.get("key"), "code": m.get("code")}, state, pressed)


# ---------------- 入力 ----------------
def clamp01(v):
    try:
        return min(1.0, max(0.0, float(v)))
    except (TypeError, ValueError):
        return 0.0


def release_all(pressed):
    for k in list(pressed.values()):
        try:
            kb.release(k)
        except Exception:
            pass
    pressed.clear()


def handle(m, state, pressed):
    t = m.get("t")
    if t in ("move", "down", "up", "click"):
        mon = mon_of(state)
        x = mon["left"] + clamp01(m.get("x")) * (mon["width"] - 1)
        y = mon["top"] + clamp01(m.get("y")) * (mon["height"] - 1)
        mouse.position = (int(x), int(y))
        btn = BUTTONS.get(m.get("b", 0), Button.left)
        if t == "down":
            mouse.press(btn)
        elif t == "up":
            mouse.release(btn)
        elif t == "click":
            mouse.click(btn, 1)
    elif t == "rel":
        # 相対移動。Windows がモニターの並びに沿ってカーソルを動かすので、画面をまたげる
        dx = max(-4000, min(4000, int(m.get("dx", 0))))
        dy = max(-4000, min(4000, int(m.get("dy", 0))))
        if dx or dy:
            mouse.move(dx, dy)
        if isinstance(m.get("s"), int):
            state["ack"] = m["s"]
    elif t in ("bdown", "bup"):
        btn = BUTTONS.get(m.get("b", 0), Button.left)
        if t == "bdown":
            mouse.press(btn)
        else:
            mouse.release(btn)
    elif t == "wheel":
        dy = int(m.get("dy", 0))
        if dy:
            mouse.scroll(0, max(-20, min(20, dy)))
    elif t == "kd":
        k = to_key(m.get("key"), m.get("code"))
        if k is not None:
            pressed[str(m.get("code"))] = k
            kb.press(k)
    elif t == "ku":
        k = pressed.pop(str(m.get("code")), None) or to_key(m.get("key"))
        if k is not None:
            kb.release(k)
    elif t == "tap":
        k = to_key(m.get("key"))
        if k is not None:
            kb.press(k)
            kb.release(k)
    elif t == "combo":
        # 同時押し（例: Alt+F4）。押した順の逆に離す
        keys = [to_key(n) for n in (m.get("keys") or [])[:4]]
        if keys and all(k is not None for k in keys):
            for k in keys:
                kb.press(k)
            for k in reversed(keys):
                kb.release(k)
    elif t == "text":
        s = m.get("s")
        if isinstance(s, str) and s:
            kb.type(s[:2000])
    elif t == "release":
        release_all(pressed)
    elif t == "clipcfg":
        state["clip"] = bool(m.get("on"))
    elif t == "stats":
        state["stats"] = bool(m.get("on"))
    elif t == "key":  # ブラウザ側が画面全体を欲しがったとき
        state["force"] = True
    elif t == "cfg":
        state["scale"] = min(1.0, max(0.25, float(m.get("scale", state["scale"]))))
        state["quality"] = int(min(95, max(30, int(m.get("quality", state["quality"])))))
        state["fps"] = int(min(60, max(1, int(m.get("fps", state["fps"])))))
        mon = m.get("mon")
        if isinstance(mon, int) and 0 <= mon < len(MONITORS):
            state["mon"] = mon
        if "cursor" in m:
            state["cursor"] = bool(m["cursor"])
        if m.get("codec") in ("h264", "jpeg"):
            state["codec"] = m["codec"]
        state["force"] = True


# ---------------- HTTP / WebSocket ----------------
async def ws_handler(request):
    if not secrets.compare_digest(request.query.get("token", ""), TOKEN):
        raise web.HTTPForbidden(text="token mismatch")
    # JPEG はもう圧縮されているので、WebSocket の圧縮は使わない（CPU の無駄と送信の詰まりを防ぐ）
    ws = web.WebSocketResponse(max_msg_size=1 << 20, heartbeat=20, compress=False)
    await ws.prepare(request)
    # 送信待ちのデータをためすぎない（カーソル位置が映像の後ろで長く待たされないように）
    try:
        request.transport.set_write_buffer_limits(high=32 * 1024)
    except Exception:
        pass
    peer = request.remote
    if not await authenticate(ws, peer):
        await ws.close()
        return ws
    print(f"接続: {peer}")
    await ws.send_str(info_message())
    state = {"scale": 0.75, "quality": 65, "mon": min(MONITOR_INDEX, len(MONITORS) - 1),
             "cursor": True, "lock": asyncio.Lock(), "fps": FPS,
             "st": {"frames": 0, "bytes": 0, "enc": 0.0},
             # 接続ごとに専用のスレッドで撮影・圧縮する（複数台で見ても遅くならないように）
             "exec": ThreadPoolExecutor(max_workers=1)}
    CLIENTS[ws] = state
    pressed = {}
    task = asyncio.create_task(sender(ws, state))
    cur_task = asyncio.create_task(cursor_sender(ws, state))
    stats_task = asyncio.create_task(stats_sender(ws, state))
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                m = json.loads(msg.data)
                if m.get("t") == "audio":
                    await set_audio(ws, state, bool(m.get("on")))
                elif m.get("t") == "paste":
                    await paste_from_client(m, ws, state, pressed)
                elif m.get("t") == "ping":  # 往復の時間を測るため、そのまま返す
                    async with state["lock"]:
                        await ws.send_str(json.dumps({"t": "pong", "ts": m.get("ts")}))
                elif m.get("t") == "restart_server":
                    # 終了コード 3 で終わると、start.bat がもう一度起動する
                    print(f"{peer} からの操作でサーバーを再起動します")
                    async with state["lock"]:
                        await ws.send_str(json.dumps({"t": "restarting"}))
                    asyncio.get_running_loop().call_later(0.5, os._exit, 3)
                elif m.get("t") == "quit_server":
                    print(f"{peer} からの操作でサーバーを終了します")
                    async with state["lock"]:
                        await ws.send_str(json.dumps({"t": "bye"}))
                    asyncio.get_running_loop().call_later(0.5, os._exit, 0)
                else:
                    handle(m, state, pressed)
            except Exception as e:
                print("入力エラー:", e)
    finally:
        CLIENTS.pop(ws, None)
        task.cancel()
        cur_task.cancel()
        stats_task.cancel()
        try:
            await asyncio.wait_for(task, 2)
        except BaseException:
            pass
        state["exec"].submit(reset_sct)
        state["exec"].shutdown(wait=False)
        await set_audio(ws, state, False)
        release_all(pressed)
        print(f"切断: {peer}")
    return ws


async def index(request):
    return web.Response(text=HTML, content_type="text/html",
                        headers={"Cache-Control": "no-store"})


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # 実際には送信しない
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


HTML = r"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<title>Remote Desktop</title>
<style>
html,body{margin:0;height:100%;background:#111;overflow:hidden;touch-action:none;
  -webkit-user-select:none;user-select:none;-webkit-touch-callout:none;font-family:system-ui,sans-serif}
#c{position:absolute;inset:0;width:100%;height:100%}
/* カーソルだけを描く透明な層。カーソルが動いたときは、画面全体ではなくこの層だけを描き直す */
#cur{position:absolute;inset:0;width:100%;height:100%;pointer-events:none}
#status{position:fixed;left:8px;top:8px;color:#bbb;font-size:13px;z-index:2;
  background:#000a;padding:4px 8px;border-radius:6px}
body.sub #bar{display:none}
body.sub.peek #bar{display:flex}
body.sub #c{cursor:none}
#bar{position:fixed;right:10px;bottom:calc(10px + env(safe-area-inset-bottom));display:flex;gap:6px;
  z-index:2;align-items:center}
#bar button,#bar select{background:#222d;color:#eee;border:1px solid #555;border-radius:8px;
  padding:8px 10px;font-size:15px}
#bar button.on{background:#2a6;border-color:#2a6}
#tools{display:flex;gap:6px}
#tools.hide{display:none}
#stats{position:fixed;left:8px;top:40px;z-index:4;display:none;background:#000c;color:#9f9;
  font:12px/1.5 ui-monospace,Menlo,Consolas,monospace;padding:6px 9px;border-radius:6px;
  white-space:pre;pointer-events:none}
#stats.show{display:block}
#menu{position:fixed;right:10px;bottom:calc(60px + env(safe-area-inset-bottom));z-index:3;
  display:none;flex-direction:column;gap:4px;background:#1b1b1bf0;border:1px solid #555;
  border-radius:10px;padding:6px;
  /* 画面の高さが足りないときはスクロールする（上の項目がはみ出して見えなくならないように） */
  max-height:calc(100vh - 80px - env(safe-area-inset-bottom));max-height:calc(100dvh - 80px);
  overflow-y:auto;overscroll-behavior:contain;-webkit-overflow-scrolling:touch}
#menu button{flex:0 0 auto}
#menu.show{display:flex}
#menu button{background:#2a2a2a;color:#eee;border:1px solid #444;border-radius:8px;
  padding:10px 14px;font-size:15px;text-align:left}
#menu button.danger{color:#f88;border-color:#733}
/* 画面・画質・fps の選択。ブラウザ標準のプルダウンは、Linux の Chrome の全画面などで
   一覧が出ないことがあるので、自前のメニューで選ぶ（元の select は隠して値だけ使う） */
#bar select{display:none !important}
#picker{position:fixed;right:10px;bottom:calc(60px + env(safe-area-inset-bottom));z-index:3;
  display:none;flex-direction:column;gap:4px;background:#1b1b1bf0;border:1px solid #555;
  border-radius:10px;padding:6px;max-height:calc(100dvh - 80px);overflow-y:auto}
#picker.show{display:flex}
#picker button{background:#2a2a2a;color:#eee;border:1px solid #444;border-radius:8px;
  padding:10px 14px;font-size:15px;text-align:left;flex:0 0 auto}
#picker button.cur{background:#2a6;border-color:#2a6}
#paused{position:fixed;inset:0;z-index:5;background:#111;display:none;flex-direction:column;
  align-items:center;justify-content:center;gap:16px;color:#ccc;font-size:16px}
#paused.show{display:flex}
#paused button{background:#2a6;color:#fff;border:0;border-radius:10px;padding:12px 28px;font-size:17px}
#lock{position:fixed;inset:0;z-index:7;background:#111;display:none;flex-direction:column;
  align-items:center;justify-content:center;gap:22px;color:#ddd}
#lock.show{display:flex}
#lockMsg{font-size:17px;min-height:1.4em;text-align:center;padding:0 16px}
#lockMsg.err{color:#f88}
#dots{display:flex;gap:16px}
#dots span{width:16px;height:16px;border-radius:50%;border:2px solid #aaa}
#dots span.on{background:#ddd;border-color:#ddd}
#dots.shake{animation:shake .35s}
@keyframes shake{25%{transform:translateX(-10px)}75%{transform:translateX(10px)}}
#pad{display:grid;grid-template-columns:repeat(3,76px);gap:14px}
#pad button{height:76px;border-radius:50%;border:1px solid #444;background:#222;color:#eee;
  font-size:28px;touch-action:manipulation}
#pad button:active{background:#444}
#pad .blank{visibility:hidden}
#kbd{position:fixed;left:0;top:0;width:1px;height:1px;opacity:0;font-size:16px;border:0;padding:0}
</style></head><body>
<canvas id="c"></canvas>
<canvas id="cur"></canvas>
<div id="status">接続中…</div>
<div id="bar">
  <div id="tools">
    <select id="mon" title="表示するモニター"></select>
    <select id="q" title="画質">
      <option value="0.5,50">低画質</option>
      <option value="0.75,65" selected>標準</option>
      <option value="1,85">高画質</option>
      <option value="1,93">最高画質</option>
    </select>
    <select id="fps" title="フレームレート">
      <option value="15">15fps</option>
      <option value="30" selected>30fps</option>
      <option value="60">60fps</option>
    </select>
    <button id="snd" title="PC の音を流す">🔇</button>
    <button id="ime" title="日本語入力の切り替え">あ/A</button>
    <button id="rel" title="マウスで画面をまたいで動かす（Esc で解除）">またぐ</button>
    <button id="kb" title="文字入力">⌨</button>
    <button id="rc" title="次のタップを右クリックにする">右</button>
    <button id="fit" title="余白なしで画面いっぱいに表示">いっぱい</button>
    <button id="fs" title="全画面">⛶</button>
    <button id="more" title="そのほかの操作">⋯</button>
  </div>
  <button id="tg" title="ツールバーを隠す">▾</button>
</div>
<div id="stats"></div>
<div id="menu">
  <button data-keys="Meta,Shift,s">スクリーンショット（範囲を選ぶ）</button>
  <button data-keys="Meta,PrintScreen">スクリーンショット（全体を PC に保存）</button>
  <button id="clipbtn">コピペの共有：オン</button>
  <button id="codecbtn">映像の方式：自動（H.264）</button>
  <button id="statsbtn">統計を表示</button>
  <button id="submode">サブディスプレイモード</button>
  <button id="saveimg">この画面をこの端末に画像で保存</button>
  <button data-keys="Escape">Esc キー</button>
  <button data-keys="Alt,F4">選択中のウィンドウを閉じる</button>
  <button data-keys="Meta,Tab">ウィンドウ切り替え</button>
  <button data-keys="Meta">スタートメニュー</button>
  <button data-keys="Meta,d">デスクトップを表示</button>
  <button data-keys="Control,Shift,Escape">タスクマネージャー</button>
  <button id="reload">ページを再読み込み</button>
  <button id="disc">接続を切る（このページ）</button>
  <button id="restart">リモートデスクトップを再起動</button>
  <button id="quit" class="danger">リモートデスクトップを終了</button>
</div>
<div id="paused">
  <div>接続を切りました。このタブはそのまま閉じて大丈夫です。</div>
  <button id="reconn">再接続</button>
  <button id="reload2" style="background:#333">ページを再読み込み</button>
</div>
<div id="lock">
  <div id="lockMsg">PIN を入力</div>
  <div id="dots"><span></span><span></span><span></span><span></span></div>
  <div id="pad">
    <button>1</button><button>2</button><button>3</button>
    <button>4</button><button>5</button><button>6</button>
    <button>7</button><button>8</button><button>9</button>
    <button class="blank"></button><button>0</button><button data-k="del">⌫</button>
  </div>
</div>
<input id="kbd" autocapitalize="off" autocomplete="off" autocorrect="off" spellcheck="false">
<script>
const token = new URLSearchParams(location.search).get("token") || "";
const cv = document.getElementById("c"), ctx = cv.getContext("2d");
const st = document.getElementById("status");
const kbd = document.getElementById("kbd");
let frameParts = [];
// 受け取った映像を描きためておく画面（ここに全体や変わったマス目を上書きしていく）
const fb = document.createElement("canvas"), fbx = fb.getContext("2d");
let videoQueue = Promise.resolve();
// ---------- H.264 の再生（ブラウザの WebCodecs を使う） ----------
let h264Ok = false, serverH264 = false, codecPref = "auto";
try { codecPref = localStorage.getItem("rd_codec") || "auto"; } catch(_) {}
// WebCodecs は https などの安全なページでしか使えない。使えないときは、http でも使える
// 動画プレーヤー（MSE）で再生する。Safari は遅延を確かめられていないので、対象にしない（JPEG のまま）
let useMse = false;
const isSafari = /^((?!chrome|chromium|android|crios|fxios).)*safari/i.test(navigator.userAgent) ||
                 /iPad|iPhone|iPod/.test(navigator.userAgent);
function tryMse(){
  if (!isSafari && window.MediaSource && mseVideo.requestVideoFrameCallback && MediaSource.isTypeSupported('video/mp4; codecs="avc1.640028"')) {
    useMse = h264Ok = true;
    sendCfg();
  } else if (!window.isSecureContext) {
    setTimeout(() => showStatus(
      "http で開いているため H.264 が使えず、JPEG で表示しています。" +
      "https の URL で開くか、ブラウザの設定でこのアドレスを安全扱いにすると軽くなります（README 参照）", 8000), 2500);
  }
}
if (typeof VideoDecoder !== "undefined") {
  VideoDecoder.isConfigSupported({codec: "avc1.640028", codedWidth: 1920, codedHeight: 1080})
    .then(r => { if (r.supported) { h264Ok = true; sendCfg(); } else tryMse(); }).catch(tryMse);
} else setTimeout(tryMse, 0);  // sendCfg などの準備ができてから
// ブラウザが「対応している」と答えても、実際には再生できないことがある（Linux の Firefox など）。
// H.264 で映像が一度も映らない・エラーが続くときは、このページを開いている間だけ JPEG に戻す。
let h264Broken = false, h264Errors = 0, h264Watch = null, h264Shown = false;
// まずはブラウザ任せ（GPU があれば GPU）で再生し、失敗したら CPU だけで再生し直す
let hwPref = "no-preference";
function retryInSoftware(why){
  if (hwPref === "prefer-software") return false;
  console.warn("H.264 の再生に失敗したので、CPU で再生し直します:", why);
  hwPref = "prefer-software";
  try { if (vdec && vdec.state !== "closed") vdec.close(); } catch(_) {}
  vdec = null; needKey = true; h264Errors = 0; decStart.length = 0;
  requestKey();
  return true;
}
const wantH264 = () => h264Ok && serverH264 && codecPref !== "jpeg" && !h264Broken;
function giveUpH264(why){
  if (h264Broken) return;
  h264Broken = true;
  console.warn("H.264 をやめて JPEG にします:", why);
  try { if (vdec && vdec.state !== "closed") vdec.close(); } catch(_) {}
  vdec = null;
  mseClose();
  showStatus("このブラウザでは H.264 を再生できなかったため、JPEG に切り替えました（" + (why || "理由不明") + "）", 8000);
  sendCfg();
}
let vdec = null, vdecCodec = "", vdecW = 0, vdecH = 0, vdecDesc = "", needKey = true, lastKeyReq = 0, vts = 0;
const decStart = [];
function requestKey(){
  const now = performance.now();
  if (now - lastKeyReq > 500) { lastKeyReq = now; send({t:"key"}); }
}
// Annex B（00 00 01 区切り）の NAL を取り出す
function nalUnits(u8){
  const out = [];
  let i = 0, start = -1;
  while (i + 2 < u8.length) {
    if (u8[i] === 0 && u8[i + 1] === 0 && u8[i + 2] === 1) {
      if (start >= 0) {
        let end = i;
        if (end > start && u8[end - 1] === 0) end--;  // 00 00 00 01 の先頭の 0
        out.push(u8.subarray(start, end));
      }
      i += 3; start = i;
    } else i++;
  }
  if (start >= 0 && start < u8.length) out.push(u8.subarray(start));
  return out;
}
// どのブラウザでも再生できる AVCC 形式（長さ＋NAL）に作り直す。SPS / PPS は設定（description）に入れる
function toAvcc(nals){
  const body = nals.filter(n => { const t = n[0] & 0x1F; return t !== 7 && t !== 8; });
  let len = 0; for (const n of body) len += 4 + n.length;
  const out = new Uint8Array(len); let o = 0;
  for (const n of body) {
    out[o] = n.length >>> 24; out[o + 1] = (n.length >>> 16) & 255; out[o + 2] = (n.length >>> 8) & 255; out[o + 3] = n.length & 255;
    out.set(n, o + 4); o += 4 + n.length;
  }
  return out;
}
function avcDescription(sps, pps){
  const d = new Uint8Array(11 + sps.length + pps.length);
  d.set([1, sps[1], sps[2], sps[3], 0xFF, 0xE1, sps.length >> 8, sps.length & 255], 0);
  d.set(sps, 8);
  let o = 8 + sps.length;
  d.set([1, pps.length >> 8, pps.length & 255], o);
  d.set(pps, o + 3);
  return d;
}
function spsCodec(u8){
  // SPS（NAL の種類 7）から "avc1.PPCCLL" を作る
  for (let i = 0; i + 4 < u8.length; i++) {
    if (u8[i] === 0 && u8[i + 1] === 0 && u8[i + 2] === 1 && (u8[i + 3] & 0x1F) === 7) {
      const h = v => v.toString(16).padStart(2, "0");
      return "avc1." + h(u8[i + 4]) + h(u8[i + 5]) + h(u8[i + 6]);
    }
  }
  return null;
}
function onVideoFrame(f){
  h264Shown = true; h264Errors = 0;
  if (fb.width !== f.displayWidth || fb.height !== f.displayHeight) { fb.width = f.displayWidth; fb.height = f.displayHeight; }
  fbx.drawImage(f, 0, 0);
  f.close();
  frame = fb;
  requestDraw();
  const t0 = decStart.shift();
  stat.frames++; if (t0 !== undefined) stat.decMs += performance.now() - t0;
}
function applyH264(buf){
  const dv = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
  const key = buf[1] === 1, W = dv.getUint16(2, true), H = dv.getUint16(4, true);
  const nals = nalUnits(buf.subarray(6));
  const data = toAvcc(nals);
  if (key) {
    const sps = nals.find(n => (n[0] & 0x1F) === 7), pps = nals.find(n => (n[0] & 0x1F) === 8);
    if (!sps || !pps) { needKey = true; requestKey(); return; }
    const h = v => v.toString(16).padStart(2, "0");
    const codec = "avc1." + h(sps[1]) + h(sps[2]) + h(sps[3]);
    const desc = avcDescription(sps, pps);
    const descKey = Array.from(desc).join(",");
    if (useMse) { mseKey(codec, desc, descKey, W, H); needKey = false; }
    else    if (!vdec || vdec.state === "closed" || codec !== vdecCodec || W !== vdecW || H !== vdecH || descKey !== vdecDesc) {
      try { if (vdec && vdec.state !== "closed") vdec.close(); } catch(_) {}
      vdec = new VideoDecoder({
        output: onVideoFrame,
        error: e => {
          console.error(e, "(hardwareAcceleration:", hwPref + ")");
          needKey = true; decStart.length = 0;
          if (retryInSoftware(e && e.message)) return;
          if (++h264Errors >= 3) giveUpH264(e && e.message); else requestKey();
        },
      });
      vdec.configure({codec, codedWidth: W, codedHeight: H, description: desc, optimizeForLatency: true,
                      hardwareAcceleration: hwPref});
      vdecCodec = codec; vdecW = W; vdecH = H; vdecDesc = descKey;
      // 最初のキーフレームから 4 秒たっても 1 枚も映らなければ、H.264 はあきらめる
      if (!h264Shown) {
        clearTimeout(h264Watch);
        h264Watch = setTimeout(() => {
          if (h264Shown) return;
          if (!retryInSoftware("4 秒たっても映らない")) giveUpH264("4 秒たっても映らない");
        }, 4000);
      }
    }
    needKey = false;
  }
  if (useMse) {
    if (needKey || !mse) requestKey(); else msePush(data, key);
    return;
  }
  if (needKey || !vdec || vdec.state !== "configured") { requestKey(); return; }
  // 再生が追いつかずにたまってきたら、次のキーフレームまで飛ばして遅れを取り戻す
  if (vdec.decodeQueueSize > 6 && !key) { needKey = true; requestKey(); return; }
  vts += 33333;
  decStart.push(performance.now());
  try {
    vdec.decode(new EncodedVideoChunk({type: key ? "key" : "delta", timestamp: vts, data}));
  } catch (e) {
    console.error(e); needKey = true;
    if (retryInSoftware(e && e.message)) return;
    if (++h264Errors >= 3) giveUpH264(e && e.message); else requestKey();
  }
}
// ---------- H.264 の再生（動画プレーヤー＝MSE。http のページ用） ----------
// 1 枚ずつ小さな動画ファイル（fMP4）の断片にして <video> に渡し、映った画面を fb に写す。
// 時刻は「届いた順に一定間隔」で付ける。画面が止まっている間は再生も最後の 1 枚で止まって待つ。
const MSE_SCALE = 10000;      // 1 秒 = 10000
// 1 枚の長さを実際の間隔より少し短くして、再生がいつも最新の 1 枚に追いついているようにする。
// 1.0 だと届き方のゆらぎの分だけ遅れがたまり、短すぎるとコマ落ちする（0.7 が測って一番よかった）
const MSE_STEP = 0.7;
// 端末の再生部品によっては、次の 1 枚が届くまで今の 1 枚を出さないなど、遅れ方の癖が違う。
// 映像が動き出したら順に試して測り、一番遅れの少ないものを使う（結果は統計に出る）。
//   aud : 1 枚ごとに「ここで区切り」の印を後ろに付ける   step : 1 枚の長さ（間隔に対する割合）
const MSE_WAYS = [{n: "標準", step: MSE_STEP}, {n: "区切り", step: MSE_STEP, aud: true},
                  {n: "短く", step: 0.4}, {n: "両方", step: 0.4, aud: true}];
const MSE_AUD = new Uint8Array([0, 0, 0, 2, 0x09, 0xF0]);
const TUNE_SKIP = 12, TUNE_COUNT = 60;  // 切り替えた直後の枚数は数えず、その後の枚数で比べる
let tune = {i: 0, got: 0, shown: 0, lat: [], res: [], fps: 0, audBad: false};
function tuneReset(fps){ tune = {i: 0, got: 0, shown: 0, lat: [], res: [], fps, audBad: tune.audBad}; }
const tuneDone = () => tune.res.length >= MSE_WAYS.length;
function tuneNext(){
  const a = tune.lat.sort((x, y) => x - y);
  tune.res.push({ms: a.length ? a[a.length >> 1] : 9999, rate: tune.shown / TUNE_COUNT});
  tune.got = tune.shown = 0; tune.lat = [];
  if (!tuneDone()) { tune.i++; if (MSE_WAYS[tune.i].aud && tune.audBad) tuneNext(); return; }
  // コマ落ちが増える方法は選ばない。差が 4ms 以内なら標準のままにする
  let best = 0;
  tune.res.forEach((v, i) => { if (v.rate > tune.res[0].rate - 0.08 && v.ms < tune.res[best].ms - 4) best = i; });
  tune.i = best;
}
const tuneText = () => MSE_WAYS.map((w, i) => (tuneDone() && i === tune.i ? "★" : "") + w.n + " " +
  (tune.res[i] ? (tune.res[i].ms > 9000 ? "-" : tune.res[i].ms.toFixed(0)) : i === tune.i ? "測定中" : "-")).join("  ");
let mse = null, mseErrors = 0;
const mseVideo = document.createElement("video");
mseVideo.muted = true; mseVideo.playsInline = true; mseVideo.disableRemotePlayback = true;
// 画面の外や非表示だと再生が止められるので、表示用の canvas の裏に小さく置く
mseVideo.style.cssText = "position:fixed;left:0;top:0;width:2px;height:2px;z-index:-1;pointer-events:none";
document.body.appendChild(mseVideo);

function concatU8(list){
  let n = 0; for (const a of list) n += a.length;
  const out = new Uint8Array(n); let o = 0;
  for (const a of list) { out.set(a, o); o += a.length; }
  return out;
}
const u32 = (...v) => { const a = new Uint8Array(v.length * 4), d = new DataView(a.buffer); v.forEach((x, i) => d.setUint32(i * 4, x)); return a; };
const u16 = (...v) => { const a = new Uint8Array(v.length * 2), d = new DataView(a.buffer); v.forEach((x, i) => d.setUint16(i * 2, x)); return a; };
const chars = s => Uint8Array.from(s, c => c.charCodeAt(0));
const box = (type, ...parts) => { const b = concatU8(parts); return concatU8([u32(b.length + 8), chars(type), b]); };
const MATRIX = u32(0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000);
function mp4Init(W, H, avcC){
  const zero = n => new Uint8Array(n);
  const avc1 = box("avc1", zero(6), u16(1), zero(16), u16(W, H), u32(0x480000, 0x480000, 0), u16(1),
                   zero(32), u16(0x18, 0xFFFF), box("avcC", avcC));
  const stbl = box("stbl", box("stsd", u32(0, 1), avc1), box("stts", u32(0, 0)), box("stsc", u32(0, 0)),
                   box("stsz", u32(0, 0, 0)), box("stco", u32(0, 0)));
  const minf = box("minf", box("vmhd", u32(1, 0, 0)), box("dinf", box("dref", u32(0, 1), box("url ", u32(1)))), stbl);
  const mdia = box("mdia", box("mdhd", u32(0, 0, 0, MSE_SCALE, 0), u16(0x55C4, 0)),
                   box("hdlr", u32(0, 0), chars("vide"), zero(12), chars("video\0")), minf);
  const trak = box("trak", box("tkhd", u32(3, 0, 0, 1, 0, 0, 0, 0, 0, 0), MATRIX, u32(W << 16 >>> 0, H << 16 >>> 0)), mdia);
  // 長さを 0（不明）にしておくと、ブラウザは生放送とみなして、ためこまずに再生する
  return concatU8([
    box("ftyp", chars("isom"), u32(0x200), chars("isomiso2avc1mp41")),
    box("moov", box("mvhd", u32(0, 0, 0, MSE_SCALE, 0, 0x10000), u16(0x100, 0), u32(0, 0), MATRIX, zero(24), u32(2)),
        trak, box("mvex", box("trex", u32(0, 1, 1, 0, 0, 0))))]);
}
function mp4Frame(seq, pts, dur, key, data){
  const moof = off => box("moof", box("mfhd", u32(0, seq)),
    box("traf", box("tfhd", u32(0x20000, 1)), box("tfdt", u32(0, pts)),
        box("trun", u32(0x701, 1, off, dur, data.length, key ? 0x2000000 : 0x1010000))));
  return concatU8([moof(moof(0).length + 8), u32(data.length + 8), chars("mdat"), data]);
}
function mseClose(){
  if (!mse) return;
  const m = mse; mse = null;
  clearTimeout(m.watch);
  mseVideo.removeAttribute("src"); mseVideo.load();
  URL.revokeObjectURL(m.url);
  decStart.length = 0;
}
function mseFail(m, why){
  if (mse !== m) return;
  console.warn("動画プレーヤーでの再生に失敗しました:", why);
  if (MSE_WAYS[tune.i].aud) { tune.audBad = true; tuneReset(tune.fps); }  // 区切りの印を受け付けない端末
  mseClose(); needKey = true;
  if (++mseErrors >= 3) giveUpH264(why); else requestKey();
}
function mseKey(codec, desc, descKey, W, H){
  if (mse && mse.key === descKey + W + "x" + H) return;
  mseClose();
  const ms = new MediaSource();
  const m = mse = {key: descKey + W + "x" + H, ms, sb: null, url: URL.createObjectURL(ms), seq: 0, pts: 0,
                   queue: [mp4Init(W, H, desc)], keys: [], watch: 0, shown: false};
  ms.addEventListener("sourceopen", () => {
    if (mse !== m || m.sb) return;
    try { m.sb = ms.addSourceBuffer(`video/mp4; codecs="${codec}"`); }
    catch (e) { mseFail(m, e.message); return; }
    m.sb.addEventListener("updateend", () => mseFlush(m));
    mseFlush(m);
  });
  mseVideo.src = m.url;
  mseVideo.play().catch(() => {});
  m.watch = setTimeout(() => { if (!m.shown) mseFail(m, "4 秒たっても映らない"); }, 4000);
}
mseVideo.addEventListener("error", () => { if (mse) mseFail(mse, mseVideo.error && mseVideo.error.message); });
function mseFlush(m){
  if (mse !== m || !m.sb || m.sb.updating) return;
  try {
    if (m.queue.length) {
      const q = m.queue; m.queue = [];
      m.sb.appendBuffer(q.length === 1 ? q[0] : concatU8(q));
    } else if (m.keys.length > 1 && mseVideo.currentTime > m.keys[1] + 0.5) {
      // 見終わった分を捨てる。続きの再生に要るので、必ずキーフレームの手前までにする
      m.keys.shift();
      m.sb.remove(0, m.keys[0]);
    }
  } catch (e) { mseFail(m, e.message); }
}
function msePush(data, key){
  const m = mse, fps = Number(document.getElementById("fps").value) || 30;
  if (tune.fps !== fps) tuneReset(fps);
  const way = MSE_WAYS[tune.i], now = performance.now();
  const dur = Math.round(MSE_SCALE / fps * way.step);
  if (way.aud) data = concatU8([data, MSE_AUD]);
  // 動いている間だけ測る（止まっている間の遅れは、比べても意味がない）
  const steady = now - (m.last || 0) < 1500 / fps + 20 && !document.hidden;
  m.last = now;
  if (!tuneDone() && steady && ++tune.got > TUNE_SKIP + TUNE_COUNT) tuneNext();
  if (key) m.keys.push(m.pts / MSE_SCALE);
  decStart.push({pts: m.pts / MSE_SCALE, t: now, i: !tuneDone() && steady && tune.got > TUNE_SKIP ? tune.i : -1});
  m.queue.push(mp4Frame(++m.seq, m.pts, dur, key, data));
  m.pts += dur; m.dur = dur;
  mseFlush(m);
  // 再生が遅れてきたら、速く再生して追いつく。大きく遅れたら（タブを隠していたときなど）、
  // キーフレームをもらってそこまで飛ばす
  const lag = m.pts / MSE_SCALE - mseVideo.currentTime, f = lag * fps;
  if (lag > 1) {
    if (key) mseVideo.currentTime = (m.pts - dur) / MSE_SCALE;
    else if (!document.hidden) requestKey();
  }
  const rate = f > 8 ? 4 : f > 3 ? 1.5 : 1;
  if (mseVideo.playbackRate !== rate) mseVideo.playbackRate = rate;
  if (mseVideo.paused && !document.hidden) mseVideo.play().catch(() => {});
}
function mseShown(now, meta){
  if (mse) {
    mse.shown = h264Shown = true; mseErrors = 0;
    const W = mseVideo.videoWidth, H = mseVideo.videoHeight;
    if (fb.width !== W || fb.height !== H) { fb.width = W; fb.height = H; }
    fbx.drawImage(mseVideo, 0, 0);
    frame = fb;
    requestDraw();
    let t0;
    while (decStart.length && decStart[0].pts <= meta.mediaTime + 0.001) {
      const f = decStart.shift(); t0 = f.t;
      if (f.i === tune.i && !tuneDone() && (!decStart.length || decStart[0].pts > meta.mediaTime + 0.001)) {
        tune.shown++; tune.lat.push(performance.now() - t0);
      }
    }
    stat.frames++; if (t0 !== undefined) stat.decMs += performance.now() - t0;
    stat.lagMs += Math.max(0, mse.pts - mse.dur - meta.mediaTime * MSE_SCALE) / MSE_SCALE * 1000;
  }
  mseVideo.requestVideoFrameCallback(mseShown);
}
if (mseVideo.requestVideoFrameCallback) mseVideo.requestVideoFrameCallback(mseShown);
async function applyVideo(buf){
  const tDec = performance.now();
  const kind = buf[0];
  if (kind === 0x12) { applyH264(buf); return; }  // H.264 は別の道（動画用の部品で再生）
  if (kind === 0x10) {            // 画面全体
    const bmp = await createImageBitmap(new Blob([buf.subarray(1)], {type:"image/jpeg"}));
    if (fb.width !== bmp.width || fb.height !== bmp.height) { fb.width = bmp.width; fb.height = bmp.height; }
    fbx.drawImage(bmp, 0, 0);
    bmp.close && bmp.close();
  } else if (kind === 0x11) {     // 変わったマス目だけ
    const dv = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
    const W = dv.getUint16(1, true), H = dv.getUint16(3, true), n = dv.getUint16(5, true);
    if (fb.width !== W || fb.height !== H) { send({t:"key"}); return; }  // 全体をもらい直す
    let off = 7;
    const jobs = [];
    for (let i = 0; i < n; i++) {
      const x = dv.getUint16(off, true), y = dv.getUint16(off + 2, true), len = dv.getUint32(off + 8, true);
      off += 12;
      jobs.push(createImageBitmap(new Blob([buf.subarray(off, off + len)], {type:"image/jpeg"}))
        .then(b => ({b, x, y})));
      off += len;
    }
    for (const {b, x, y} of await Promise.all(jobs)) { fbx.drawImage(b, x, y); b.close && b.close(); }
  } else return;
  frame = fb;
  requestDraw();
  stat.frames++; stat.decMs += performance.now() - tDec;  // 画像を開いて描きためるまでの時間
}
let ws = null, frame = null, rect = {x:0, y:0, w:1, h:1};
let recv = 0, shown = 0, rightNext = false, opened = false;

let authed = false;
// PIN の確認が済むまでは、PIN 以外は何も送らない
function send(o){ if (ws && ws.readyState === 1 && (authed || o.t === "auth")) ws.send(JSON.stringify(o)); }
function showStatus(t, hideAfter){
  st.textContent = t; st.style.display = "block";
  if (hideAfter) setTimeout(() => { if (st.textContent === t) st.style.display = "none"; }, hideAfter);
}

// ---------- 描画 ----------
const curCv = document.getElementById("cur"), cctx = curCv.getContext("2d");
function resize(){
  const d = devicePixelRatio || 1;
  cv.width = curCv.width = Math.round(innerWidth * d);
  cv.height = curCv.height = Math.round(innerHeight * d);
  draw();
}
// 表示の拡大率と位置（CSS ピクセル）。zoom 1 = 全体が収まる大きさ
let fillMode = false, zoomUser = null, panX = 0, panY = 0;
try { fillMode = localStorage.getItem("rd_fill") === "1"; } catch(_) {}
function fitScale(){ return Math.min(innerWidth / frame.width, innerHeight / frame.height); }
function coverZoom(){ return Math.max(innerWidth / frame.width, innerHeight / frame.height) / fitScale(); }
function currentZoom(){ return zoomUser ?? (fillMode ? coverZoom() : 1); }
function layout(){
  const s = fitScale() * currentZoom();
  const w = frame.width * s, h = frame.height * s;
  const maxX = Math.max(0, (w - innerWidth) / 2), maxY = Math.max(0, (h - innerHeight) / 2);
  panX = Math.min(maxX, Math.max(-maxX, panX));
  panY = Math.min(maxY, Math.max(-maxY, panY));
  return {x: (innerWidth - w) / 2 + panX, y: (innerHeight - h) / 2 + panY, w, h};
}
function draw(){
  if (!frame) return;
  const L = layout(), d = devicePixelRatio || 1;
  ctx.fillStyle = "#111"; ctx.fillRect(0, 0, cv.width, cv.height);
  ctx.imageSmoothingQuality = "high";
  ctx.drawImage(frame, L.x * d, L.y * d, L.w * d, L.h * d);
  rect = L;
  drawCursorLayer();
}

// ---------- カーソル（ブラウザ側で描く） ----------
let curP = null, curAck = 0, pendingMoves = [], drawQueued = false, curShape = "default", curHeld = false;
// PC から届いた Windows のカーソルの本物の画像（番号 -> 画像と、指している点）
const curImgs = {};
let curImg = null;
function onCursorImage(m){
  const bin = atob(m.png), u8 = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);
  const entry = {hx: m.hx, hy: m.hy, w: m.w, h: m.h, url: "data:image/png;base64," + m.png, bmp: null};
  curImgs[m.id] = entry;
  createImageBitmap(new Blob([u8], {type: "image/png"})).then(b => {
    entry.bmp = b;
    if (curImg === m.id) { applyCssCursor(); requestCursor(); }
  });
}
// 手元のカーソルの見た目（Chrome の普段のモード）も Windows のカーソル画像にする
const cssCursor = () => {
  const fallback = curShape === "custom" ? "default" : curShape;
  const ci = curImgs[curImg];
  if (ci && ci.w <= 128 && ci.h <= 128) return `url(${ci.url}) ${ci.hx} ${ci.hy}, ${fallback === "none" ? "default" : fallback}`;
  return fallback;
};
function applyCssCursor(){ if (!relMode && !subMode) cv.style.cursor = cssCursor(); }
function requestDraw(){
  if (drawQueued) return;
  drawQueued = true;
  requestAnimationFrame(() => { drawQueued = false; draw(); });
}
let curQueued = false;
function drawCursorLayer(){
  cctx.clearRect(0, 0, curCv.width, curCv.height);
  if (frame) drawCursor(devicePixelRatio || 1);
}
function requestCursor(){  // カーソルの層だけを描き直す（軽い）
  if (curQueued) return;
  curQueued = true;
  requestAnimationFrame(() => { curQueued = false; drawCursorLayer(); });
}
function onCursor(m){
  curP = m.p; curAck = m.ack || 0; curHeld = !!m.b;
  const ci = m.ci ?? null;
  if ((m.c && m.c !== curShape) || ci !== curImg) {
    curShape = m.c || curShape; curImg = ci;
    // Chrome の普段のモードは、手元のカーソルの形を PC に合わせる
    if (!relMode && !subMode) cv.style.cursor = cssCursor();
  }
  pendingMoves = pendingMoves.filter(v => v.s > curAck);
  requestCursor();
}
const ARROW = [[0,0],[0,17],[4,13],[7,20],[10,19],[7,12],[12,12]];
// 白い線に黒いふちを付けて描く
function outlined(path, k, w){
  cctx.lineCap = "round"; cctx.lineJoin = "round";
  cctx.strokeStyle = "#000"; cctx.lineWidth = (w + 2) * k; path(); cctx.stroke();
  cctx.strokeStyle = "#fff"; cctx.lineWidth = w * k; path(); cctx.stroke();
}
function dblArrow(x, y, k, ang){
  const c = Math.cos(ang), s = Math.sin(ang), L = 9 * k, H = 4 * k;
  outlined(() => {
    cctx.beginPath();
    for (const sg of [1, -1]) {
      const ex = x + c * L * sg, ey = y + s * L * sg;
      cctx.moveTo(x, y); cctx.lineTo(ex, ey);
      cctx.moveTo(ex, ey); cctx.lineTo(ex - (c * H - s * H) * sg, ey - (s * H + c * H) * sg);
      cctx.moveTo(ex, ey); cctx.lineTo(ex - (c * H + s * H) * sg, ey - (s * H - c * H) * sg);
    }
  }, k, 1.6);
}
function drawShape(shape, x, y, k){
  if (shape === "text") {          // I の字（中心が指す位置）
    outlined(() => {
      cctx.beginPath();
      cctx.moveTo(x, y - 9 * k); cctx.lineTo(x, y + 9 * k);
      cctx.moveTo(x - 3.5 * k, y - 9 * k); cctx.lineTo(x + 3.5 * k, y - 9 * k);
      cctx.moveTo(x - 3.5 * k, y + 9 * k); cctx.lineTo(x + 3.5 * k, y + 9 * k);
    }, k, 1.4);
    return true;
  }
  const ang = {"ew-resize": 0, "ns-resize": Math.PI / 2, "nwse-resize": Math.PI / 4,
               "nesw-resize": -Math.PI / 4}[shape];
  if (ang !== undefined) { dblArrow(x, y, k, ang); return true; }
  if (shape === "move") { dblArrow(x, y, k, 0); dblArrow(x, y, k, Math.PI / 2); return true; }
  if (shape === "crosshair") {
    outlined(() => { cctx.beginPath(); cctx.moveTo(x - 9*k, y); cctx.lineTo(x + 9*k, y);
                     cctx.moveTo(x, y - 9*k); cctx.lineTo(x, y + 9*k); }, k, 1.4);
    return true;
  }
  if (shape === "wait") {
    outlined(() => { cctx.beginPath(); cctx.arc(x, y, 8 * k, 0, Math.PI * 1.5); }, k, 2.5);
    return true;
  }
  return false;  // 矢印（リンクの上などは矢印で代用）
}
function drawCursor(d){
  // Chrome の普段のモードでは手元のカーソルがそのまま見えるので描かない
  if (!curP || !(isTouch || relMode || subMode)) return;
  let x = curP[0], y = curP[1];
  const m = monitors[Number(monSel.value)];
  if (relMode && m && pendingMoves.length) {
    // 先読みした位置を、デスクトップ全体の座標で考える
    let gx = m.l + x * m.w, gy = m.t + y * m.h;
    for (const v of pendingMoves) { gx += v.dx; gy += v.dy; }
    const inside = mm => gx >= mm.l && gx < mm.l + mm.w && gy >= mm.t && gy < mm.t + mm.h;
    if (!inside(m)) {
      // 隣のモニターに入ったなら、こちらでは隠す（向こうの画面に出る）
      if (monitors.slice(1).some(mm => mm !== m && inside(mm))) return;
      // どのモニターにも入らない外側の端なら、Windows と同じく端で止める
      gx = Math.min(m.l + m.w - 1, Math.max(m.l, gx));
      gy = Math.min(m.t + m.h - 1, Math.max(m.t, gy));
    }
    x = (gx - m.l) / m.w; y = (gy - m.t) / m.h;
  }
  const sx = (rect.x + x * rect.w) * d, sy = (rect.y + y * rect.h) * d;
  const k = Math.max(0.9, rect.h / 900) * d;
  if (curShape === "none") return;
  // ファイルなどを掴んでいる間（左ボタンを押していて、標準ではないアイコン付きのカーソル）は、
  // Windows が映像にカーソルを描き込むので、2 つ重ならないようにこちらでは描かない。
  // 文字の選択（I の字）やウィンドウの移動（矢印）は描き込まれないので、こちらで描く
  if (curHeld && curShape === "custom") return;
  // Windows の本物のカーソル画像があれば、それをそのまま描く
  const ci = curImgs[curImg];
  if (ci && ci.bmp && m) {
    const k = rect.w / m.w * d;  // PC の 1 ピクセル → この画面のピクセル
    cctx.drawImage(ci.bmp, sx - ci.hx * k, sy - ci.hy * k, ci.w * k, ci.h * k);
    return;
  }
  if (curShape === "custom") return;
  if (drawShape(curShape, sx, sy, k)) return;
  cctx.beginPath();
  ARROW.forEach(([px, py], i) => i ? cctx.lineTo(sx + px * k, sy + py * k) : cctx.moveTo(sx + px * k, sy + py * k));
  cctx.closePath();
  cctx.fillStyle = "#fff"; cctx.fill();
  cctx.lineWidth = 1.3 * k; cctx.strokeStyle = "#000"; cctx.stroke();
}
addEventListener("resize", resize);
resize();

// ---------- 接続 ----------
const monSel = document.getElementById("mon");
const isTouch = navigator.maxTouchPoints > 0 || matchMedia("(pointer: coarse)").matches;
let monitors = [], relMode = false;
function sendCfg(){
  if (typeof refreshPickers === "function") refreshPickers();
  const [scale, quality] = document.getElementById("q").value.split(",").map(Number);
  // タッチ端末と「またぐ」モードでは、映像にカーソルを描き込む
  const fps = Number(document.getElementById("fps").value);
  // カーソルはブラウザ側で描くので、映像には描き込まない
  const o = {t:"cfg", scale, quality, fps, cursor: false, codec: wantH264() ? "h264" : "jpeg"};
  if (monSel.value !== "") o.mon = Number(monSel.value);
  send(o);
}
function setupMonitors(info){
  const list = info.monitors || [];
  monitors = list;
  serverH264 = !!info.h264;
  monSel.innerHTML = "";
  list.forEach((m, i) => {
    if (i === 0 && list.length <= 2) return;  // モニター 1 枚なら「すべて」は不要
    const o = document.createElement("option");
    o.value = i;
    o.textContent = (i === 0 ? "すべて" : "画面" + i) + " (" + m.w + "×" + m.h + ")";
    monSel.appendChild(o);
  });
  monSel.style.display = list.length > 2 ? "" : "none";
  let saved = null;
  try { saved = localStorage.getItem("rd_mon"); } catch(_) {}
  const pick = (saved !== null && saved < list.length && (saved !== "0" || list.length > 2)) ? saved : String(info.default);
  if ([...monSel.options].some(o => o.value === pick)) monSel.value = pick;
  sendCfg();
}
monSel.addEventListener("change", e => {
  try { localStorage.setItem("rd_mon", monSel.value); } catch(_) {}
  sendCfg(); e.target.blur();
});
function connect(){
  opened = false;
  ws = new WebSocket((location.protocol === "https:" ? "wss" : "ws") + "://" + location.host +
                     "/ws?token=" + encodeURIComponent(token));
  ws.binaryType = "arraybuffer";
  ws.onopen = () => {
    opened = true; frameParts = []; showStatus("接続しました", 1500); sendCfg();
    if (audioOn) send({t:"audio", on:true});
  };
  ws.onmessage = async e => {
    stat.bytes += typeof e.data === "string" ? e.data.length : e.data.byteLength;
    if (typeof e.data === "string") {
      const m = JSON.parse(e.data);
      if (m.t === "cur") onCursor(m);
      else if (m.t === "stats") { stat.server = m; }
      else if (m.t === "codec" && m.name === "jpeg") {
        serverH264 = false; showStatus("H.264 が使えないため、JPEG で送ります", 3000);
      }
      else if (m.t === "pong") { stat.rtt = performance.now() - m.ts; }
      else if (m.t === "curimg") onCursorImage(m);
      else if (m.t === "auth_required") {
        authed = false;
        if (savedPin) send({t:"auth", pin: savedPin}); else showLock();
      }
      else if (m.t === "auth_ok") { authed = true; hideLock(); }
      else if (m.t === "auth_ng") { savedPin = null; showLock("PIN が違います（あと " + m.left + " 回で一時ロック）", true); }
      else if (m.t === "auth_locked") {
        savedPin = null;
        showLock("入力ミスが続いたため、約 " + Math.max(1, Math.ceil(m.sec / 60)) + " 分間ロック中です", true);
      }
      else if (m.t === "info") {
        authed = true; setupMonitors(m);
        serverVer = m.ver || "-";
        serverClip = !!m.clip; sendClipCfg();
        if (statsOn) send({t:"stats", on:true});
        if (audioOn) send({t:"audio", on:true});
      }
      else if (m.t === "blocked") showStatus("PC がロック画面や確認画面になっているため映せません。PC 側で解除すると自動で戻ります");
      else if (m.t === "unblocked") showStatus("映像が戻りました", 1500);
      else if (m.t === "clip") onHostClip(m);
      else if (m.t === "clip_err") {
        if (m.retry) { lastLocal = null; localMaybeNew = true; }  // もう一度 Ctrl+V すれば送り直す
        showStatus(m.msg, 4000);
      }
      else if (m.t === "restarting") showStatus("再起動しています…");
      else if (m.t === "bye") { quitting = true; showStatus("サーバーを終了しました"); }
      else if (m.t === "audio") { aFmt = m; nextT = 0; }
      else if (m.t === "audio_err") {
        audioOn = false; sndBtn.classList.remove("on"); sndBtn.textContent = "🔇";
        showStatus("音声を送れません: " + m.msg, 5000);
      }
      return;
    }
    const kind = new Uint8Array(e.data, 0, 1)[0];
    if (kind === 2) { playAudio(e.data); return; }
    if (kind === 3) { frameParts.push(new Uint8Array(e.data, 1)); return; }  // 映像の途中
    const parts = frameParts; frameParts = [];
    parts.push(new Uint8Array(e.data, 1));
    // 届いた順に 1 つずつ画面に反映する（変わったマス目だけの更新もあるので順番が大事）
    const buf = parts.length === 1 ? parts[0] : new Uint8Array(await new Blob(parts).arrayBuffer());
    videoQueue = videoQueue.then(() => applyVideo(buf)).catch(err => console.error(err));
  };
  ws.onclose = () => {
    authed = false;
    if (manualClose) return;
    if (quitting) { showStatus("サーバーを終了しました。PC で start.bat を起動すると再開できます"); return; }
    showStatus(opened ? "切断されました。再接続中…" : "接続できません（URL のトークンを確認してください）。再試行中…");
    setTimeout(connect, 2000);
  };
}
connect();

// ---------- 音声 ----------
let actx = null, aFmt = null, nextT = 0, audioOn = false;
// μ-law（8 ビット）→ -1〜1 の音の値に戻す表
const ULAW = new Float32Array(256);
for (let i = 0; i < 256; i++) {
  const u = ~i & 0xFF, e = (u >> 4) & 7, m = u & 0x0F;
  const x = (((m << 3) + 0x84) << e) - 0x84;
  ULAW[i] = ((u & 0x80) ? -x : x) / 32768;
}
function playAudio(buf){
  if (!actx || !aFmt || !audioOn) return;
  const ch = aFmt.ch, codec = new Uint8Array(buf, 1, 1)[0];
  const ab0 = codec === 1 ? new Uint8Array(buf, 2) : new Int16Array(buf, 2);
  const frames = Math.floor(ab0.length / ch);
  if (!frames) return;
  const ab = actx.createBuffer(ch, frames, aFmt.rate);
  for (let c = 0; c < ch; c++) {
    const d = ab.getChannelData(c);
    if (codec === 1) for (let i = 0; i < frames; i++) d[i] = ULAW[ab0[i * ch + c]];
    else for (let i = 0; i < frames; i++) d[i] = ab0[i * ch + c] / 32768;
  }
  const src = actx.createBufferSource();
  src.buffer = ab; src.connect(actx.destination);
  const now = actx.currentTime;
  // 途切れたら少し先から再開、遅れがたまったら捨てて追いつく
  if (nextT < now + 0.02 || nextT > now + 0.3) nextT = now + 0.1;
  src.start(nextT);
  nextT += ab.duration;
}

function pos(cx, cy){
  return {x: Math.min(1, Math.max(0, (cx - rect.x) / rect.w)),
          y: Math.min(1, Math.max(0, (cy - rect.y) / rect.h))};
}

// ---------- マウス（Chrome / iPad のトラックパッド） ----------
let lastMove = 0, wheelAcc = 0;
// 「またぐ」モード: マウスをロックして移動量だけ送る。Windows がモニターの並びどおりに動かす
let relX = 0, relY = 0, relQueued = false, lockClick = false;
const locked = () => document.pointerLockElement === cv;
function relScale(){
  const m = monitors[Number(monSel.value)] || monitors[1] || {w: rect.w};
  return m.w / rect.w;
}
let relSeq = 0;
function flushRel(){
  relQueued = false;
  const dx = Math.trunc(relX), dy = Math.trunc(relY);
  if (dx || dy) {
    relX -= dx; relY -= dy; relSeq++;
    pendingMoves.push({s: relSeq, dx, dy});  // PC からの返事が来るまで、先に矢印を動かしておく
    send({t:"rel", dx, dy, s: relSeq});
    requestCursor();
  }
}
cv.addEventListener("mousemove", e => {
  if (subMode) { showLocalCursor(); return; }  // サブディスプレイモードでは、この端末からは操作しない
  if (relMode) {
    if (!locked()) return;
    const k = relScale();
    relX += e.movementX * k; relY += e.movementY * k;
    if (!relQueued) { relQueued = true; requestAnimationFrame(flushRel); }
    return;
  }
  const now = performance.now(); if (now - lastMove < 16) return; lastMove = now;
  send({t:"move", ...pos(e.clientX, e.clientY)});
});
cv.addEventListener("mousedown", e => {
  e.preventDefault(); kbd.blur();
  if (subMode) { peekBar(); return; }
  if (relMode) {
    if (!locked()) { lockClick = true; startRelLock(); return; }
    send({t:"bdown", b:e.button}); return;
  }
  send({t:"down", b:e.button, ...pos(e.clientX, e.clientY)});
});
cv.addEventListener("mouseup", e => {
  e.preventDefault();
  if (subMode) return;
  if (relMode) {
    if (lockClick) { lockClick = false; return; }
    if (locked()) send({t:"bup", b:e.button});
    return;
  }
  send({t:"up", b:e.button, ...pos(e.clientX, e.clientY)});
});
// Chrome は全画面＋キーボード固定のときだけ、Esc や Ctrl+W などをページに渡してくれる
const canKeyLock = !!(navigator.keyboard && navigator.keyboard.lock);
let fsByRel = false;
// 全画面とマウスの固定を同時に頼むと片方が断られるので、全画面 → キーボード固定 → マウス固定の順にする
async function startRelLock(){
  if (!canKeyLock) {
    showStatus(window.isSecureContext
      ? "このブラウザはキーボード固定に対応していないため、Esc で解除されます"
      : "Esc を Windows に送るには https:// の URL で開いてください（今は Esc で解除されます）", 4000);
  } else if (!document.fullscreenElement) {
    try {
      fsByRel = true;
      await document.documentElement.requestFullscreen();
      await navigator.keyboard.lock();
    } catch (err) {
      fsByRel = false;
      showStatus("全画面にできませんでした: " + (err && err.message || err), 5000);
    }
  } else {
    try { await navigator.keyboard.lock(); } catch (_) {}
  }
  try { await cv.requestPointerLock(); }
  catch (_) { showStatus("もう一度画面をクリックすると、マウスを固定します", 2500); }
}
document.addEventListener("pointerlockerror", () => {
  if (relMode) showStatus("もう一度画面をクリックすると、マウスを固定します", 2500);
});
function leaveKeyLock(){
  if (canKeyLock) navigator.keyboard.unlock();
  if (fsByRel && document.fullscreenElement) document.exitFullscreen().catch(() => {});
  fsByRel = false;
}
document.addEventListener("fullscreenchange", () => {
  if (!canKeyLock) return;
  // 全画面のときは、いつも Esc や Ctrl+W などを Windows に送る（解除は Esc の長押し）
  if (document.fullscreenElement) navigator.keyboard.lock().catch(() => {});
  else { navigator.keyboard.unlock(); fsByRel = false; }
});
document.addEventListener("pointerlockchange", () => {
  if (locked()) showStatus(document.fullscreenElement && canKeyLock
      ? "画面をまたいで操作中（Esc を長押しで解除）" : "画面をまたいで操作中（Esc で解除）", 2500);
  else if (relMode) { send({t:"release"}); showStatus("クリックすると、またぐ操作に戻ります", 2500); }
});
cv.addEventListener("contextmenu", e => e.preventDefault());
cv.addEventListener("wheel", e => {
  e.preventDefault();
  if (subMode) return;
  wheelAcc += e.deltaY * (e.deltaMode === 1 ? 33 : 1);
  const steps = Math.trunc(wheelAcc / 100);
  if (steps) { wheelAcc -= steps * 100; send({t:"wheel", dy: -steps}); }
}, {passive:false});

// ---------- タッチ（iPad） ----------
// タップ = 左クリック / 長押し = 右クリック / なぞる = ドラッグ / 2 本指 = スクロール
// 2 本指: つまむ/広げる = 拡大縮小、はみ出している方向へのドラッグ = 表示をずらす、それ以外 = スクロール
let touch = null, lpTimer = null, two = null;
function twoInfo(e){
  const a = e.touches[0], b = e.touches[1];
  return {d: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY) || 1,
          mx: (a.clientX + b.clientX) / 2, my: (a.clientY + b.clientY) / 2};
}
function endDrag(){ if (touch && touch.dragging) send({t:"up", b:0, ...touch.p}); }
cv.addEventListener("touchstart", e => {
  e.preventDefault();
  if (subMode) { peekBar(); return; }
  if (e.touches.length === 2) {
    clearTimeout(lpTimer); endDrag(); touch = null;
    const t = twoInfo(e);
    two = {d0: t.d, mx0: t.mx, my0: t.my, z0: currentZoom(), px0: panX, py0: panY,
           sy: t.my, mode: null};
    return;
  }
  if (e.touches.length !== 1) return;
  const t = e.touches[0], p = pos(t.clientX, t.clientY);
  touch = {sx: t.clientX, sy: t.clientY, p, dragging: false, long: false};
  send({t:"move", ...p});
  lpTimer = setTimeout(() => {
    if (touch && !touch.dragging) { touch.long = true; send({t:"click", b:2, ...touch.p}); }
  }, 550);
}, {passive:false});
cv.addEventListener("touchmove", e => {
  e.preventDefault();
  if (subMode) return;
  if (e.touches.length === 2 && two) {
    const t = twoInfo(e), dx = t.mx - two.mx0, dy = t.my - two.my0;
    if (!two.mode && frame) {
      if (Math.abs(t.d / two.d0 - 1) > 0.08) two.mode = "pinch";
      else if (Math.hypot(dx, dy) > 12) {
        const L = layout();
        const canPan = Math.abs(dx) > Math.abs(dy) ? L.w > innerWidth + 1 : L.h > innerHeight + 1;
        two.mode = canPan ? "pan" : "scroll";
      }
    }
    if (two.mode === "pinch") {
      const z = Math.min(6, Math.max(1, two.z0 * t.d / two.d0));
      const r = z / two.z0, cx = innerWidth / 2, cy = innerHeight / 2;
      // 指の間の点が、指と一緒に動くように位置を合わせる
      panX = t.mx - cx - (two.mx0 - cx - two.px0) * r;
      panY = t.my - cy - (two.my0 - cy - two.py0) * r;
      zoomUser = z; draw();
    } else if (two.mode === "pan") {
      panX = two.px0 + dx; panY = two.py0 + dy; draw();
    } else if (two.mode === "scroll") {
      const steps = Math.trunc((t.my - two.sy) / 30);
      if (steps) { send({t:"wheel", dy: steps}); two.sy += steps * 30; }
    }
    return;
  }
  if (!touch || e.touches.length !== 1) return;
  const t = e.touches[0], p = pos(t.clientX, t.clientY);
  if (!touch.dragging && !touch.long && Math.hypot(t.clientX - touch.sx, t.clientY - touch.sy) > 10) {
    clearTimeout(lpTimer); touch.dragging = true; send({t:"down", b:0, ...touch.p});
  }
  if (touch.dragging) { touch.p = p; send({t:"move", ...p}); }
}, {passive:false});
function touchEnd(e, cancelled){
  e.preventDefault(); clearTimeout(lpTimer);
  if (subMode) { touch = null; two = null; return; }
  if (e.touches.length < 2) two = null;
  if (!touch) return;
  if (touch.dragging) endDrag();
  else if (!touch.long && !cancelled) {
    send({t:"click", b: rightNext ? 2 : 0, ...touch.p});
    if (rightNext) { rightNext = false; rcBtn.classList.remove("on"); }
  }
  touch = null;
}
cv.addEventListener("touchend", e => touchEnd(e, false), {passive:false});
cv.addEventListener("touchcancel", e => touchEnd(e, true), {passive:false});

// ---------- コピー＆ペーストの共有（文字だけ） ----------
// http のページでは navigator.clipboard が使えないので、ブラウザの「貼り付け」イベントと
// execCommand("copy") を使う（どちらも http でも動く）。
let serverVer = "-", serverClip = false, clipOn = true;
let hostClip = null;       // PC でコピーされたが、まだこの端末のクリップボードに入れられていない文字
let lastLocal = null;      // この端末のクリップボードの、最後に確認した中身
let localMaybeNew = true;  // この端末で新しくコピーされた可能性があるか（ほかのウィンドウに移ったら true）
let pasteWait = null;      // Ctrl+V を押して、ブラウザから中身が届くのを待っている間のキー操作
try { clipOn = localStorage.getItem("rd_clip") !== "0"; } catch(_) {}
const normNL = s => s.replace(/\r\n/g, "\n");
const clipActive = () => serverClip && clipOn && !subMode;
const clipBtn = document.getElementById("clipbtn");
function sendClipCfg(){
  clipBtn.style.display = serverClip ? "" : "none";
  clipBtn.textContent = "コピペの共有：" + (clipOn ? "オン" : "オフ");
  if (serverClip) send({t:"clipcfg", on: clipActive()});
}
clipBtn.addEventListener("click", () => {
  document.getElementById("menu").classList.remove("show");
  clipOn = !clipOn; hostClip = null; localMaybeNew = true;
  try { localStorage.setItem("rd_clip", clipOn ? "1" : "0"); } catch(_) {}
  sendClipCfg();
  showStatus(clipOn ? "この端末と PC でコピーした文字を共有します" : "コピペの共有をオフにしました", 2500);
});
function onHostClip(m){
  if (!clipActive()) return;
  hostClip = m.s; localMaybeNew = false;  // PC 側のほうが新しい（画像などのときは m.s が null）
  if (m.big) showStatus("PC でコピーした文字が長すぎるため、この端末には共有しませんでした", 4000);
  writeLocalClip();
}
function writeLocalClip(){
  if (hostClip === null || !document.hasFocus()) return;
  const text = hostClip;
  const done = () => { if (hostClip === text) { hostClip = null; lastLocal = text; } };
  if (document.activeElement !== kbd) {  // 文字入力中は、キーボードが閉じてしまうので触らない
    const prev = document.activeElement, ta = document.createElement("textarea");
    ta.value = text; ta.readOnly = true;
    ta.style.cssText = "position:fixed;left:0;top:0;width:1px;height:1px;opacity:0;font-size:16px";
    document.body.appendChild(ta);
    let ok = false;
    try { ta.focus({preventScroll: true}); ta.select(); ok = document.execCommand("copy"); } catch(_) {}
    ta.remove();
    if (prev && prev !== document.body && prev.focus) prev.focus({preventScroll: true});
    if (ok) { done(); return; }
  }
  if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(done, () => {});
}
// ブラウザは、操作の直後にしかコピーを許さない。入れられなかった分は、次の操作のときに入れる
for (const n of ["mousedown", "mouseup", "keydown", "keyup", "touchend"])
  addEventListener(n, () => { if (hostClip !== null) writeLocalClip(); }, {capture: true, passive: true});
addEventListener("blur", () => { localMaybeNew = true; });

// 貼り付けの中身を待っている間は、キー操作の順番が入れ替わらないようにためておく
function sendKey(o){ if (pasteWait) pasteWait.queue.push(o); else send(o); }
function isPasteKey(e){
  if (e.altKey || e.metaKey) return false;
  return (e.ctrlKey && e.code === "KeyV") || (e.shiftKey && !e.ctrlKey && e.key === "Insert");
}
function finishPaste(text){
  const w = pasteWait;
  if (!w) return;
  pasteWait = null; clearTimeout(w.timer);
  const key = {key: w.key, code: w.code};
  const s = text ? normNL(text) : "";
  let first = {t:"kd", ...key};
  if (s) {
    // PC でコピーした後に、この端末の古い中身で上書きしてしまわないようにする
    const fresh = localMaybeNew && hostClip === null && s !== lastLocal;
    if (fresh && (s.length > 300000 || new Blob([JSON.stringify(s)]).size > 900000)) {
      first = null;
      showStatus("コピーした文字が長すぎるため、貼り付けできません", 4000);
    } else {
      if (fresh) first = {t:"paste", s, ...key};
      lastLocal = s;
    }
    localMaybeNew = false;
  }
  if (first) send(first);
  w.queue.forEach(send);
}
document.addEventListener("paste", e => {
  if (!pasteWait) return;  // 文字入力欄への貼り付けや、Linux の中クリック貼り付け
  e.preventDefault();
  finishPaste(e.clipboardData ? e.clipboardData.getData("text/plain") : "");
});

// ---------- キーボード（そのまま転送） ----------
addEventListener("keydown", e => {
  if (lockEl.classList.contains("show")) {
    if (/^[0-9]$/.test(e.key)) pinKey(e.key);
    else if (e.key === "Backspace") pinKey("del");
    e.preventDefault(); return;
  }
  if (document.activeElement === kbd || document.activeElement.tagName === "SELECT") return;
  if (subMode) return;
  if (e.isComposing || e.key === "Process" || e.key === "Unidentified") return;
  if (clipActive() && isPasteKey(e) && !e.repeat && !pasteWait) {
    // preventDefault しないと、ブラウザが「貼り付け」イベントで中身を渡してくれる
    pasteWait = {key: e.key, code: e.code, queue: [], timer: setTimeout(() => finishPaste(""), 300)};
    return;
  }
  e.preventDefault(); sendKey({t:"kd", key:e.key, code:e.code});
});
addEventListener("keyup", e => {
  if (lockEl.classList.contains("show")) return;
  if (subMode) return;
  if (document.activeElement === kbd || document.activeElement.tagName === "SELECT") return;
  if (e.key === "Process" || e.key === "Unidentified") return;
  e.preventDefault(); sendKey({t:"ku", key:e.key, code:e.code});
});
addEventListener("blur", () => sendKey({t:"release"}));
document.addEventListener("visibilitychange", () => { if (document.hidden) sendKey({t:"release"}); });

// ---------- 文字入力モード（iPad のソフトキーボードや手元の日本語入力） ----------
const SENT = "\u200b";
let composing = false;
function resetKbd(){ kbd.value = SENT; try { kbd.setSelectionRange(1, 1); } catch(_) {} }
function flush(){
  const v = kbd.value;
  if (v.length === 0) send({t:"tap", key:"Backspace"});
  else if (v.startsWith(SENT)) { const s = v.slice(1); if (s) send({t:"text", s}); }
  else send({t:"text", s: v.replaceAll(SENT, "")});
  resetKbd();
}
kbd.addEventListener("compositionstart", () => composing = true);
kbd.addEventListener("compositionend", () => { composing = false; flush(); });
kbd.addEventListener("input", e => { if (composing || e.isComposing) return; flush(); });
kbd.addEventListener("keydown", e => {
  if (composing || e.isComposing) return;
  const pass = ["Enter","Tab","Escape","ArrowUp","ArrowDown","ArrowLeft","ArrowRight","Delete"];
  if (pass.includes(e.key)) { e.preventDefault(); send({t:"tap", key:e.key}); }
});
kbd.addEventListener("focus", () => kbBtn.classList.add("on"));
kbd.addEventListener("blur",  () => kbBtn.classList.remove("on"));

// ---------- ツールバー ----------
const kbBtn = document.getElementById("kb"), rcBtn = document.getElementById("rc");
kbBtn.addEventListener("click", () => {
  if (document.activeElement === kbd) kbd.blur(); else { resetKbd(); kbd.focus(); }
});
rcBtn.addEventListener("click", () => { rightNext = !rightNext; rcBtn.classList.toggle("on", rightNext); });
// ---------- 画面・画質・fps の選択メニュー ----------
const picker = document.createElement("div");
picker.id = "picker";
document.body.appendChild(picker);
const pickers = [];
function refreshPickers(){
  for (const {sel, btn} of pickers) {
    const o = sel.options[sel.selectedIndex];
    btn.textContent = (o ? o.textContent : "-") + " ▴";
    btn.style.display = sel.style.display === "none" || !sel.options.length ? "none" : "";
  }
}
function openPicker(sel){
  if (picker.classList.contains("show") && picker.dataset.for === sel.id) { picker.classList.remove("show"); return; }
  menu.classList.remove("show");
  picker.innerHTML = "";
  picker.dataset.for = sel.id;
  for (const o of sel.options) {
    const b = document.createElement("button");
    b.textContent = o.textContent;
    if (o.value === sel.value) b.classList.add("cur");
    b.addEventListener("click", () => {
      picker.classList.remove("show");
      if (sel.value !== o.value) { sel.value = o.value; sel.dispatchEvent(new Event("change")); }
      refreshPickers();
    });
    picker.appendChild(b);
  }
  picker.classList.add("show");
}
for (const id of ["mon", "q", "fps"]) {
  const sel = document.getElementById(id);
  const btn = document.createElement("button");
  btn.title = sel.title;
  btn.addEventListener("click", e => { e.stopPropagation(); openPicker(sel); });
  sel.parentNode.insertBefore(btn, sel);
  pickers.push({sel, btn});
  new MutationObserver(refreshPickers).observe(sel, {childList: true, attributes: true});
}
refreshPickers();

// ---------- そのほかの操作メニュー ----------
const menu = document.getElementById("menu");
document.getElementById("more").addEventListener("click", e => {
  picker.classList.remove("show");
  menu.classList.toggle("show"); e.stopPropagation();
});
cv.addEventListener("touchstart", () => { menu.classList.remove("show"); picker.classList.remove("show"); }, {passive:true});
cv.addEventListener("mousedown", () => { menu.classList.remove("show"); picker.classList.remove("show"); });
menu.querySelectorAll("button[data-keys]").forEach(b => b.addEventListener("click", () => {
  send({t:"combo", keys: b.dataset.keys.split(",")});
  menu.classList.remove("show");
}));
// 今表示している画面（受け取った映像）を PNG にしてダウンロードする
document.getElementById("saveimg").addEventListener("click", () => {
  menu.classList.remove("show");
  if (!frame) { showStatus("まだ画面を受け取っていません", 2000); return; }
  fb.toBlob(blob => {
    if (!blob) return;
    const d = new Date(), z = n => String(n).padStart(2, "0");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `remote-${d.getFullYear()}${z(d.getMonth()+1)}${z(d.getDate())}-${z(d.getHours())}${z(d.getMinutes())}${z(d.getSeconds())}.png`;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 10000);
    showStatus("画像を保存しました（画質の設定どおりの解像度です）", 2500);
  }, "image/png");
});
// ---------- サブディスプレイモード ----------
// PC の画面を映すだけの端末にする：PC のカーソルを描き、この端末からの操作は送らず、
// ツールバーを隠し、画面が消えないようにする。画面をタップ／クリックするとツールバーが少し出る。
let subMode = false, wakeLock = null, peekTimer = null, localCurTimer = null;
// サブディスプレイモードでも、この端末のマウスを動かしたときは手元のカーソルを出し、
// しばらく動かさなければ消す
const LOCAL_CURSOR_HIDE_MS = 3000;
function showLocalCursor(){
  cv.style.cursor = "default";
  clearTimeout(localCurTimer);
  localCurTimer = setTimeout(() => { if (subMode) cv.style.cursor = "none"; }, LOCAL_CURSOR_HIDE_MS);
}
function peekBar(){
  document.body.classList.add("peek");
  clearTimeout(peekTimer);
  peekTimer = setTimeout(() => {
    // 「⋯」メニューを開いている間や、ツールバー・メニューの上にマウスがある間は隠さない
    const bar = document.getElementById("bar");
    if (menu.classList.contains("show") || picker.classList.contains("show") ||
        bar.matches(":hover") || menu.matches(":hover") || picker.matches(":hover")) { peekBar(); return; }
    document.body.classList.remove("peek");
  }, 5000);
}
// ツールバーやメニューを触るたびに、隠れるまでの時間を延ばす
for (const id of ["bar", "menu", "picker"]) {
  const el = document.getElementById(id);
  for (const ev of ["pointerdown", "pointermove", "change"]) el.addEventListener(ev, () => { if (subMode) peekBar(); });
}
async function keepAwake(){
  if (!subMode || document.hidden) return;
  if (!("wakeLock" in navigator)) return false;
  try {
    wakeLock = await navigator.wakeLock.request("screen");
    return true;
  } catch (_) { return false; }
}
document.addEventListener("visibilitychange", () => { if (subMode && !document.hidden) keepAwake(); });
async function setSubMode(on, fromClick){
  subMode = on;
  sendClipCfg();
  document.body.classList.toggle("sub", on);
  document.getElementById("submode").classList.toggle("on", on);
  document.getElementById("submode").textContent = on ? "サブディスプレイモードを終了" : "サブディスプレイモード";
  try { localStorage.setItem("rd_sub", on ? "1" : "0"); } catch(_) {}
  if (on) {
    if (relMode) relBtn.click();          // 「またぐ」は使わない
    cv.style.cursor = "none";
    send({t:"release"});
    if (fromClick && !document.fullscreenElement && document.documentElement.requestFullscreen)
      document.documentElement.requestFullscreen().catch(() => {});
    const awake = await keepAwake();
    showStatus(awake === false
      ? "サブディスプレイモード（画面が消えないようにするには https の URL で開くか、端末の自動ロックをオフにしてください）"
      : "サブディスプレイモード：画面をタップするとツールバーが出ます", 4000);
  } else {
    if (wakeLock) { wakeLock.release().catch(() => {}); wakeLock = null; }
    document.body.classList.remove("peek");
    cv.style.cursor = cssCursor();
    showStatus("サブディスプレイモードを終了しました", 1500);
  }
  requestDraw();
}
document.getElementById("submode").addEventListener("click", () => {
  menu.classList.remove("show");
  setSubMode(!subMode, true);
});
// ---------- 統計表示（どこで時間がかかっているかを見る） ----------
const stat = {frames: 0, decMs: 0, lagMs: 0, bytes: 0, rtt: null, server: null};
let statsOn = false, statsTimer = null;
const statsEl = document.getElementById("stats"), statsBtn = document.getElementById("statsbtn");
function setStats(on){
  statsOn = on;
  statsEl.classList.toggle("show", on);
  statsBtn.textContent = on ? "統計を隠す" : "統計を表示";
  try { localStorage.setItem("rd_stats", on ? "1" : "0"); } catch(_) {}
  send({t:"stats", on});
  clearInterval(statsTimer);
  if (!on) return;
  stat.frames = stat.decMs = stat.bytes = stat.lagMs = 0;
  statsTimer = setInterval(() => {
    send({t:"ping", ts: performance.now()});
    const sv = stat.server || {};
    const dec = stat.frames ? (stat.decMs / stat.frames).toFixed(1) : "-";
    statsEl.textContent =
      "この端末\n" +
      `  表示 ${stat.frames} fps   ${String(sv.codec || "").startsWith("H.264") ? "再生の遅れ" : "描画"} ${dec} ms\n` +
      `  受信 ${Math.round(stat.bytes * 8 / 1000)} kbps\n` +
      "通信\n" +
      `  往復 ${stat.rtt == null ? "-" : stat.rtt.toFixed(1)} ms\n` +
      (useMse && mse ? `  未再生 ${stat.frames ? (stat.lagMs / stat.frames).toFixed(0) : "-"} ms   映像 ${fb.width}×${fb.height}\n  調整 ${tuneText()}\n` : "") +
      `Windows（版 ${serverVer}）\n` +
      `  撮影 ${sv.cap_fps ?? "-"} fps (${sv.method ?? "-"})   送信 ${sv.sent_fps ?? "-"} fps / 目標 ${sv.target_fps ?? "-"}\n` +
      `  方式 ${sv.codec ?? "-"}${String(sv.codec || "").startsWith("H.264") ? (useMse ? "（動画プレーヤーで再生）" : hwPref === "prefer-software" ? "（この端末は CPU で再生）" : "") : ""}\n` +
      `  圧縮 ${sv.enc_ms ?? "-"} ms   送信量 ${sv.kbps ?? "-"} kbps`;
    stat.frames = stat.decMs = stat.bytes = stat.lagMs = 0;
  }, 1000);
}
statsBtn.addEventListener("click", () => { menu.classList.remove("show"); setStats(!statsOn); });
const codecBtn = document.getElementById("codecbtn");
function updCodecBtn(){ codecBtn.textContent = codecPref === "jpeg" ? "映像の方式：JPEG" : "映像の方式：自動（H.264）"; }
updCodecBtn();
codecBtn.addEventListener("click", () => {
  menu.classList.remove("show");
  codecPref = codecPref === "jpeg" ? "auto" : "jpeg";
  if (codecPref === "auto") { h264Broken = false; h264Errors = 0; h264Shown = false; hwPref = "no-preference"; }
  try { localStorage.setItem("rd_codec", codecPref); } catch(_) {}
  updCodecBtn();
  needKey = true;
  sendCfg();
  showStatus(codecPref === "jpeg" ? "JPEG で送ります"
    : (h264Ok ? "H.264 で送ります" : "このブラウザは H.264 の再生に対応していないため、JPEG のままです"), 2500);
});
let quitting = false, manualClose = false;
// ホーム画面に追加したときは Safari の再読み込みボタンがないので、ここから再読み込みできるようにする
function reloadPage(){ manualClose = true; send({t:"release"}); location.reload(); }
document.getElementById("reload").addEventListener("click", reloadPage);
document.getElementById("reload2").addEventListener("click", reloadPage);
const paused = document.getElementById("paused");
document.getElementById("disc").addEventListener("click", () => {
  menu.classList.remove("show");
  manualClose = true;
  if (audioOn) { audioOn = false; sndBtn.classList.remove("on"); sndBtn.textContent = "🔇"; }
  send({t:"release"});
  if (ws) ws.close();
  st.style.display = "none";
  paused.classList.add("show");
  try { window.close(); } catch(_) {}  // スクリプトで開いたタブなら閉じられる
});
document.getElementById("reconn").addEventListener("click", () => {
  manualClose = false;
  paused.classList.remove("show");
  showStatus("接続中…");
  connect();
});
document.getElementById("restart").addEventListener("click", () => {
  menu.classList.remove("show");
  if (!confirm("PC 側のリモートデスクトップを再起動します。数秒で自動的につなぎ直します。よろしいですか？")) return;
  send({t:"restart_server"});
});
document.getElementById("quit").addEventListener("click", () => {
  menu.classList.remove("show");
  if (!confirm("PC 側のリモートデスクトップのサーバーを終了します。\nもう一度使うには、PC で start.bat を起動し直す必要があります。終了しますか？")) return;
  quitting = true;
  send({t:"quit_server"});
});
// ---------- PIN 入力画面 ----------
const lockEl = document.getElementById("lock"), lockMsg = document.getElementById("lockMsg");
const dotsEl = document.getElementById("dots"), dots = [...dotsEl.children];
let savedPin = null, pinBuf = "";  // 自動再接続のときだけ使い回す（ページを開き直すと消える）
function updDots(){ dots.forEach((d, i) => d.classList.toggle("on", i < pinBuf.length)); }
function showLock(msg, err){
  pinBuf = ""; updDots();
  lockMsg.textContent = msg || "PIN を入力";
  lockMsg.classList.toggle("err", !!err);
  if (err) { dotsEl.classList.remove("shake"); void dotsEl.offsetWidth; dotsEl.classList.add("shake"); }
  st.style.display = "none";
  lockEl.classList.add("show");
}
function hideLock(){ lockEl.classList.remove("show"); }
function pinKey(k){
  if (k === "del") pinBuf = pinBuf.slice(0, -1);
  else if (pinBuf.length < 4) pinBuf += k;
  updDots();
  if (pinBuf.length === 4) {
    savedPin = pinBuf;
    lockMsg.textContent = "確認中…"; lockMsg.classList.remove("err");
    send({t:"auth", pin: pinBuf});
  }
}
document.querySelectorAll("#pad button").forEach(b => b.addEventListener("click", () => {
  pinKey(b.dataset.k || b.textContent);
}));
const sndBtn = document.getElementById("snd");
sndBtn.addEventListener("click", () => {
  // iPhone / iPad では、ボタンを押した瞬間に音声を準備しないと鳴らない
  if (!actx) {
    const AC = window.AudioContext || window.webkitAudioContext;
    actx = new AC();
    try { if (navigator.audioSession) navigator.audioSession.type = "playback"; } catch(_) {}
  }
  actx.resume();
  audioOn = !audioOn;
  sndBtn.classList.toggle("on", audioOn);
  sndBtn.textContent = audioOn ? "🔊" : "🔇";
  nextT = 0;
  send({t:"audio", on: audioOn});
});
const fitBtn = document.getElementById("fit");
fitBtn.classList.toggle("on", fillMode);
fitBtn.addEventListener("click", () => {
  // ピンチで拡大していたら、まず元に戻す。そうでなければ「いっぱい」を切り替える
  if (zoomUser !== null) zoomUser = null; else fillMode = !fillMode;
  panX = panY = 0;
  fitBtn.classList.toggle("on", fillMode);
  try { localStorage.setItem("rd_fill", fillMode ? "1" : "0"); } catch(_) {}
  draw();
});
const relBtn = document.getElementById("rel");
// マウスやトラックパッドがつながっている端末なら表示する（タッチ画面付き PC も含む）
if (!matchMedia("(any-pointer: fine)").matches) relBtn.style.display = "none";
relBtn.addEventListener("click", () => {
  relMode = !relMode;
  relBtn.classList.toggle("on", relMode);
  if (!relMode) cv.style.cursor = cssCursor();
  if (!relMode && locked()) document.exitPointerLock();
  if (!relMode) leaveKeyLock();
  if (relMode) showStatus("画面をクリックすると、マウスで画面をまたげます（Esc で解除）", 3000);
  sendCfg();
});
document.getElementById("ime").addEventListener("click", () => send({t:"tap", key:"IME"}));
// 画質とフレームレートは端末ごとに覚えておく
for (const id of ["q", "fps"]) {
  const el = document.getElementById(id);
  try { const v = localStorage.getItem("rd_" + id); if (v && [...el.options].some(o => o.value === v)) el.value = v; } catch(_) {}
  el.addEventListener("change", e => {
    try { localStorage.setItem("rd_" + id, el.value); } catch(_) {}
    sendCfg(); e.target.blur();
  });
}
document.getElementById("fs").addEventListener("click", () => {
  const el = document.documentElement;
  if (document.fullscreenElement || document.webkitFullscreenElement)
    (document.exitFullscreen || document.webkitExitFullscreen).call(document);
  else if (el.requestFullscreen) el.requestFullscreen();
  else if (el.webkitRequestFullscreen) el.webkitRequestFullscreen();
  else showStatus("このブラウザは全画面に対応していません（ホーム画面に追加すると全画面で開けます）", 3000);
});
document.getElementById("tg").addEventListener("click", e => {
  const tools = document.getElementById("tools");
  tools.classList.toggle("hide");
  e.target.textContent = tools.classList.contains("hide") ? "▴" : "▾";
});
try { if (localStorage.getItem("rd_stats") === "1") setStats(true); } catch(_) {}
// 前回サブディスプレイモードだった端末は、開いたときからサブディスプレイモードにする
try { if (localStorage.getItem("rd_sub") === "1") setSubMode(true, false); } catch(_) {}
</script>
</body></html>
"""


def main():
    global PIN
    if "--set-pin" in sys.argv:
        set_pin_interactive()
        return
    PIN = load_pin()
    app = web.Application()

    async def start_bg(app):
        app["watcher"] = asyncio.create_task(monitor_watcher())
        if CLIP_OK:
            app["clip"] = asyncio.create_task(clip_watcher())

    async def stop_bg(app):
        app["watcher"].cancel()
        if "clip" in app:
            app["clip"].cancel()

    app.on_startup.append(start_bg)
    app.on_cleanup.append(stop_bg)
    app.router.add_get("/", index)
    app.router.add_get("/ws", ws_handler)
    ip = local_ip()
    print("=" * 60)
    print(" リモートデスクトップ サーバー起動")
    for i, m in enumerate(MONITORS):
        label = "すべて" if i == 0 else f"モニター{i}"
        mark = " ← 最初に表示" if i == MONITOR_INDEX else ""
        print(f"  [{i}] {label}: {m['width']}x{m['height']}{mark}")
    print(f" 最初のフレームレート: {FPS} fps（画面のメニューで変更できます）")
    print(" 撮影方式:", "GPU（使えないモニターは自動で CPU）" if USE_DX else "CPU（mss）")
    print(" 映像の方式:", "H.264（対応していないブラウザには JPEG）" if av is not None
          else "JPEG のみ（H.264 を使うには pip install av）")
    if av is not None:
        src = "（RD_H264 で指定）" if os.environ.get("RD_H264") else ""
        print(" H.264 で試す順番" + src + ":", " → ".join(H264_ORDER))
    ts_name = fetch_tailscale_cert()
    try:
        ssl_ctx = make_ssl_context()
    except Exception as e:
        print(" https の証明書を読み込めませんでした:", e)
        ssl_ctx = None
    print(" Chrome / iPad で次の URL を開いてください:")
    print(f"   http://{ip}:{PORT}/?token={TOKEN}")
    if ssl_ctx and ts_name:
        print(" https（Esc などを Windows に送れる。Tailscale をオンにして開く）:")
        print(f"   https://{ts_name}:{HTTPS_PORT}/?token={TOKEN}")
    print(" 終了するには Ctrl+C")
    print("=" * 60)

    async def serve():
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", PORT).start()
        if ssl_ctx:
            await web.TCPSite(runner, "0.0.0.0", HTTPS_PORT, ssl_context=ssl_ctx).start()
            asyncio.create_task(cert_renewer(ssl_ctx))
        await asyncio.Event().wait()

    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
