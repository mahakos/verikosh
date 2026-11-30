import os
import random
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge, ReadOnly
from apb_vip import ApbMaster, ApbProtocolChecker, ApbTxn
from mtimer_model import (CycleChecker, Coverage, MSIP, CMP_LO, CMP_HI, TIME_LO, TIME_HI, M32)


class Env:
    def __init__(self, dut):
        self.dut = dut
        self.clk = dut.pclk
        self.cov = Coverage()
        self.chk = CycleChecker(dut, dut._log, self.cov)
        self.proto = ApbProtocolChecker(dut, self.clk, dut._log)
        self.apb = ApbMaster(dut, self.clk)
        self.tick_mode = "off"          # off | on | random
        self.tick_p = 0.5

    async def ticker(self):
        while True:
            await RisingEdge(self.clk)
            m = self.tick_mode
            self.dut.tick.value = int(m == "on" or (m == "random" and random.random() < self.tick_p))

    async def reset(self, cycles=3):
        self.dut.presetn.value = 0
        for _ in range(cycles):
            await RisingEdge(self.clk)
        self.dut.presetn.value = 1

    async def wr(self, addr, data, strb=0xF):
        t = await self.apb.xfer(ApbTxn(True, addr, data & M32, strb))
        assert not t.slverr, f"PSLVERR on write to 0x{addr:04x}"

    async def rd(self, addr):
        t = await self.apb.xfer(ApbTxn(False, addr))
        return t.data

    async def wr64(self, lo_addr, value):
        await self.wr(lo_addr, value & M32)
        await self.wr(lo_addr + 4, value >> 32)

    async def rd64(self, lo_addr):
        return (await self.rd(lo_addr + 4)) << 32 | await self.rd(lo_addr)

    async def idle(self, n):
        for _ in range(n):
            await RisingEdge(self.clk)

    async def done(self):
        """End of test: read every register back (the checker compares each read with the model),
        so a difference in internal state can't hide just because the test stopped looking."""
        for a in (MSIP, CMP_LO, CMP_HI, TIME_LO, TIME_HI):
            await self.rd(a)
        await RisingEdge(self.clk)
        assert self.chk.errors == 0, f"{self.chk.errors} cycle mismatches against the model"
        assert self.proto.violations == 0, "APB protocol violations"


async def setup(dut, tick="off"):
    cocotb.start_soon(Clock(dut.pclk, 10, unit="ns").start())
    env = Env(dut)
    dut.tick.value = 0
    cocotb.start_soon(env.chk.run())
    cocotb.start_soon(env.proto.run())
    cocotb.start_soon(env.ticker())
    await env.reset()
    env.tick_mode = tick
    return env


@cocotb.test()
async def reset_values(dut):
    """Registers and interrupt pins hold their reset values, read back before anything else."""
    env = await setup(dut)
    await ReadOnly()
    assert int(dut.mtip.value) == 0 and int(dut.msip.value) == 0
    assert await env.rd(MSIP) == 0
    assert await env.rd64(CMP_LO) == (1 << 64) - 1
    assert await env.rd64(TIME_LO) == 0
    await RisingEdge(env.clk)
    await env.done()


@cocotb.test()
async def time_counts_ticks(dut):
    """MTIME moves by exactly one per TICK, and not at all without TICK."""
    env = await setup(dut)
    await env.idle(20)
    assert await env.rd64(TIME_LO) == 0, "MTIME moved without TICK"
    env.tick_mode = "on"
    await env.idle(37)
    env.tick_mode = "off"
    await env.idle(2)
    t = await env.rd64(TIME_LO)
    assert 36 <= t <= 39, f"MTIME = {t} after 37 tick cycles"
    await RisingEdge(env.clk)
    await env.done()


@cocotb.test()
async def carry_into_high_word(dut):
    """The low word wraps into the high word, including the 64-bit wrap to 0."""
    env = await setup(dut)
    await env.wr64(TIME_LO, 0x0000_0007_FFFF_FFFD)
    env.tick_mode = "on"
    await env.idle(6)
    env.tick_mode = "off"
    await env.idle(2)
    t = await env.rd64(TIME_LO)
    assert t >> 32 == 8, f"no carry: MTIME = 0x{t:016x}"
    await env.wr64(TIME_LO, (1 << 64) - 3)
    env.tick_mode = "on"
    await env.idle(6)
    env.tick_mode = "off"
    await env.idle(2)
    assert await env.rd64(TIME_LO) < 8
    await RisingEdge(env.clk)
    await env.done()


@cocotb.test()
async def timer_interrupt(dut):
    """MTIP rises when MTIME reaches MTIMECMP (not one tick early or late) and a new compare clears it.
    Uses the update sequence from the RISC-V privileged spec (low word to all ones first),
    which must never raise a false interrupt."""
    env = await setup(dut)
    seen = []

    async def watch():
        while True:
            await RisingEdge(env.clk)
            await ReadOnly()
            seen.append(int(dut.mtip.value))
    w = cocotb.start_soon(watch())
    await env.wr(CMP_LO, M32)            # spec sequence: no spurious MTIP while the halves differ
    await env.wr(CMP_HI, 0)
    await env.wr(CMP_LO, 40)
    w.cancel()
    assert not any(seen), "MTIP went high during the compare update sequence"
    env.tick_mode = "on"
    for _ in range(60):
        await RisingEdge(env.clk)
        await ReadOnly()
        if int(dut.mtip.value):
            break
    env.tick_mode = "off"
    await RisingEdge(env.clk)
    t = await env.rd64(TIME_LO)
    assert int(dut.mtip.value) == 1 and t >= 40, f"MTIP={dut.mtip.value} with MTIME={t}"
    await env.wr(CMP_LO, M32)            # move the compare into the future: MTIP clears
    await RisingEdge(env.clk)
    await ReadOnly()
    assert int(dut.mtip.value) == 0, "MTIP still set after MTIMECMP moved ahead"
    await RisingEdge(env.clk)
    await env.wr64(CMP_LO, 0)            # compare 0: always pending
    await RisingEdge(env.clk)
    await ReadOnly()
    assert int(dut.mtip.value) == 1
    await RisingEdge(env.clk)
    await env.done()


@cocotb.test()
async def software_interrupt(dut):
    """MSIP follows bit 0 of writes with PSTRB[0] set; other bits read 0; PSTRB[0]=0 is ignored."""
    env = await setup(dut)
    await env.wr(MSIP, 0xFFFF_FFFF)
    assert await env.rd(MSIP) == 1 and int(dut.msip.value) == 1
    await env.wr(MSIP, 0, strb=0xE)
    assert await env.rd(MSIP) == 1, "MSIP cleared by a write with PSTRB[0]=0"
    await env.wr(MSIP, 0)
    assert await env.rd(MSIP) == 0 and int(dut.msip.value) == 0
    await RisingEdge(env.clk)
    await env.done()


@cocotb.test()
async def write_on_tick(dut):
    """Software writes to MTIME on a TICK cycle: written bytes take PWDATA, the rest take the tick."""
    env = await setup(dut, tick="on")
    for strb in (0xF, 0x1, 0x6, 0x8, 0x0):
        # read straight after each write: a later full write would hide a wrong byte
        await env.wr(TIME_LO, 0x1234_5678, strb)
        await env.rd(TIME_LO)
        await env.wr(TIME_HI, 0x9ABC_DEF0, strb)
        await env.rd(TIME_HI)
    await env.wr(TIME_LO, M32)           # the tick and the carry land together
    await env.idle(3)
    # a partial MTIME_HI write in the very cycle the low word carries: the unwritten high bytes
    # must still take the carry. Slide the start so one of the writes lands on the carry.
    for k in range(4):
        env.tick_mode = "off"
        await env.wr(TIME_HI, 0x0000_00FF)
        await env.wr(TIME_LO, M32 - k)
        env.tick_mode = "on"
        await env.wr(TIME_HI, 0x0000_0000, strb=0x1)
        await env.rd(TIME_HI)
    env.tick_mode = "off"
    await RisingEdge(env.clk)
    assert env.cov.hits["time_hi_on_carry"], "no MTIME_HI write landed on a carry cycle"
    await env.done()


@cocotb.test()
async def error_responses(dut):
    """Unmapped and unaligned addresses give PSLVERR, read 0 and change nothing."""
    env = await setup(dut)
    for a in (0x0004, 0x4008, 0xBFF4, 0x4001, 0xBFFA, 0x2000, 0xFFFC, 0x8000):
        t = await env.apb.xfer(ApbTxn(True, a, 0xFFFF_FFFF))
        assert t.slverr, f"no PSLVERR on write to 0x{a:04x}"
        t = await env.apb.xfer(ApbTxn(False, a))
        assert t.slverr and t.data == 0, f"read of 0x{a:04x}: PSLVERR={t.slverr} data=0x{t.data:x}"
    assert await env.rd(MSIP) == 0
    assert await env.rd64(CMP_LO) == (1 << 64) - 1
    assert await env.rd64(TIME_LO) == 0
    await RisingEdge(env.clk)
    await env.done()


def random_op(env):
    """One constrained-random APB transfer that leans toward interesting timer states."""
    m = env.chk.model
    r = random.random()
    if r < 0.15:   # compare just ahead of / at / behind the time
        v = max(0, m.mtime + random.choice([-2, -1, 0, 1, 2, 3, 8]))
        return [(True, random.choice([CMP_LO, CMP_HI]), v, 0xF, "cmp64")]
    if r < 0.22:   # time just before a low-word wrap, or near 2^64, then maybe a high-word write
        hi = random.choice([0, 1, 0xFFFF_FFFF, random.getrandbits(32)])
        ops = [(True, TIME_HI, hi, 0xF, None), (True, TIME_LO, M32 - random.randrange(4), 0xF, None)]
        if random.random() < 0.5:
            ops.append((True, TIME_HI, random.getrandbits(32), random.randrange(1, 15), None))
        return ops
    if r < 0.27:
        return [(True, MSIP, random.getrandbits(32), random.randrange(16), None)]
    if r < 0.30:   # read hi, lo, hi like a 32-bit CPU
        return [(False, TIME_HI, 0, 0, None), (False, TIME_LO, 0, 0, None), (False, TIME_HI, 0, 0, None)]
    if r < 0.36:   # errors
        a = random.choice([0x0004, 0x4008, 0xBFF4, 0x4001, 0xBFFA, 0x0002,
                           random.randrange(1 << 16)])
        return [(random.random() < 0.5, a, random.getrandbits(32), 0xF, None)]
    if r < 0.40:   # compare zero
        return [(True, CMP_LO, 0, 0xF, None), (True, CMP_HI, 0, 0xF, None)]
    a = random.choice([MSIP, CMP_LO, CMP_HI, TIME_LO, TIME_HI])
    w = random.random() < 0.5
    return [(w, a, random.getrandbits(32), random.choice([0xF, 0xF, random.randrange(16)]), None)]


@cocotb.test()
async def constrained_random(dut):
    """Random traffic and TICK patterns, checked cycle by cycle, until functional coverage closes."""
    seed = int(os.environ.get("SEED", random.randrange(1 << 31)))
    random.seed(seed)
    dut._log.info(f"SEED={seed}")
    env = await setup(dut, tick="random")
    n = 0
    while n < 20000:
        n += 1
        if n % 97 == 0:            # change the tick pattern now and then
            env.tick_mode = random.choice(["on", "off", "random", "random"])
            env.tick_p = random.choice([0.05, 0.5, 0.95])
        if n % 500 == 250:         # reset in the middle of traffic
            await env.reset(random.randint(1, 3))
            env.cov.hit("reset_mid")
        if random.random() < 0.1:
            await env.idle(random.randint(1, 20))
        for w, a, d, s, special in random_op(env):
            if special == "cmp64":   # write a 64-bit compare value as the spec says
                await env.wr(CMP_LO, M32)
                await env.wr(CMP_HI, d >> 32)
                await env.wr(CMP_LO, d)
            else:
                await env.apb.xfer(ApbTxn(w, a, d if w else 0, s if w else 0))
        if n % 100 == 0 and env.cov.report()[0] == 100.0:
            break
    await RisingEdge(env.clk)
    pct, miss = env.cov.report()
    dut._log.info(f"{n} operations, {env.chk.cycles} cycles checked, {env.chk.errors} errors, "
                  f"coverage {pct:.1f}%")
    await env.done()
    assert pct == 100.0, f"coverage holes: {miss}"
