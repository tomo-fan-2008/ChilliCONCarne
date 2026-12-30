#!/usr/bin/env python3
"""
albumart.py - Convert images to/from Rock Band .png_xbox format.

Extracted and translated from Onyx's GUI.hs album cover import/export logic
(swapImage / readRBImageMaybe), implementing the Rock Band .png_xbox texture
header + DXT1/DXT5 encoding/decoding with Xbox 360 16-bit endian byte-swapping.
"""

import argparse
import os
import struct
import sys

try:
    from PIL import Image
except ImportError:
    print("Error: Pillow is required. Install it with: pip install Pillow", file=sys.stderr)
    sys.exit(1)


# ---------------------------------------------------------------------------
# DXT1 / DXT5 Block Compression & Decompression (Pure Python fallback/impl)
# ---------------------------------------------------------------------------

def _rgb565_to_rgb888(c):
    r = (c >> 11) & 0x1F
    g = (c >> 5) & 0x3F
    b = c & 0x1F
    return (
        (r << 3) | (r >> 2),
        (g << 2) | (g >> 4),
        (b << 3) | (b >> 2),
    )


def _rgb888_to_rgb565(r, g, b):
    return ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)


def _swap16_bytes(data: bytes) -> bytes:
    """Swap every pair of bytes (Xbox 360 16-bit big-endian <-> little-endian)."""
    arr = bytearray(data)
    arr[0::2], arr[1::2] = arr[1::2], arr[0::2]
    return bytes(arr)


def decode_dxt1_block(block: bytes):
    c0, c1, indices = struct.unpack_from("<HHI", block, 0)
    r0, g0, b0 = _rgb565_to_rgb888(c0)
    r1, g1, b1 = _rgb565_to_rgb888(c1)

    if c0 > c1:
        colors = [
            (r0, g0, b0, 255),
            (r1, g1, b1, 255),
            ((2 * r0 + r1) // 3, (2 * g0 + g1) // 3, (2 * b0 + b1) // 3, 255),
            ((r0 + 2 * r1) // 3, (g0 + 2 * g1) // 3, (b0 + 2 * b1) // 3, 255),
        ]
    else:
        colors = [
            (r0, g0, b0, 255),
            (r1, g1, b1, 255),
            ((r0 + r1) // 2, (g0 + g1) // 2, (b0 + b1) // 2, 255),
            (0, 0, 0, 0),
        ]

    pixels = []
    for i in range(16):
        idx = (indices >> (2 * i)) & 0x3
        pixels.append(colors[idx])
    return pixels


def decode_dxt5_block(block: bytes):
    a0, a1 = block[0], block[1]
    a_bits = int.from_bytes(block[2:8], "little")

    if a0 > a1:
        alphas = [
            a0,
            a1,
            (6 * a0 + 1 * a1) // 7,
            (5 * a0 + 2 * a1) // 7,
            (4 * a0 + 3 * a1) // 7,
            (3 * a0 + 4 * a1) // 7,
            (2 * a0 + 5 * a1) // 7,
            (1 * a0 + 6 * a1) // 7,
        ]
    else:
        alphas = [
            a0,
            a1,
            (4 * a0 + 1 * a1) // 5,
            (3 * a0 + 2 * a1) // 5,
            (2 * a0 + 3 * a1) // 5,
            (1 * a0 + 4 * a1) // 5,
            0,
            255,
        ]

    rgb_pixels = decode_dxt1_block(block[8:16])
    pixels = []
    for i in range(16):
        a_idx = (a_bits >> (3 * i)) & 0x7
        r, g, b, _ = rgb_pixels[i]
        pixels.append((r, g, b, alphas[a_idx]))
    return pixels


def encode_dxt1_block(pixels) -> bytes:
    """Simple bounding-box DXT1 block encoder for 16 (R, G, B, A) pixels."""
    min_r = min_g = min_b = 255
    max_r = max_g = max_b = 0
    for r, g, b, _ in pixels:
        if r < min_r: min_r = r
        if g < min_g: min_g = g
        if b < min_b: min_b = b
        if r > max_r: max_r = r
        if g > max_g: max_g = g
        if b > max_b: max_b = b

    c0 = _rgb888_to_rgb565(max_r, max_g, max_b)
    c1 = _rgb888_to_rgb565(min_r, min_g, min_b)
    if c0 < c1:
        c0, c1 = c1, c0

    r0, g0, b0 = _rgb565_to_rgb888(c0)
    r1, g1, b1 = _rgb565_to_rgb888(c1)

    palette = [
        (r0, g0, b0),
        (r1, g1, b1),
        ((2 * r0 + r1) // 3, (2 * g0 + g1) // 3, (2 * b0 + b1) // 3),
        ((r0 + 2 * r1) // 3, (g0 + 2 * g1) // 3, (b0 + 2 * b1) // 3),
    ]

    indices = 0
    for i, (r, g, b, _) in enumerate(pixels):
        best_idx = 0
        best_dist = 1 << 30
        for idx, (pr, pg, pb) in enumerate(palette):
            dr, dg, db = r - pr, g - pg, b - pb
            dist = dr * dr + dg * dg + db * db
            if dist < best_dist:
                best_dist = dist
                best_idx = idx
        indices |= (best_idx << (2 * i))

    return struct.pack("<HHI", c0, c1, indices)


def encode_dxt5_block(pixels) -> bytes:
    """Simple DXT5 block encoder for 16 (R, G, B, A) pixels."""
    alphas_in = [p[3] for p in pixels]
    a0 = max(alphas_in)
    a1 = min(alphas_in)

    if a0 > a1:
        palette = [
            a0,
            a1,
            (6 * a0 + 1 * a1) // 7,
            (5 * a0 + 2 * a1) // 7,
            (4 * a0 + 3 * a1) // 7,
            (3 * a0 + 4 * a1) // 7,
            (2 * a0 + 5 * a1) // 7,
            (1 * a0 + 6 * a1) // 7,
        ]
    else:
        palette = [a0, a1, a0, a0, a0, a0, 0, 255]

    a_bits = 0
    for i, a in enumerate(alphas_in):
        best_idx = 0
        best_dist = 1 << 30
        for idx, pa in enumerate(palette):
            dist = abs(a - pa)
            if dist < best_dist:
                best_dist = dist
                best_idx = idx
        a_bits |= (best_idx << (3 * i))

    color_block = encode_dxt1_block(pixels)
    return bytes([a0, a1]) + a_bits.to_bytes(6, "little") + color_block


# ---------------------------------------------------------------------------
# Rock Band .png_xbox Header Constants
# ---------------------------------------------------------------------------

# Standard 32-byte Harmonix/Rock Band .png_xbox header:
#   uint8  version = 1
#   uint8  bpp = 4 (DXT1) or 8 (DXT5)
#   uint32 encoding = 8 (DXT1) or 24 (DXT5)
#   uint8  mipmaps = 0
#   uint16 width
#   uint16 height
#   uint16 bytes_per_line (width * bpp // 8)
#   19 bytes padding (zeros)
HEADER_SIZE = 32
ENC_DXT1 = 8
ENC_DXT5 = 24


def decode_png_xbox(input_path: str, output_path: str) -> None:
    """Decode a Rock Band .png_xbox file to a regular image."""
    with open(input_path, "rb") as f:
        data = f.read()

    if len(data) < HEADER_SIZE:
        raise ValueError(f"File too small to be a valid .png_xbox: {len(data)} bytes")

    version, bpp, encoding, mipmaps, width, height, bpl = struct.unpack_from("<BBIBHHH", data, 0)
    if version != 1 or width == 0 or height == 0:
        raise ValueError(f"Unsupported or invalid .png_xbox header (version={version}, {width}x{height})")

    pixel_data = _swap16_bytes(data[HEADER_SIZE:])

    if encoding == ENC_DXT1 or bpp == 4:
        block_size = 8
        decode_fn = decode_dxt1_block
    elif encoding == ENC_DXT5 or bpp == 8:
        block_size = 16
        decode_fn = decode_dxt5_block
    else:
        raise ValueError(f"Unsupported .png_xbox encoding={encoding}, bpp={bpp}")

    bw = max(1, (width + 3) // 4)
    bh = max(1, (height + 3) // 4)
    expected = bw * bh * block_size
    if len(pixel_data) < expected:
        raise ValueError(f"Truncated pixel data: got {len(pixel_data)} bytes, expected at least {expected}")

    img = Image.new("RGBA", (width, height))
    out_pixels = img.load()

    offset = 0
    for by in range(bh):
        for bx in range(bw):
            block = pixel_data[offset:offset + block_size]
            offset += block_size
            block_pixels = decode_fn(block)
            for py in range(4):
                y = by * 4 + py
                if y >= height:
                    continue
                for px in range(4):
                    x = bx * 4 + px
                    if x >= width:
                        continue
                    out_pixels[x, y] = block_pixels[py * 4 + px]

    img.save(output_path)


def encode_png_xbox(input_path: str, output_path: str, use_dxt5: bool = False) -> None:
    """Encode a regular image or DDS file to Rock Band .png_xbox format."""
    if input_path.lower().endswith(".dds"):
        with open(input_path, "rb") as f:
            dds = f.read()
        if len(dds) < 128 or dds[:4] != b"DDS ":
            raise ValueError("Invalid DDS file")
        height, width = struct.unpack_from("<II", dds, 12)
        fourcc = dds[84:88]
        raw_dxt = dds[128:]
        if fourcc == b"DXT1":
            bpp, encoding = 4, ENC_DXT1
        elif fourcc == b"DXT5":
            bpp, encoding = 8, ENC_DXT5
        else:
            raise ValueError(f"Unsupported DDS FourCC: {fourcc!r} (expected DXT1 or DXT5)")
        bw = max(1, (width + 3) // 4)
        bh = max(1, (height + 3) // 4)
        block_size = 8 if encoding == ENC_DXT1 else 16
        swapped = _swap16_bytes(raw_dxt[:bw * bh * block_size])
    else:
        img = Image.open(input_path).convert("RGBA")
        width, height = img.size
        pixels = img.load()

        if use_dxt5:
            bpp, encoding = 8, ENC_DXT5
            encode_fn = encode_dxt5_block
        else:
            bpp, encoding = 4, ENC_DXT1
            encode_fn = encode_dxt1_block

        bw = max(1, (width + 3) // 4)
        bh = max(1, (height + 3) // 4)
        chunks = []
        for by in range(bh):
            for bx in range(bw):
                block_px = []
                for py in range(4):
                    y = min(by * 4 + py, height - 1)
                    for px in range(4):
                        x = min(bx * 4 + px, width - 1)
                        block_px.append(pixels[x, y])
                chunks.append(encode_fn(block_px))
        swapped = _swap16_bytes(b"".join(chunks))

    bpl = (width * bpp) // 8
    header = struct.pack("<BBIBHHH19x", 1, bpp, encoding, 0, width, height, bpl)

    with open(output_path, "wb") as f:
        f.write(header)
        f.write(swapped)


def main():
    parser = argparse.ArgumentParser(
        prog="albumart.py",
        description="Convert images to/from Rock Band .png_xbox format.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    enc_parser = subparsers.add_parser(
        "encode",
        help="Encode a regular image or DDS to .png_xbox.",
    )
    enc_parser.add_argument("input", help="Input image or DDS file.")
    enc_parser.add_argument("output", help="Output .png_xbox file.")
    enc_parser.add_argument(
        "--dxt5",
        action="store_true",
        help="Use DXT5 compression (alpha support) instead of DXT1.",
    )

    dec_parser = subparsers.add_parser(
        "decode",
        help="Decode a .png_xbox file to a regular image.",
    )
    dec_parser.add_argument("input", help="Input .png_xbox file.")
    dec_parser.add_argument("output", help="Output image file (e.g. .png, .jpg).")

    args = parser.parse_args()

    if args.command == "encode":
        encode_png_xbox(args.input, args.output, use_dxt5=args.dxt5)
        print(f"Encoded {args.input} -> {args.output}")
    elif args.command == "decode":
        decode_png_xbox(args.input, args.output)
        print(f"Decoded {args.input} -> {args.output}")


if __name__ == "__main__":
    main()