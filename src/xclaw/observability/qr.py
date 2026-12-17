"""QR Model 2 byte-mode encoding at error correction level M."""

import base64
import struct
import zlib

# ISO/IEC 18004 block parameters, indexed by version minus one.
_TOTAL_CODEWORDS = (26, 44, 70, 100, 134, 172, 196, 242, 292, 346)
_ECC_CODEWORDS = (10, 16, 26, 18, 24, 16, 18, 22, 22, 26)
_BLOCK_COUNTS = (1, 1, 1, 2, 2, 4, 4, 4, 5, 5)
_ALIGNMENT = (
    (),
    (6, 18),
    (6, 22),
    (6, 26),
    (6, 30),
    (6, 34),
    (6, 22, 38),
    (6, 24, 42),
    (6, 26, 46),
    (6, 28, 50),
)


def _multiply(a: int, b: int) -> int:
    """Multiply in GF(256) with the QR primitive polynomial."""
    product = 0
    while b:
        if b & 1:
            product ^= a
        a <<= 1
        if a & 0x100:
            a ^= 0x11D
        b >>= 1
    return product


def _generator(degree: int) -> list[int]:
    coefficients = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for i in range(degree):
            coefficients[i] = _multiply(coefficients[i], root)
            if i + 1 < degree:
                coefficients[i] ^= coefficients[i + 1]
        root = _multiply(root, 2)
    return coefficients


def _reed_solomon(block: bytes, generator: list[int]) -> bytes:
    remainder = [0] * len(generator)
    for value in block:
        factor = value ^ remainder[0]
        remainder = [
            shifted ^ _multiply(coefficient, factor)
            for shifted, coefficient in zip(remainder[1:] + [0], generator, strict=True)
        ]
    return bytes(remainder)


def _interleave(data: bytes, blocks: int, ecc: int) -> bytes:
    short, long_count = divmod(len(data), blocks)
    data_blocks = []
    parity_blocks = []
    generator = _generator(ecc)
    offset = 0
    for index in range(blocks):
        length = short + (index >= blocks - long_count)
        block = data[offset : offset + length]
        offset += length
        data_blocks.append(block)
        parity_blocks.append(_reed_solomon(block, generator))
    interleaved = bytearray()
    for index in range(short + bool(long_count)):
        interleaved.extend(block[index] for block in data_blocks if index < len(block))
    for column in zip(*parity_blocks, strict=True):
        interleaved.extend(column)
    return bytes(interleaved)


def _encode_data(payload: bytes) -> tuple[int, bytes]:
    for version, (total, ecc, blocks) in enumerate(
        zip(_TOTAL_CODEWORDS, _ECC_CODEWORDS, _BLOCK_COUNTS, strict=True),
        start=1,
    ):
        capacity = total - ecc * blocks
        count_bits = 8 if version < 10 else 16
        # ECI assignment 26 declares UTF-8. At the 213-byte limit, the
        # unmarked byte segment can still carry the UTF-8 bytes.
        eci = not payload.isascii() and len(payload) < 213
        header_bits = 4 + count_bits + (12 if eci else 0)
        if header_bits + len(payload) * 8 <= capacity * 8:
            break
    else:
        raise ValueError("QR text exceeds 213 UTF-8 bytes")

    bits = "011100011010" if eci else ""
    bits += f"0100{len(payload):0{count_bits}b}"
    bits += "".join(f"{byte:08b}" for byte in payload)
    bits += "0" * min(4, capacity * 8 - len(bits))
    bits += "0" * (-len(bits) % 8)
    data = bytearray(int(bits[i : i + 8], 2) for i in range(0, len(bits), 8))
    data.extend((0xEC, 0x11)[i % 2] for i in range(capacity - len(data)))
    return version, _interleave(bytes(data), blocks, ecc)


def _bch(value: int, degree: int, polynomial: int) -> int:
    remainder = value
    for _ in range(degree):
        remainder = (remainder << 1) ^ ((remainder >> (degree - 1)) * polynomial)
    return (value << degree) | remainder


def _format_positions(size: int) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    # Both copies are listed from the least significant bit to the most significant.
    first = (
        [(8, y) for y in range(6)] + [(8, 7), (8, 8), (7, 8)] + [(x, 8) for x in range(5, -1, -1)]
    )
    second = [(size - 1 - i, 8) for i in range(8)] + [(8, y) for y in range(size - 7, size)]
    return first, second


def _function_patterns(version: int) -> list[list[bool | None]]:
    size = version * 4 + 17
    matrix: list[list[bool | None]] = [[None] * size for _ in range(size)]
    for i in range(size):
        matrix[6][i] = matrix[i][6] = i % 2 == 0
    corners = {(3, 3), (size - 4, 3), (3, size - 4)}
    for center_x, center_y in corners:
        for y in range(max(0, center_y - 4), min(size, center_y + 5)):
            for x in range(max(0, center_x - 4), min(size, center_x + 5)):
                distance = max(abs(x - center_x), abs(y - center_y))
                matrix[y][x] = distance not in (2, 4)

    centers = _ALIGNMENT[version - 1]
    if centers:
        first, last = centers[0], centers[-1]
        for center_x in centers:
            for center_y in centers:
                if (center_x, center_y) in {(first, first), (first, last), (last, first)}:
                    continue
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        matrix[center_y + dy][center_x + dx] = max(abs(dx), abs(dy)) != 1

    for copy in _format_positions(size):
        for x, y in copy:
            matrix[y][x] = False
    matrix[size - 8][8] = True

    if version >= 7:
        bits = _bch(version, 12, 0x1F25)
        for i in range(18):
            x, y = size - 11 + i % 3, i // 3
            matrix[y][x] = matrix[x][y] = bool((bits >> i) & 1)
    return matrix


def _mask_applies(mask: int, x: int, y: int) -> bool:
    product = x * y
    return (
        (x + y) % 2 == 0,
        y % 2 == 0,
        x % 3 == 0,
        (x + y) % 3 == 0,
        (x // 3 + y // 2) % 2 == 0,
        product % 2 + product % 3 == 0,
        (product % 2 + product % 3) % 2 == 0,
        ((x + y) % 2 + product % 3) % 2 == 0,
    )[mask]


def _line_penalty(line: list[bool] | tuple[bool, ...]) -> int:
    runs = [0]
    color = False
    for module in line:
        if module != color:
            runs.append(0)
            color = module
        runs[-1] += 1
    score = sum(run - 2 for run in runs if run >= 5)

    # The white quiet zone extends the first and last light runs for finder detection.
    if color:
        runs.append(0)
    runs[0] += len(line)
    runs[-1] += len(line)

    for i in range(1, len(runs) - 5, 2):
        unit = runs[i]
        if runs[i : i + 5] == [unit, unit, 3 * unit, unit, unit]:
            left, right = runs[i - 1], runs[i + 5]
            score += 40 * (left >= 4 * unit and right >= unit)
            score += 40 * (right >= 4 * unit and left >= unit)
    return score


def _penalty(matrix: list[list[bool]]) -> int:
    size = len(matrix)
    score = sum(_line_penalty(row) for row in matrix)
    score += sum(_line_penalty(column) for column in zip(*matrix, strict=True))
    for y in range(size - 1):
        for x in range(size - 1):
            if matrix[y][x] == matrix[y][x + 1] == matrix[y + 1][x] == matrix[y + 1][x + 1]:
                score += 3
    area = size * size
    dark = sum(map(sum, matrix))
    score += abs(dark * 20 - area * 10) // area * 10
    return score


def encode_qr_matrix(text: str) -> list[list[bool]]:
    """Return a square matrix of dark modules, excluding the quiet zone."""
    payload = text.encode("utf-8")
    if not payload:
        raise ValueError("QR text must not be empty")
    version, codewords = _encode_data(payload)
    patterns = _function_patterns(version)
    size = len(patterns)
    positions = []
    for right in range(size - 1, 0, -2):
        if right <= 6:
            right -= 1  # Skip the vertical timing pattern.
        upward = (right + 1) & 2 == 0
        for step in range(size):
            y = size - 1 - step if upward else step
            for x in (right, right - 1):
                if patterns[y][x] is None:
                    positions.append((x, y))
    data = [bool(byte & (1 << bit)) for byte in codewords for bit in range(7, -1, -1)]
    data.extend([False] * (len(positions) - len(data)))

    def masked(mask: int) -> list[list[bool]]:
        matrix = [[bool(module) for module in row] for row in patterns]
        for (x, y), bit in zip(positions, data, strict=True):
            matrix[y][x] = bit ^ _mask_applies(mask, x, y)
        format_bits = _bch(mask, 10, 0x537) ^ 0x5412  # The M-level format bits are zero.
        for copy in _format_positions(size):
            for i, (x, y) in enumerate(copy):
                matrix[y][x] = bool((format_bits >> i) & 1)
        return matrix

    return min((masked(mask) for mask in range(8)), key=_penalty)


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def qr_png_data_url(text: str, scale: int = 8, border: int = 4) -> str:
    """Render a grayscale QR PNG with a white quiet zone."""
    if scale < 1 or border < 0:
        raise ValueError("QR scale must be positive and border non-negative")
    matrix = encode_qr_matrix(text)
    size = (len(matrix) + 2 * border) * scale
    quiet = b"\xff" * (border * scale)
    white_row = b"\x00" + b"\xff" * size
    rows = [white_row * (border * scale)]
    for row in matrix:
        pixels = b"".join((b"\x00" if module else b"\xff") * scale for module in row)
        rows.append((b"\x00" + quiet + pixels + quiet) * scale)
    rows.append(rows[0])
    png = b"\x89PNG\r\n\x1a\n"
    png += _chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 0, 0, 0, 0))
    png += _chunk(b"IDAT", zlib.compress(b"".join(rows)))
    png += _chunk(b"IEND", b"")
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")
