# Neesil VIP: open-source verification IP

[![VIP regression](https://github.com/mahakos/verikosh/actions/workflows/ci.yml/badge.svg)](https://github.com/mahakos/verikosh/actions/workflows/ci.yml)

Reusable, coverage-driven verification components for common SoC interfaces, built only on open-source tools:
[cocotb](https://www.cocotb.org) + Icarus Verilog for simulation, Yosys + yosys-smtbmc + Z3 for formal, Verilator for lint.

Every block ships with an RTL design, a reusable VIP, a self-checking regression with functional coverage,
and a list of realistic injected bugs that the regression has to catch.

| Block | Verification | Tests | Coverage | Injected bugs caught |
|---|---|---|---|---|
| [**APB3**](apb) register file | cocotb VIP, protocol checker, random wait states | 4 | 158 bins incl. register x strobe cross | 8 / 8 |
| [**AXI4-Lite**](axi4lite) register file | cocotb VIP with random back-pressure **+ formal proof** of the handshake rules | 4 + BMC + k-induction | 76 bins incl. channel order x back-pressure | 8 / 8 |
| [**Sync FIFO**](fifo) | **formal only**: full proof by k-induction, incl. data integrity | BMC + k-induction + 3 covers | n/a | 5 / 5 |
| [**UART**](uart) transceiver | cocotb VIP: parity, framing, BREAK, glitches, ±2% baud skew | 4 | 37 bins | 8 / 8 |
| [**SPI**](spi) master | cocotb slave model + protocol checker, all 4 modes, MSB/LSB first | 3 | 33 bins incl. mode x bit order x divider | 7 / 7 |
| [**I2C**](i2c) controller | cocotb target model + bus monitor checking UM10204 timing, clock stretching, **multi-master arbitration** | 8 | 29 bins incl. kind x burst length | 11 / 11 |
| [**Dual-clock FIFO**](async_fifo) (CDC) | jitter clocks, flag-safety and Gray-code checkers **+ multi-clock formal proof** over every clock-edge ordering | 5 + BMC + k-induction + 3 covers | 17 bins incl. clock ratio x full/empty | 11 / 11 |
| [**RISC-V machine timer**](mtimer) (CLINT-style, **SystemVerilog**) | cycle-exact model checking every pin every clock, reused APB VIP **+ formal proof** | 8 + BMC + k-induction + 3 covers | 42 bins incl. writes on the carry cycle | 10 / 10 |

**Mutation score: 68 / 68 (100%).** See [docs/MUTATION_REPORT.md](docs/MUTATION_REPORT.md).
How the flow works, step by step: [docs/METHODOLOGY.md](docs/METHODOLOGY.md).

## Why mutation testing

Passing tests and 100% coverage only say the testbench *ran*. They do not say it would notice a bug.
[`tools/mutate.py`](tools/mutate.py) injects one realistic bug at a time into the RTL (wrong byte lane, off-by-one range
check, dropped VALID, wrong parity polarity, missing CS hold time ...), reruns the regression and records whether it failed.
A bug that survives is a hole in the verification, and gets fixed in the testbench.

Things this found while building the repo:

* Two AXI4-Lite bugs (`ARREADY` high while a read response is pending, `WREADY` ignoring a full buffer) slip past the
  simulation, because the master issues one transaction at a time. The **formal** proof catches both in under two seconds.
  This is the practical argument for running formal next to simulation.
* An SPI mutant that removed the CS-to-SCLK hold time survived the first version of the testbench. The protocol checker
  now measures setup and hold, and the mutant is caught.
* The dual-clock FIFO's classic CDC mistakes (pointer crossing in binary, full test with only the MSB inverted,
  a synchroniser fed from combinational logic) are each caught twice: by jittered-clock simulation and by a formal
  proof that tries every ordering of the two clocks' edges.
* A second round with hundreds of automatically generated one-line bugs per block (flipped comparisons, changed
  constants, dropped updates, stuck conditions) found holes the hand-written list missed: output values during and
  after reset were not checked, SPI and UART timing was only checked against minimums, APB outputs outside an access
  were unchecked, and the AXI4-Lite tests never held READY low long enough to show a response waiting for it. The
  checkers are now cycle-exact and those bugs are caught; the few that survive are equivalent (no observable
  difference on the pins).
* A third automatic round (25 Nov 2026, 522 generated bugs over the five simulated blocks, 98.9% caught, 519 of 522
  after the fixes below) found two more real holes: in the dual-clock FIFO the two resets were always released together, so a write pointer
  that resets to the wrong value was invisible to simulation (only the formal proof caught it). Real systems
  release the two resets at different times. A new test, `staggered_resets`, releases them in both orders and
  checks the flags every cycle; the bug is now a hand-written mutant (`wgray_reset`) and is caught by both.
  Its twin on the read side (`rgray_reset`) is worse: a writer that starts while the reader is still in reset
  gets one push too many, an overflow. `write_while_reader_in_reset` now checks exactly DEPTH pushes are accepted.
  The 3 bugs that still survive change nothing visible on the pins (for example, counting the I2C bit counter
  down from 0 instead of up reaches 8 after the same eight steps).
* The same round also showed which tests carry the weight: in APB and SPI the constrained-random test
  alone catches every bug the whole suite catches, while the directed tests document the spec cases.
* The RISC-V timer (30 Nov 2026) first caught 8 of its 10 hand-written bugs, with 100% coverage. The two
  misses were real testbench holes: nothing ever wrote the high time word in the cycle the low word carried,
  and one test overwrote a wrong byte before reading it. Both are fixed; details in [mtimer](mtimer).
  Coverage said done; planted bugs said not yet.
* A fourth generated-bug round (6 Dec 2026, 726 generated bugs over all seven simulated blocks, 99.3% caught)
  found one more real hole, in the I2C controller: the bus monitor checks SCL timing against the UM10204
  minimums only, so a controller whose SCL quarter period is one or two clocks too long (a slower bus than
  `div` asks for) still passed every test. A new test, `scl_period_exact`, measures every SCL low and high
  phase of a byte for three dividers and expects exactly 2*div clocks (plus the fixed 2-clock synchroniser
  delay on the high phase). Both bugs are now hand-written mutants (`slow_quarter`, `quarter_obo`) and are caught.
  With the new test, 723 of the 726 are caught (99.6%). The same 3 as in the third round are left and
  are not testbench holes (two change nothing visible on the pins; one in the dual-clock FIFO only
  matters in the two cycles after reset, when the FIFO cannot be full).
* Two mutants turned out to be *equivalent* (no observable difference for any legal stimulus) and were replaced, which is
  itself a useful review of the design.

## Grade your own testbench: BugSeed

The automatic rounds above are run with [BugSeed](https://mahakos.github.io/mahakosh.github.io/bugseed.html),
Neesil's testbench grader. It plants realistic bugs in **VHDL, Verilog or SystemVerilog** RTL, reruns your own
tests on each, and writes a test for every bug they miss (a Verilog or cocotb test, or a self-checking VHDL
testbench checked in GHDL). It runs fully offline with no network access. BugSeed 0.9 is a free download for
research, academic and personal use, with a free evaluation licence for government and company labs on written
request. BugSeed itself is not open source and is not part of this repository; `tools/mutate.py` here is the
small hand-written-mutant driver, Apache-2.0 like the rest of the repo.

## Repository layout

```
<block>/rtl/        design under test (Verilog-2005, or SystemVerilog for mtimer; lint-clean with verilator -Wall)
<block>/tb/         cocotb VIP + tests + Makefile
<block>/formal/     Yosys/SMT formal setup (fifo, axi4lite, async_fifo, mtimer); properties live in the RTL under `ifdef FORMAL
<block>/mutants.txt injected-bug list for tools/mutate.py
tools/mutate.py     mutation-testing driver
docs/               methodology and generated reports
```

## Run it

```bash
pip install "cocotb>=2.0,<3"
sudo apt install iverilog yosys z3 verilator     # Ubuntu 24.04 packages

make -C apb/tb              # any of apb, axi4lite, uart, spi, i2c, async_fifo.  SEED=1234 make ... reproduces a run
make -C fifo/formal         # bmc + prove + cover   (also axi4lite/formal, async_fifo/formal)
python3 tools/mutate.py     # mutation score for every block, about 4 minutes
```

CI runs lint, every simulation with three seeds (coverage goes to the job summary), all three formal proofs and the
full mutation run on every push.

## Need verification help?

Neesil builds UVM and cocotb testbenches, writes formal properties, closes coverage and triages bugs for small chip and FPGA teams.
Free 1-week verification health check: **hello.neesil@gmail.com** · https://mahakos.github.io/mahakosh.github.io/

License: Apache-2.0
