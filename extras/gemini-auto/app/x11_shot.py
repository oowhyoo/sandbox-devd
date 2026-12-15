#!/usr/bin/env python3
import ctypes
import os
import struct
import sys
import zlib


class _XImage(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("xoffset", ctypes.c_int),
        ("format", ctypes.c_int),
        ("data", ctypes.c_void_p),
        ("byte_order", ctypes.c_int),
        ("bitmap_unit", ctypes.c_int),
        ("bitmap_bit_order", ctypes.c_int),
        ("bitmap_pad", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("bytes_per_line", ctypes.c_int),
        ("bits_per_pixel", ctypes.c_int),
    ]


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)


def _encode_rgb_png(width: int, height: int, stride: int, bgra: bytes) -> bytes:
    rows = []
    row_bytes = width * 4
    for y in range(height):
        row = bytearray(1 + width * 3)
        base = y * stride
        line = bgra[base:base + row_bytes]
        row[1::3] = line[2::4]
        row[2::3] = line[1::4]
        row[3::3] = line[0::4]
        rows.append(bytes(row))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"".join(rows), 6)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def capture_x11_png(display_name: str = "") -> bytes:
    disp = (display_name or os.environ.get("DISPLAY") or ":99").encode("ascii")
    x11 = ctypes.cdll.LoadLibrary("libX11.so.6")
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XDefaultScreen.argtypes = [ctypes.c_void_p]
    x11.XDefaultScreen.restype = ctypes.c_int
    x11.XDisplayWidth.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XDisplayWidth.restype = ctypes.c_int
    x11.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XDisplayHeight.restype = ctypes.c_int
    x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XGetImage.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
        ctypes.c_uint, ctypes.c_uint, ctypes.c_ulong, ctypes.c_int,
    ]
    x11.XGetImage.restype = ctypes.POINTER(_XImage)
    x11.XDestroyImage.argtypes = [ctypes.POINTER(_XImage)]
    x11.XDestroyImage.restype = ctypes.c_int
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]

    dpy = x11.XOpenDisplay(disp)
    if not dpy:
        raise RuntimeError(f"cannot open X11 display {disp.decode('ascii', 'replace')}")
    img_ptr = None
    try:
        scr = x11.XDefaultScreen(dpy)
        width = int(x11.XDisplayWidth(dpy, scr))
        height = int(x11.XDisplayHeight(dpy, scr))
        root = x11.XDefaultRootWindow(dpy)
        img_ptr = x11.XGetImage(dpy, root, 0, 0, width, height, 0xFFFFFFFF, 2)
        if not img_ptr:
            raise RuntimeError("XGetImage returned null")
        img = img_ptr.contents
        if int(img.bits_per_pixel) != 32:
            raise RuntimeError(f"unsupported XImage bits_per_pixel={img.bits_per_pixel} (expected 32)")
        raw = ctypes.string_at(img.data, img.bytes_per_line * height)
        return _encode_rgb_png(width, height, img.bytes_per_line, raw)
    finally:
        if img_ptr:
            x11.XDestroyImage(img_ptr)
        x11.XCloseDisplay(dpy)


def main() -> None:
    sys.stdout.buffer.write(capture_x11_png())


if __name__ == "__main__":
    main()
