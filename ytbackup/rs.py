"""Reed-Solomon codec over GF(256) (polynomial 0x11D, first root alpha^0).

Codewords are 255 bytes: k data bytes followed by `parity` bytes. A codeword
with e byte errors and f erasures is repaired while 2e + f <= parity. All
functions work on whole batches of codewords at once, which is what makes them
usable from NumPy.
"""

from __future__ import annotations

import numpy as np

N = 255

EXP = np.zeros(512, np.uint8)
LOG = np.zeros(256, np.int64)
_x = 1
for _i in range(255):
    EXP[_i] = _x
    LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
EXP[255:510] = EXP[:255]
EXP[510:] = EXP[:2]

MUL = np.zeros((256, 256), np.uint8)
MUL[1:, 1:] = EXP[LOG[1:, None] + LOG[None, 1:]]
INV = np.zeros(256, np.uint8)
INV[1:] = EXP[255 - LOG[1:]]


def _lookup_tables(matrix: np.ndarray) -> np.ndarray:
    """tables[i][v] = v * matrix[i] with each row viewed as 64-bit words."""
    rows, cols = matrix.shape
    padded = np.zeros((rows, -(-cols // 8) * 8), np.uint8)
    padded[:, :cols] = matrix
    return MUL[:, padded].transpose(1, 0, 2).copy().view(np.uint64)


def _apply(tables: np.ndarray, data: np.ndarray, cols: int) -> np.ndarray:
    acc = np.zeros((data.shape[0], tables.shape[2]), np.uint64)
    for i in range(tables.shape[0]):
        acc ^= tables[i][data[:, i]]
    return acc.view(np.uint8)[:, :cols]


class RsCodec:
    def __init__(self, parity: int) -> None:
        self.parity = parity
        self.data = N - parity
        gen = np.array([1], np.uint8)  # highest degree first
        for i in range(parity):
            nxt = np.zeros(gen.size + 1, np.uint8)
            nxt[:-1] = gen
            nxt[1:] ^= MUL[EXP[i], gen]
            gen = nxt
        # row i = remainder of x^(254-i) modulo the generator
        rows = np.zeros((self.data, parity), np.uint8)
        reg = gen[1:].copy()
        rows[self.data - 1] = reg
        for i in range(self.data - 2, -1, -1):
            top = reg[0]
            reg = np.append(reg[1:], np.uint8(0)) ^ MUL[top, gen[1:]]
            rows[i] = reg
        self._enc = _lookup_tables(rows)
        powers = (np.arange(parity)[:, None] * (parity - 1 - np.arange(parity))[None, :]) % 255
        self._syn = _lookup_tables(EXP[powers].T)

    def remainder(self, data: np.ndarray) -> np.ndarray:
        """Parity bytes for (batch, k) data bytes."""
        return _apply(self._enc, data, self.parity)

    def decode(self, cw: np.ndarray, erased: np.ndarray | None = None) -> np.ndarray:
        """Repairs the (batch, 255) codewords in place.

        `erased` marks bytes known to be unreliable. Returns the number of
        changed bytes per codeword, -1 = beyond repair (left untouched).
        """
        result = np.zeros(cw.shape[0], np.int64)
        rem = self.remainder(cw[:, : self.data]) ^ cw[:, self.data:]
        dirty = np.flatnonzero(rem.any(axis=1))
        for start in range(0, dirty.size, 512):
            idx = dirty[start:start + 512]
            era = erased[idx] if erased is not None else np.zeros((idx.size, N), bool)
            fixed, changed = self._repair(cw[idx], rem[idx], era)
            good = changed >= 0
            cw[idx[good]] = fixed[good]
            result[idx] = changed
        return result

    def _repair(self, cw: np.ndarray, rem: np.ndarray, era: np.ndarray):
        np_ = self.parity
        n = cw.shape[0]
        syn = _apply(self._syn, rem, np_)
        n_era = era.sum(axis=1).astype(np.int64)
        ok = n_era <= np_

        # Berlekamp-Massey seeded with the erasure locator
        lam = np.zeros((n, np_ + 1), np.uint8)
        lam[:, 0] = 1
        for pos in np.flatnonzero(era.any(axis=0)):
            rows = np.flatnonzero(era[:, pos] & ok)
            old = lam[rows]
            old[:, 1:] ^= MUL[EXP[254 - pos]][old[:, :-1]]
            lam[rows] = old
        b = lam.copy()
        el = n_era.copy()
        for r in range(1, np_ + 1):
            active = ok & (r > n_era)
            if not active.any():
                continue
            d = np.bitwise_xor.reduce(MUL[lam[:, :r], syn[:, r - 1::-1]], axis=1)
            shifted = np.zeros_like(b)
            shifted[:, 1:] = b[:, :-1]
            b = np.where(active[:, None], shifted, b)
            step = active & (d != 0)
            if not step.any():
                continue
            t = lam ^ MUL[d[:, None], b]
            grow = step & (2 * el <= r + n_era - 1)
            b = np.where(grow[:, None], MUL[INV[d][:, None], lam], b)
            el = np.where(grow, r + n_era - el, el)
            lam = np.where(step[:, None], t, lam)

        degree = np_ - np.argmax(lam[:, ::-1] != 0, axis=1)
        ok &= degree > 0

        omega = np.zeros((n, np_), np.uint8)
        for j in range(np_):
            omega[:, j:] ^= MUL[lam[:, j:j + 1], syn[:, : np_ - j]]

        # Chien search + Forney, all 255 positions at once
        inv_log = (255 - (254 - np.arange(N))) % 255  # log of X^-1
        value = np.zeros((n, N), np.uint8)
        num = np.zeros((n, N), np.uint8)
        den = np.zeros((n, N), np.uint8)
        for j in range(np_ + 1):
            powers = EXP[(j * inv_log) % 255][None, :]
            value ^= MUL[lam[:, j:j + 1], powers]
            if j < np_:
                num ^= MUL[omega[:, j:j + 1], powers]
            if j & 1:
                den ^= MUL[lam[:, j:j + 1], EXP[((j - 1) * inv_log) % 255][None, :]]
        roots = value == 0
        ok &= roots.sum(axis=1) == degree
        ok &= ~(roots & (den == 0)).any(axis=1)
        locator = EXP[254 - np.arange(N)][None, :]
        magnitude = np.where(roots, MUL[locator, MUL[num, INV[den]]], 0).astype(np.uint8)
        fixed = cw ^ magnitude
        ok &= (self.remainder(fixed[:, : self.data]) == fixed[:, self.data:]).all(axis=1)
        return fixed, np.where(ok, (magnitude != 0).sum(axis=1), -1)
