#!/usr/bin/env python3
"""Upscale gambar ke 8K (sisi panjang 7680 px) tanpa mengubah isi gambar.

Metodenya murni deterministik (tanpa model generatif), sehingga bentuk, warna,
dan setiap huruf tetap sama persis dengan sumbernya:

  1. Luma (Y) di-upscale dengan Lanczos-3 dalam float32.
  2. Chroma (Cr/Cb) di-upscale dengan bicubic.
  3. Luma dipertajam dengan unsharp mask yang hanya bekerja di sekitar tepi
     (gradient-gated), di-clamp ke rentang lokal supaya tidak ada overshoot,
     lalu tepinya ditegakkan dengan toggle filter 3x3 (Kramer-Bruckner) yang
     juga di-gradient-gate. Toggle filter hanya menggeser piksel ke nilai
     ekstrem lokal, jadi tidak menghasilkan halo dan tidak meratakan gradien
     halus.
  4. Chroma ditegakkan dengan toggle filter yang sama (1 iterasi) supaya tepi
     warna mengikuti tepi teks tanpa membuat garis warna.

Memerlukan: numpy, opencv-python-headless, Pillow.

Pemakaian:
    python upscale.py <masukan> <keluaran.jpg> [sisi_panjang] [dpi]
"""
import sys
import time

import cv2
import numpy as np
from PIL import Image

LONG_SIDE = 7680

# penajaman luma
USM_SIGMA = 2.5       # radius penghalus unsharp mask (px pada resolusi keluaran)
USM_AMOUNT = 1.0      # kekuatan unsharp mask
USM_G0, USM_G1 = 2.0, 8.0      # gerbang gradien untuk unsharp mask (level/px)

CLAMP_R = 6          # radius jendela clamp lokal setelah unsharp mask

TOGGLE_K = 3          # ukuran jendela toggle filter luma
TOGGLE_ITERS = 2
TOGGLE_DT = 0.5
TOGGLE_G0, TOGGLE_G1 = 6.0, 16.0   # gerbang gradien untuk toggle luma

# penajaman chroma
CHROMA_K = 3
CHROMA_ITERS = 1
CHROMA_G0, CHROMA_G1 = 1.5, 4.0

TILE = 1536
MARGIN = 24


def smoothstep(x, a, b):
    w = np.clip((x - a) / (b - a), 0.0, 1.0)
    return w * w * (3.0 - 2.0 * w)


def grad_mag(u, sigma=1.0):
    s = cv2.GaussianBlur(u, (0, 0), sigma)
    gx = cv2.Sobel(s, cv2.CV_32F, 1, 0, ksize=3) / 8.0
    gy = cv2.Sobel(s, cv2.CV_32F, 0, 1, ksize=3) / 8.0
    return np.sqrt(gx * gx + gy * gy)


def gated_usm(u, sigma, amount, g0, g1):
    d = u - cv2.GaussianBlur(u, (0, 0), sigma)
    return u + smoothstep(grad_mag(u), g0, g1) * amount * d


def gated_toggle(u, ksize, iters, dt, g0, g1):
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (ksize, ksize))
    u = u.copy()
    w = smoothstep(grad_mag(u), g0, g1)
    for _ in range(iters):
        dil = cv2.dilate(u, k)
        ero = cv2.erode(u, k)
        target = np.where((dil - u) < (u - ero), dil, ero)
        u = u + dt * w * (target - u)
    return u


def clamp_local(u, ref, r):
    """Batasi u ke rentang lokal [min, max] dari ref (mencegah overshoot/halo)."""
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))
    return np.minimum(np.maximum(u, cv2.erode(ref, k)), cv2.dilate(ref, k))


def sharpen_luma(u):
    s = gated_usm(u, USM_SIGMA, USM_AMOUNT, USM_G0, USM_G1)
    s = clamp_local(s, u, CLAMP_R)
    return gated_toggle(s, TOGGLE_K, TOGGLE_ITERS, TOGGLE_DT, TOGGLE_G0, TOGGLE_G1)


def sharpen_chroma(u):
    return gated_toggle(u, CHROMA_K, CHROMA_ITERS, TOGGLE_DT, CHROMA_G0, CHROMA_G1)


def upscale(src, dst, long_side=LONG_SIDE, dpi=300, quality=95):
    t_start = time.time()
    im = cv2.imread(src, cv2.IMREAD_COLOR)
    if im is None:
        raise SystemExit(f"gagal membaca {src}")
    h, w = im.shape[:2]
    s = long_side / max(h, w)
    W, H = int(round(w * s)), int(round(h * s))
    print(f"sumber {w}x{h} -> keluaran {W}x{H} (faktor {s:.4f}x)")

    ycc = cv2.cvtColor(im, cv2.COLOR_BGR2YCrCb)
    Y = ycc[..., 0].astype(np.float32)
    # overshoot Lanczos (nilai <0 atau >255) dipotong supaya rentang nada tetap sama dengan sumber
    Yh = np.clip(np.asarray(Image.fromarray(Y).resize((W, H), Image.LANCZOS)), 0, 255)
    Crh = np.asarray(Image.fromarray(ycc[..., 1]).resize((W, H), Image.BICUBIC)).astype(np.float32)
    Cbh = np.asarray(Image.fromarray(ycc[..., 2]).resize((W, H), Image.BICUBIC)).astype(np.float32)

    out = np.empty((H, W, 3), np.uint8)
    n_tiles = 0
    for ty in range(0, H, TILE):
        for tx in range(0, W, TILE):
            x0, x1 = tx, min(tx + TILE, W)
            y0, y1 = ty, min(ty + TILE, H)
            xa, xb = max(0, x0 - MARGIN), min(W, x1 + MARGIN)
            ya, yb = max(0, y0 - MARGIN), min(H, y1 + MARGIN)

            St = sharpen_luma(Yh[ya:yb, xa:xb])
            Crt = sharpen_chroma(Crh[ya:yb, xa:xb])
            Cbt = sharpen_chroma(Cbh[ya:yb, xa:xb])

            tile = np.dstack([St, Crt, Cbt])[y0 - ya:y1 - ya, x0 - xa:x1 - xa]
            tile = np.clip(tile, 0, 255).astype(np.uint8)
            out[y0:y1, x0:x1] = cv2.cvtColor(tile, cv2.COLOR_YCrCb2BGR)
            n_tiles += 1
        print(f"  baris {min(ty + TILE, H)}/{H} selesai ({time.time() - t_start:.1f}s)", flush=True)

    rgb = cv2.cvtColor(out, cv2.COLOR_BGR2RGB)
    Image.fromarray(rgb).save(dst, quality=quality, subsampling=0, dpi=(dpi, dpi), optimize=True)
    print(f"tersimpan: {dst} ({n_tiles} tile, {time.time() - t_start:.1f}s)")


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    long_side = int(sys.argv[3]) if len(sys.argv) > 3 else LONG_SIDE
    dpi = int(sys.argv[4]) if len(sys.argv) > 4 else 300
    upscale(sys.argv[1], sys.argv[2], long_side, dpi)
