# RISC-V machine timer (CLINT-style) in SystemVerilog: simulation + formal proof

DUT: `rtl/riscv_mtimer.sv`, the timer and software-interrupt block every RISC-V core needs for
`mtime`, `mtimecmp` and `msip`. One hart, APB4 slave, SiFive CLINT register layout:

| Offset | Register | Reset |
|---|---|---|
| `0x0000` | `MSIP` (bit 0) | 0 |
| `0x4000` / `0x4004` | `MTIMECMP` low / high | all ones (no interrupt after reset) |
| `0xBFF8` / `0xBFFC` | `MTIME` low / high | 0 |

`MTIME` counts on every cycle where `TICK` is high (from the SoC's real-time-clock divider).
`MTIP = MTIME >= MTIMECMP`, unsigned, 64 bits, with no delay. Byte strobes are honoured; on a cycle where
software writes `MTIME` and `TICK` is high, the written bytes take `PWDATA` and the other bytes take the
incremented value. Every other address gives `PSLVERR`. Written in synthesizable SystemVerilog
(`always_ff`, `always_comb`, `logic`, `typedef enum`, an automatic function), lint-clean with
`verilator -Wall`, and runs on Icarus, Verilator and Yosys.

The interesting bugs in a timer are not in the registers. They are in the 64-bit value split over two
32-bit words: a carry that never reaches the high word, an interrupt one tick late, a tick lost on the cycle
software writes the time, a false interrupt while a 64-bit compare is half written.

## Simulation (`tb/`)

* reuses the APB master and the APB protocol checker from [`../apb/tb/apb_vip.py`](../apb/tb/apb_vip.py)
* `CycleChecker` (`tb/mtimer_model.py`): a cycle-exact Python model. On **every clock** it compares every
  output (`PRDATA`, `PREADY`, `PSLVERR`, `MTIP`, `MSIP`) with the model, then steps the model with the
  inputs the DUT saw. X/Z on any pin fails the test.
* every test ends by reading all five registers back, so a wrong internal value can't hide just because the
  test stopped looking
* 8 tests: reset values; time counts ticks (and nothing else); carry into the high word and the 64-bit wrap;
  timer interrupt at exactly `MTIME == MTIMECMP` using the update order from the RISC-V privileged spec
  (low word to all ones first: no false interrupt while the halves differ); software interrupt and byte
  strobes; writes that land on a tick and on a carry; error responses; constrained random until coverage closes
* coverage, 42 bins: direction x register; partial strobes on every 64-bit half; a time word written on a tick
  and on a quiet cycle; the carry; `MTIME_HI` partly written in the very cycle the low word carries; MTIP raised
  by time passing / by a compare write / by a time write, cleared by each; `MTIME == MTIMECMP` and
  `MTIMECMP - 1` seen; a hi-lo-hi read that saw the high word change (the retry case 32-bit software must handle);
  three kinds of bad address; reset in the middle of traffic; tick bursts and idle stretches; a compare above
  2^32 reached; compare 0; the 64-bit wrap

```bash
make -C tb            # SEED=1234 make -C tb
```

## Formal (`formal/`)

Properties are in the RTL under `` `ifdef FORMAL ``, proved with Yosys + yosys-smtbmc + Z3 by BMC and
k-induction (all reachable states, not just the ones a test reaches):

* `MTIME` moves by exactly `TICK` unless software writes it; a write to one 32-bit half never disturbs the
  other half beyond the tick
* `MTIMECMP` and `MSIP` only change on a write to them (and `MSIP` only with `PSTRB[0]`)
* `PREADY` is always 1, `PSLVERR` exactly on unmapped accesses, `PRDATA` is 0 outside a read
* `MTIP` always equals `MTIME >= MTIMECMP`
* covers: the low word carrying into the high word, MTIP raised by time passing, MTIP cleared by a compare write

```bash
make -C formal        # bmc + prove + cover, about 2 seconds
```

## Injected bugs (`mutants.txt`): 10 / 10 caught

One tick late (`>` for `>=`), signed compare, carry lost, tick lost on a low-word write, carry lost on a
high-word write, `MTIMECMP` reset to 0, `MSIP` written without `PSTRB[0]`, strobes ignored on `MTIMECMP_HI`,
unaligned addresses aliasing, `PRDATA` leaking during writes.

The first version of this testbench caught 8 of 10. Two real holes, both fixed before this block was merged:

* **A carry lost when software writes `MTIME_HI` in the same cycle.** No test ever wrote the high word in the
  exact cycle the low word wrapped. Coverage was 100%: it had no bin for that cycle. There is a bin and a
  directed test for it now.
* **Checking too late.** A test wrote a byte-strobed value on a tick cycle, then wrote the whole word again
  before reading. The wrong byte was overwritten before anyone looked. Each write in that test is now read
  straight back, and every test ends by reading every register.

An automatic round of 92 generated one-line bugs (including 11 wrong-enum-value bugs in the address decode)
catches 90; the other 2 are in the read multiplexer's unreachable `default` branch and are proved to change
nothing.
