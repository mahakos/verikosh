"""Cycle-exact reference model of riscv_mtimer, a checker that compares every output on every
clock, and functional coverage. Shared by all tests in test_riscv_mtimer.py."""
from collections import Counter
from cocotb.triggers import RisingEdge, ReadOnly

MSIP, CMP_LO, CMP_HI, TIME_LO, TIME_HI = 0x0000, 0x4000, 0x4004, 0xBFF8, 0xBFFC
REGS = {MSIP: "msip", CMP_LO: "cmp_lo", CMP_HI: "cmp_hi", TIME_LO: "time_lo", TIME_HI: "time_hi"}
M32, M64 = (1 << 32) - 1, (1 << 64) - 1


def merge(old, data, strb):
    for b in range(4):
        if strb >> b & 1:
            mask = 0xFF << (8 * b)
            old = (old & ~mask) | (data & mask)
    return old


class MtimerModel:
    def __init__(self):
        self.reset()

    def reset(self):
        self.mtime, self.mtimecmp, self.msip = 0, M64, 0

    @property
    def mtip(self):
        return int(self.mtime >= self.mtimecmp)

    def outputs(self, i):
        """Expected (prdata, pready, pslverr, mtip, msip) for the inputs i in the current state."""
        access = i["psel"] and i["penable"]
        hit = i["paddr"] in REGS
        prdata = 0
        if access and not i["pwrite"] and hit:
            prdata = {MSIP: self.msip, CMP_LO: self.mtimecmp & M32, CMP_HI: self.mtimecmp >> 32,
                      TIME_LO: self.mtime & M32, TIME_HI: self.mtime >> 32}[i["paddr"]]
        return dict(prdata=prdata, pready=1, pslverr=int(bool(access and not hit)),
                    mtip=self.mtip, msip=self.msip)

    def step(self, i):
        """State after the next rising edge."""
        nxt = (self.mtime + i["tick"]) & M64
        if i["psel"] and i["penable"] and i["pwrite"]:
            a, d, s = i["paddr"], i["pwdata"], i["pstrb"]
            if a == TIME_LO:
                nxt = (nxt & ~M32) | merge(nxt & M32, d, s)
            elif a == TIME_HI:
                nxt = (merge(nxt >> 32, d, s) << 32) | (nxt & M32)
            elif a == CMP_LO:
                self.mtimecmp = (self.mtimecmp & ~M32) | merge(self.mtimecmp & M32, d, s)
            elif a == CMP_HI:
                self.mtimecmp = (merge(self.mtimecmp >> 32, d, s) << 32) | (self.mtimecmp & M32)
            elif a == MSIP and s & 1:
                self.msip = d & 1
        self.mtime = nxt


INPUTS = ("psel", "penable", "pwrite", "paddr", "pwdata", "pstrb", "tick")
OUTPUTS = ("prdata", "pready", "pslverr", "mtip", "msip")


class CycleChecker:
    """Every clock: compare all outputs with the model, then advance the model."""

    def __init__(self, dut, log, cov):
        self.dut, self.log, self.cov = dut, log, cov
        self.model = MtimerModel()
        self.errors, self.cycles = 0, 0

    def _fail(self, msg):
        self.errors += 1
        if self.errors <= 10:
            self.log.error(msg)

    async def run(self):
        d = self.dut
        while True:
            await RisingEdge(d.pclk)
            await ReadOnly()
            if not d.presetn.value:
                self.model.reset()
                for o in ("mtip", "msip", "pready"):
                    v = getattr(d, o).value
                    exp = {"mtip": 0, "msip": 0, "pready": 1}[o]
                    if not v.is_resolvable or int(v) != exp:
                        self._fail(f"in reset: {o}={v}, expected {exp}")
                continue
            vals = {}
            for n in INPUTS + OUTPUTS:
                v = getattr(d, n).value
                if not v.is_resolvable:
                    self._fail(f"{n} is X/Z ({v})")
                    vals = None
                    break
                vals[n] = int(v)
            if vals is None:
                continue
            exp = self.model.outputs(vals)
            for o in OUTPUTS:
                if vals[o] != exp[o]:
                    self._fail(f"cycle {self.cycles}: {o}=0x{vals[o]:x}, expected 0x{exp[o]:x} "
                               f"(mtime=0x{self.model.mtime:016x} mtimecmp=0x{self.model.mtimecmp:016x}, "
                               f"paddr=0x{vals['paddr']:04x})")
            before = (self.model.mtime, self.model.mtimecmp, self.model.mtip)
            self.model.step(vals)
            self.cov.sample(vals, before, (self.model.mtime, self.model.mtimecmp, self.model.mtip))
            self.cycles += 1


class Coverage:
    """Functional coverage (42 bins).

    point  dir x register        {wr,rd} x {msip, cmp_lo, cmp_hi, time_lo, time_hi, unmapped}  12
    point  partial strobes       each 32-bit word written with a strobe other than 0000/1111     4
    cross  tick x time write     a time word written on a TICK cycle, and on a quiet cycle       4
    point  carry                 time_lo wrapped into time_hi by a tick                          1
    point  write on carry        MTIME_HI partly written in the cycle the low word carries       1
    point  MTIP rises            by time passing / by a compare write / by a time write          3
    point  MTIP falls            by a compare write / by a time write                            2
    point  MSIP                  set, cleared, write with PSTRB[0]=0 ignored                     3
    point  compare at the edge   MTIME == MTIMECMP seen, MTIME == MTIMECMP - 1 seen              2
    point  torn read             a hi, lo, hi read sequence that saw the high word change        1
    point  error kinds           unaligned, near-miss (0x0004, 0x4008, 0xBFF4), far away         3
    point  reset                 a reset in the middle of traffic                                1
    point  tick patterns         TICK every cycle for 16+ cycles, TICK idle for 16+ cycles       2
    point  big compare           MTIMECMP above 2^32 reached by MTIME                            1
    point  zero compare          MTIMECMP = 0 (always pending)                                   1
    point  all ones time         MTIME wrapped from 2^64-1 to 0                                  1
    """

    def __init__(self):
        self.hits = Counter()
        self.run_tick = self.run_idle = 0
        self.last_reads = []

    def hit(self, b):
        self.hits[b] += 1

    def sample(self, i, before, after):
        mt0, cmp0, ip0 = before
        mt1, cmp1, ip1 = after
        if i["tick"]:
            self.run_tick, self.run_idle = self.run_tick + 1, 0
        else:
            self.run_tick, self.run_idle = 0, self.run_idle + 1
        if self.run_tick >= 16:
            self.hit("tick_burst")
        if self.run_idle >= 16:
            self.hit("tick_idle")
        if mt0 == cmp0:
            self.hit("edge_equal")
        if cmp0 and mt0 == cmp0 - 1:
            self.hit("edge_minus1")
        if i["tick"] and (mt0 & M32) == M32 and mt1 >> 32 == (mt0 >> 32) + 1:
            self.hit("carry")
        if mt0 == M64 and mt1 == 0:
            self.hit("time_wrap64")
        if cmp0 == 0:
            self.hit("cmp_zero")
        if ip1 and cmp0 >> 32 and mt0 >= cmp0:
            self.hit("big_compare")
        access = i["psel"] and i["penable"]
        a = i["paddr"]
        wrote = access and i["pwrite"]
        if ip1 and not ip0:
            if wrote and a in (CMP_LO, CMP_HI):
                self.hit("mtip_rise_cmp")
            elif wrote and a in (TIME_LO, TIME_HI):
                self.hit("mtip_rise_time_write")
            else:
                self.hit("mtip_rise_time")
        if ip0 and not ip1:
            if wrote and a in (CMP_LO, CMP_HI):
                self.hit("mtip_fall_cmp")
            elif wrote and a in (TIME_LO, TIME_HI):
                self.hit("mtip_fall_time_write")
        if not access:
            return
        k = "wr" if i["pwrite"] else "rd"
        if a in REGS:
            self.hit(f"{k}_{REGS[a]}")
            if wrote and a != MSIP and i["pstrb"] not in (0, 0xF):
                self.hit(f"partial_{REGS[a]}")
            if wrote and a in (TIME_LO, TIME_HI):
                self.hit(f"{REGS[a]}_{'tick' if i['tick'] else 'quiet'}")
            if wrote and a == TIME_HI and i["tick"] and (mt0 & M32) == M32 and i["pstrb"] != 0xF:
                self.hit("time_hi_on_carry")
            if wrote and a == MSIP:
                self.hit("msip_ignored" if not i["pstrb"] & 1 else
                         ("msip_set" if i["pwdata"] & 1 else "msip_clear"))
            if not i["pwrite"] and a in (TIME_LO, TIME_HI):
                self.last_reads = (self.last_reads + [(a, mt0)])[-3:]
                r = self.last_reads
                if (len(r) == 3 and [x[0] for x in r] == [TIME_HI, TIME_LO, TIME_HI]
                        and r[0][1] >> 32 != r[2][1] >> 32):
                    self.hit("torn_read_retry")
        else:
            self.hit(f"{k}_unmapped")
            if a & 3:
                self.hit("err_unaligned")
            elif a in (0x0004, 0x4008, 0xBFF4):
                self.hit("err_near")
            else:
                self.hit("err_far")

    def bins(self):
        b = [f"{k}_{r}" for k in ("wr", "rd") for r in list(REGS.values()) + ["unmapped"]]
        b += [f"partial_{r}" for r in ("cmp_lo", "cmp_hi", "time_lo", "time_hi")]
        b += [f"{r}_{t}" for r in ("time_lo", "time_hi") for t in ("tick", "quiet")]
        b += ["time_hi_on_carry", "carry", "mtip_rise_time", "mtip_rise_cmp", "mtip_rise_time_write",
              "mtip_fall_cmp", "mtip_fall_time_write", "msip_set", "msip_clear", "msip_ignored",
              "edge_equal", "edge_minus1", "torn_read_retry", "err_unaligned", "err_near",
              "err_far", "reset_mid", "tick_burst", "tick_idle", "big_compare", "cmp_zero",
              "time_wrap64"]
        return b

    def report(self):
        bins = self.bins()
        miss = [x for x in bins if not self.hits[x]]
        return 100.0 * (len(bins) - len(miss)) / len(bins), miss
