"""Small offline QR encoder for launcher-owned LAN links (QR Model 2, ECC-L)."""

from __future__ import annotations

from html import escape
from pathlib import Path


_DATA_CODEWORDS_L = (0, 19, 34, 55, 80, 108)
_ECC_CODEWORDS_L = (0, 7, 10, 15, 20, 26)


def _append_bits(target: list[int], value: int, count: int) -> None:
    target.extend((value >> shift) & 1 for shift in range(count - 1, -1, -1))


def _multiply(x: int, y: int) -> int:
    result = 0
    while y:
        if y & 1:
            result ^= x
        y >>= 1
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    return result


def _remainder(data: list[int], degree: int) -> list[int]:
    generator = [1]
    root = 1
    for _ in range(degree):
        next_poly = [0] * (len(generator) + 1)
        for index, coefficient in enumerate(generator):
            next_poly[index] ^= coefficient
            next_poly[index + 1] ^= _multiply(coefficient, root)
        generator = next_poly
        root = _multiply(root, 2)
    result = [0] * degree
    for value in data:
        factor = value ^ result[0]
        result = result[1:] + [0]
        for index in range(degree):
            result[index] ^= _multiply(generator[index + 1], factor)
    return result


def _format_bits(mask: int) -> int:
    # QR format error-correction bits: L = 01, followed by the mask number.
    value = (0b01 << 3) | mask
    remainder = value << 10
    for bit in range(14, 9, -1):
        if (remainder >> bit) & 1:
            remainder ^= 0x537 << (bit - 10)
    return ((value << 10) | remainder) ^ 0x5412


def encode_qr(text: str) -> list[list[bool]]:
    raw = text.encode("utf-8")
    version = next((v for v in range(1, 6)
                    if 4 + 8 + len(raw) * 8 <= _DATA_CODEWORDS_L[v] * 8), None)
    if version is None:
        raise ValueError("LAN URL is too long for the offline QR encoder")

    capacity = _DATA_CODEWORDS_L[version] * 8
    bits: list[int] = []
    _append_bits(bits, 0b0100, 4)  # byte mode
    _append_bits(bits, len(raw), 8)  # versions 1–5 use an 8-bit count
    for byte in raw:
        _append_bits(bits, byte, 8)
    bits.extend([0] * min(4, capacity - len(bits)))
    bits.extend([0] * ((-len(bits)) % 8))
    data = [sum(bits[i + j] << (7 - j) for j in range(8))
            for i in range(0, len(bits), 8)]
    pad = (0xEC, 0x11)
    while len(data) < _DATA_CODEWORDS_L[version]:
        data.append(pad[(len(data) - (len(bits) // 8)) % 2])
    codewords = data + _remainder(data, _ECC_CODEWORDS_L[version])
    stream = [((byte >> shift) & 1) for byte in codewords
              for shift in range(7, -1, -1)]

    size = version * 4 + 17
    matrix: list[list[bool | None]] = [[None] * size for _ in range(size)]

    def function(row: int, col: int, dark: bool) -> None:
        if 0 <= row < size and 0 <= col < size:
            matrix[row][col] = dark

    def finder(top: int, left: int) -> None:
        for dy in range(-1, 8):
            for dx in range(-1, 8):
                row, col = top + dy, left + dx
                if not (0 <= row < size and 0 <= col < size):
                    continue
                dark = (0 <= dy <= 6 and 0 <= dx <= 6 and
                        (dy in (0, 6) or dx in (0, 6) or
                         (2 <= dy <= 4 and 2 <= dx <= 4)))
                function(row, col, dark)

    finder(0, 0)
    finder(0, size - 7)
    finder(size - 7, 0)

    for index in range(8, size - 8):
        value = index % 2 == 0
        function(6, index, value)
        function(index, 6, value)

    alignment = {
        1: (), 2: (6, 18), 3: (6, 22), 4: (6, 26), 5: (6, 30),
    }[version]
    for row in alignment:
        for col in alignment:
            if matrix[row][col] is not None:
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    function(row + dy, col + dx,
                             max(abs(dy), abs(dx)) != 1)

    format_value = _format_bits(0)
    for index in range(6):
        function(index, 8, bool((format_value >> index) & 1))
    function(7, 8, bool((format_value >> 6) & 1))
    function(8, 8, bool((format_value >> 7) & 1))
    function(8, 7, bool((format_value >> 8) & 1))
    for index in range(9, 15):
        function(8, 14 - index, bool((format_value >> index) & 1))
    for index in range(8):
        function(8, size - 1 - index, bool((format_value >> index) & 1))
    for index in range(8, 15):
        function(size - 15 + index, 8, bool((format_value >> index) & 1))
    function(size - 8, 8, True)

    bit_index = 0
    upward = True
    right = size - 1
    while right >= 1:
        if right == 6:
            right -= 1
        for offset in range(size):
            row = size - 1 - offset if upward else offset
            for delta in range(2):
                col = right - delta
                if matrix[row][col] is not None:
                    continue
                value = bool(stream[bit_index]) if bit_index < len(stream) else False
                bit_index += 1
                if (row + col) % 2 == 0:  # mask 0
                    value = not value
                matrix[row][col] = value
        upward = not upward
        right -= 2

    if bit_index < len(stream):
        raise RuntimeError("QR placement did not consume all codeword bits")
    return [[bool(value) for value in row] for row in matrix]


def write_qr_svg(text: str, path: Path) -> None:
    matrix = encode_qr(text)
    quiet = 4
    size = len(matrix)
    commands = [f"M{col + quiet} {row + quiet}h1v1h-1z"
                for row, values in enumerate(matrix)
                for col, dark in enumerate(values) if dark]
    extent = size + quiet * 2
    content = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {extent} {extent}" '
               f'role="img" aria-label="LAN URL QR code"><title>{escape(text)}</title>'
               f'<rect width="100%" height="100%" fill="#fff"/>'
               f'<path d="{" ".join(commands)}" fill="#000"/></svg>\n')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def terminal_qr(text: str) -> str:
    matrix = encode_qr(text)
    quiet = 2
    rows = [[False] * quiet + row + [False] * quiet for row in matrix]
    blank = [False] * len(rows[0])
    rows = [blank[:] for _ in range(quiet)] + rows + [blank[:] for _ in range(quiet)]
    return "\n".join("".join("██" if cell else "  " for cell in row) for row in rows)
