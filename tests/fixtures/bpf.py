"""A classic-BPF evaluator for the seccomp programs the tests check: the repository
job sandbox's and the extractor children's."""

from __future__ import annotations

import struct


def run_bpf(program: bytes, arch: int, nr: int, arg0: int = 0) -> int:
    """The answer of the seccomp program for one (arch, syscall nr, first argument):
    the five instructions the programs use, load word, jeq, jge, jset and ret."""
    ins = [struct.unpack("=HBBI", program[i : i + 8]) for i in range(0, len(program), 8)]
    data = {0: nr, 4: arch, 16: arg0}
    acc, pc = 0, 0
    while True:
        code, jt, jf, k = ins[pc]
        if code == 0x20:
            acc = data[k]
        elif code in (0x15, 0x35, 0x45):
            hit = {0x15: acc == k, 0x35: acc >= k, 0x45: bool(acc & k)}[code]
            pc += jt if hit else jf
        elif code == 0x06:
            return k
        else:
            raise AssertionError(f"unexpected BPF opcode {code:#x}")
        pc += 1
