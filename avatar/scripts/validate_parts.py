#!/usr/bin/env python3
"""Measure Ray's 27 transparent layers without modifying the input artwork."""
import argparse
import json
from pathlib import Path

import numpy as np
from PIL import Image

ASSETS = Path(__file__).resolve().parents[2] / "src/ravora/web/live/ray-v2/assets"

ALL_PARTS = [
    ("01_hair_back.png",       "hair_back",       1,  True),
    ("26_arm_L.png",           "arm_L",           2,  True),
    ("27_arm_R.png",           "arm_R",           3,  True),
    ("02_body_outfit.png",     "body_outfit",     4,  True),
    ("17_hair_side_L.png",     "hair_side_L",     5,  True),
    ("18_hair_side_R.png",     "hair_side_R",     5,  True),
    ("04_face_base.png",       "face_base",       6,  True),
    ("05_cheek_blush.png",     "cheek_blush",     7,  False),
    ("06_eye_sclera_L.png",    "eye_sclera_L",    8,  True),
    ("07_eye_sclera_R.png",    "eye_sclera_R",    9,  True),
    ("08_eye_iris_L.png",      "eye_iris_L",     10,  True),
    ("09_eye_iris_R.png",      "eye_iris_R",     11,  True),
    ("24_eye_hl_L.png",        "eye_hl_L",       12,  True),
    ("25_eye_hl_R.png",        "eye_hl_R",       13,  True),
    ("10_eye_lid_L.png",       "eye_lid_L",      14,  True),
    ("11_eye_lid_R.png",       "eye_lid_R",      15,  True),
    ("20_eye_smile_L.png",     "eye_smile_L",    15,  False),
    ("21_eye_smile_R.png",     "eye_smile_R",    15,  False),
    ("12_mouth_closed.png",    "mouth_closed",   16,  True),
    ("22_mouth_soft_smile.png","mouth_soft_smile",17, False),
    ("23_mouth_talk_a.png",    "mouth_talk_a",   18,  False),
    ("13_mouth_open_smile.png","mouth_open_smile",19, False),
    ("14_mouth_open_o.png",    "mouth_open_o",   20,  False),
    ("15_brow_L.png",          "brow_L",         21,  True),
    ("16_brow_R.png",          "brow_R",         22,  True),
    ("03_earring_left.png",    "earring_left",   24,  True),
    ("19_hair_front.png",      "hair_front",     25,  True),
]


def alpha_over(dst: np.ndarray, src: np.ndarray) -> np.ndarray:
    """Composite straight-alpha src over straight-alpha dst."""
    sa = src[:, :, 3:4].astype(np.float32) / 255.0
    da = dst[:, :, 3:4].astype(np.float32) / 255.0
    out_a = sa + da * (1.0 - sa)
    safe_a = np.maximum(out_a, 1e-6)
    out_rgb = (src[:, :, :3].astype(np.float32) * sa + dst[:, :, :3].astype(np.float32) * da * (1.0 - sa)) / safe_a
    res = np.zeros_like(dst)
    res[:, :, :3] = np.clip(out_rgb, 0, 255).astype(np.uint8)
    res[:, :, 3:4] = np.clip(out_a * 255.0, 0, 255).astype(np.uint8)
    return res


def compute_ssim(img_a: np.ndarray, img_b: np.ndarray, mask: np.ndarray | None = None) -> float:
    """Standard windowed Gaussian SSIM (Wang et al. 2004) in luminance [0, 255]."""
    ya = (0.299 * img_a[:, :, 0] + 0.587 * img_a[:, :, 1] + 0.114 * img_a[:, :, 2]).astype(np.float32)
    yb = (0.299 * img_b[:, :, 0] + 0.587 * img_b[:, :, 1] + 0.114 * img_b[:, :, 2]).astype(np.float32)

    def gblur(arr):
        # Float-safe Gaussian blur via normalized 2D separable kernel (sigma=1.5, radius=5)
        r = 5
        x = np.arange(-r, r + 1, dtype=np.float32)
        k = np.exp(-(x * x) / (2 * 1.5 * 1.5))
        k /= k.sum()
        tmp = np.apply_along_axis(lambda v: np.convolve(np.pad(v, r, mode="reflect"), k, mode="valid"), 1, arr)
        return np.apply_along_axis(lambda v: np.convolve(np.pad(v, r, mode="reflect"), k, mode="valid"), 0, tmp)

    mu_a = gblur(ya)
    mu_b = gblur(yb)
    sig_a2 = np.maximum(0.0, gblur(ya * ya) - mu_a * mu_a)
    sig_b2 = np.maximum(0.0, gblur(yb * yb) - mu_b * mu_b)
    sig_ab = gblur(ya * yb) - mu_a * mu_b

    C1 = (0.01 * 255.0) ** 2
    C2 = (0.03 * 255.0) ** 2
    ssim_map = ((2 * mu_a * mu_b + C1) * (2 * sig_ab + C2)) / ((mu_a * mu_a + mu_b * mu_b + C1) * (sig_a2 + sig_b2 + C2))
    if mask is not None and mask.any():
        return float(ssim_map[mask].mean())
    return float(ssim_map.mean())


def contour(alpha):
    """Sample both lids at 32 positions supported by the opaque part of the eye."""
    inside = alpha > 90
    columns = np.flatnonzero(inside.any(axis=0))
    if len(columns) < 32 or np.any(np.diff(columns) != 1):
        raise ValueError("Sclera needs a continuous run of at least 32 columns")
    upper, lower = [], []
    for x in np.linspace(columns[0], columns[-1], 32):
        rows = np.flatnonzero(inside[:, round(x)])
        upper.append([round(float(x), 2), float(rows[0])])
        lower.append([round(float(x), 2), float(rows[-1])])
    return upper + lower[::-1]


def measure(parts_dir, master=None):
    with Image.open(parts_dir / ALL_PARTS[0][0]) as first:
        W, H = first.size
    total_px = W * H
    errors = []
    loaded = {}
    stats = {}

    for fname, key, z, in_neutral in ALL_PARTS:
        p = parts_dir / fname
        if not p.is_file():
            errors.append(f"Missing part: {fname}")
            continue
        with Image.open(p) as im:
            if im.mode != "RGBA" or im.size != (W, H):
                errors.append(f"{fname}: expected RGBA at {W}x{H}, got {im.mode} at {im.size}")
                continue
            arr = np.asarray(im, dtype=np.uint8)
        loaded[key] = arr

        alpha = arr[:, :, 3]
        nz = alpha > 0
        count = int(nz.sum())
        frac = count / total_px

        # Sanity thresholds: catch missing/empty or failed-transparency full-frame layers
        min_px = 12 if key.startswith("eye_hl_") else 45
        if count < min_px:
            errors.append(f"{fname}: non-transparent area too small ({count} px)")
            continue
        if frac > 0.72:
            errors.append(f"{fname}: covers {frac*100:.1f}% of canvas (transparency failure?)")
            continue

        ys, xs = np.where(nz)
        x0, y0, x1, y1 = int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())
        bw, bh = x1 - x0 + 1, y1 - y0 + 1
        weights = alpha[ys, xs].astype(np.float64)
        cx = float((xs * weights).sum() / weights.sum())
        cy = float((ys * weights).sum() / weights.sum())

        stats[key] = {
            "file": f"assets/parts/{fname}",
            "z_index": z,
            "neutral_visible": in_neutral,
            "bbox": {"x": x0, "y": y0, "w": bw, "h": bh},
            "centroid": {"cx": round(cx, 2), "cy": round(cy, 2)},
            "non_transparent_px": count,
            "coverage_pct": round(frac * 100.0, 3),
        }
    if errors:
        raise ValueError("\n".join(errors))

    face_b = stats["face_base"]["bbox"]
    body_b = stats["body_outfit"]["bbox"]
    head_pivot = {
        "px": round(stats["face_base"]["centroid"]["cx"], 2),
        "py": round(face_b["y"] + face_b["h"] * 0.94, 2),  # chin-neck boundary
    }

    for key, info in stats.items():
        b = info["bbox"]
        c = info["centroid"]
        if key == "earring_left":
            # Earring attachment point relative to the stud.
            top_slice = loaded[key][b["y"] : min(H, b["y"] + 10), :, 3]
            tys, txs = np.where(top_slice > 120)
            px = float(txs.mean()) if len(txs) else b["x"] + b["w"] * 0.5
            py = float(b["y"] + tys.mean()) if len(tys) else float(b["y"] + 4.5)
            info["pivot"] = {"px": round(px, 2), "py": round(py, 2)}
        elif key in ("hair_side_L", "hair_side_R"):
            # Top-center of hanging hair lock
            top_slice = loaded[key][b["y"] : min(H, b["y"] + 16), :, 3]
            _, txs = np.where(top_slice > 0)
            px = float(txs.mean()) if len(txs) else b["x"] + b["w"] * 0.5
            info["pivot"] = {"px": round(px, 2), "py": round(float(b["y"]), 2)}
        elif key in ("eye_iris_L", "eye_hl_L"):
            sc = stats["eye_sclera_L"]["centroid"]
            info["pivot"] = {"px": sc["cx"], "py": sc["cy"]}
        elif key in ("eye_iris_R", "eye_hl_R"):
            sc = stats["eye_sclera_R"]["centroid"]
            info["pivot"] = {"px": sc["cx"], "py": sc["cy"]}
        elif key == "arm_L":
            # Viewer-right sheer sleeve shoulder joint (measured numerically from arm_L bbox & body shoulder height)
            shoulder_y = round(body_b["y"] + body_b["h"] * 0.43, 2)
            info["pivot"] = {"px": round(b["x"] + b["w"] * 0.36, 2), "py": shoulder_y}
        elif key == "arm_R":
            # Viewer-left bare arm shoulder joint (measured numerically at shoulder ball above cuff!)
            shoulder_y = round(body_b["y"] + body_b["h"] * 0.46, 2)
            info["pivot"] = {"px": round(b["x"] + b["w"] * 0.44, 2), "py": shoulder_y}
        elif key in ("face_base", "hair_front", "hair_back"):
            info["pivot"] = dict(head_pivot)
        elif key == "body_outfit":
            info["pivot"] = {"px": round(b["x"] + b["w"] * 0.5, 2), "py": round(float(b["y"] + b["h"]), 2)}
        else:
            info["pivot"] = {"px": c["cx"], "py": c["cy"]}

    sclera_contours = {side: contour(loaded[f"eye_sclera_{side}"][:, :, 3]) for side in "LR"}
    meta = {
        "canvas": {"width": W, "height": H},
        "head_pivot": head_pivot,
        "landmarks": {
            "eye_L": stats["eye_sclera_L"]["centroid"],
            "eye_R": stats["eye_sclera_R"]["centroid"],
            "mouth": stats["mouth_closed"]["centroid"],
            "brow_L": stats["brow_L"]["centroid"],
            "brow_R": stats["brow_R"]["centroid"],
            "earring_L": stats["earring_left"]["pivot"],
        },
        "sclera_contours": sclera_contours,
        "parts": stats,
    }
    if master is None:
        return meta

    with Image.open(master) as image:
        if image.size != (W, H):
            raise ValueError("Reference canvas size differs from the layers")
        master_rgb = np.asarray(image.convert("RGB"), dtype=np.float32)
    comp = np.zeros((H, W, 4), dtype=np.uint8)
    for fname, key, z, in_neutral in ALL_PARTS:
        if not in_neutral:
            continue
        layer = loaded[key]
        if key in ("eye_iris_L", "eye_hl_L"):
            layer = layer.copy()
            scl_a = loaded["eye_sclera_L"][:, :, 3].astype(np.float32) / 255.0
            layer[:, :, 3] = np.clip(layer[:, :, 3].astype(np.float32) * scl_a, 0, 255).astype(np.uint8)
        elif key in ("eye_iris_R", "eye_hl_R"):
            layer = layer.copy()
            scl_a = loaded["eye_sclera_R"][:, :, 3].astype(np.float32) / 255.0
            layer[:, :, 3] = np.clip(layer[:, :, 3].astype(np.float32) * scl_a, 0, 255).astype(np.uint8)
        comp = alpha_over(comp, layer)

    comp_fg = comp[:, :, 3] > 200
    comp_rgb = comp[:, :, :3].astype(np.float32)
    face_mask = loaded["face_base"][:, :, 3] > 200

    fg_mae = float(np.abs(comp_rgb[comp_fg] - master_rgb[comp_fg]).mean())
    fg_ssim = compute_ssim(comp_rgb, master_rgb, comp_fg)
    face_mae = float(np.abs(comp_rgb[face_mask] - master_rgb[face_mask]).mean())
    face_ssim = compute_ssim(comp_rgb, master_rgb, face_mask)

    meta["validation"] = {
        "fg_ssim": round(fg_ssim, 4), "fg_mae": round(fg_mae, 2),
        "face_ssim": round(face_ssim, 4), "face_mae": round(face_mae, 2),
    }
    return meta


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parts", type=Path, default=ASSETS / "parts")
    parser.add_argument("--master", type=Path, help="Optional neutral reference for SSIM and MAE")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--output", type=Path, help="Create a new parts_meta.json")
    group.add_argument("--check", type=Path, help="Compare with this metadata file")
    args = parser.parse_args()
    try:
        metadata = measure(args.parts, args.master)
        if args.output:
            with args.output.open("x", encoding="utf-8") as stream:
                json.dump(metadata, stream, indent=2, allow_nan=False)
                stream.write("\n")
        else:
            expected = args.check or ASSETS / "parts_meta.json"
            if metadata != json.loads(expected.read_text(encoding="utf-8")):
                parser.error(f"Layer metadata differs from {expected}")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print("27 layers verified, 64 contour points per eye")


if __name__ == "__main__":
    main()
