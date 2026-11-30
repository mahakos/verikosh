// Neesil verikosh: RISC-V machine timer and software interrupt (CLINT-style, one hart).
//
// APB4 slave, SystemVerilog. Register map follows the SiFive CLINT layout used by most RISC-V SoCs:
//
//   0x0000  MSIP         bit 0 = machine software interrupt pending (other bits read 0)
//   0x4000  MTIMECMP_LO  compare value, bits 31:0         reset 0xFFFF_FFFF
//   0x4004  MTIMECMP_HI  compare value, bits 63:32        reset 0xFFFF_FFFF
//   0xBFF8  MTIME_LO     free-running time, bits 31:0     reset 0
//   0xBFFC  MTIME_HI     free-running time, bits 63:32    reset 0
//
// Behaviour (the testbench model checks every one of these, cycle by cycle):
//  * MTIME counts up by one on every cycle where TICK is high (TICK comes from the
//    real-time-clock divider of the SoC). The 64-bit count carries from the low word into the
//    high word.
//  * A write replaces only the bytes enabled by PSTRB. On a cycle where software writes MTIME
//    and TICK is high, the bytes not written take the incremented value and the written bytes
//    take PWDATA (software wins for the bytes it writes).
//  * MTIP = (MTIME >= MTIMECMP), unsigned, 64 bits, with no delay. MTIMECMP resets to all ones,
//    so no timer interrupt is pending after reset.
//  * MSIP pin = MSIP bit 0. Only PSTRB[0] can change it.
//  * PREADY is always 1. Any other address (including unaligned ones) gives PSLVERR = 1, reads 0
//    and changes nothing.
//  * Outside a read access phase, and during writes and errors, PRDATA = 0, so several slaves
//    can share an OR-combined read bus.
//  * Formal properties live under `ifdef FORMAL (see ../formal).
module riscv_mtimer (
  input  logic        pclk,
  input  logic        presetn,
  input  logic        psel,
  input  logic        penable,
  input  logic        pwrite,
  input  logic [15:0] paddr,
  input  logic [31:0] pwdata,
  input  logic [3:0]  pstrb,
  output logic [31:0] prdata,
  output logic        pready,
  output logic        pslverr,
  input  logic        tick,
  output logic        mtip,
  output logic        msip
);
  typedef enum logic [2:0] {
    R_MSIP, R_CMP_LO, R_CMP_HI, R_TIME_LO, R_TIME_HI, R_NONE
  } reg_t;

  logic [63:0] mtime, mtimecmp;
  logic        msip_q;
  reg_t        sel;

  always_comb begin
    case (paddr)
      16'h0000: sel = R_MSIP;
      16'h4000: sel = R_CMP_LO;
      16'h4004: sel = R_CMP_HI;
      16'hBFF8: sel = R_TIME_LO;
      16'hBFFC: sel = R_TIME_HI;
      default:  sel = R_NONE;
    endcase
  end

  wire access = psel && penable;
  wire hit    = (sel != R_NONE);
  wire wr     = access && pwrite && hit;
  wire rd     = access && !pwrite && hit;

  // byte-enable merge of a 32-bit word
  function automatic logic [31:0] merge(input logic [31:0] old, input logic [31:0] data,
                                        input logic [3:0] strb);
    for (int b = 0; b < 4; b++)
      merge[8*b +: 8] = strb[b] ? data[8*b +: 8] : old[8*b +: 8];
  endfunction

  wire [63:0] time_next = tick ? mtime + 64'd1 : mtime;

  always_ff @(posedge pclk or negedge presetn) begin
    if (!presetn) begin
      mtime    <= '0;
      mtimecmp <= '1;
      msip_q   <= 1'b0;
    end else begin
      mtime <= time_next;
      if (wr && sel == R_TIME_LO) mtime[31:0]  <= merge(time_next[31:0], pwdata, pstrb);
      if (wr && sel == R_TIME_HI) mtime[63:32] <= merge(time_next[63:32], pwdata, pstrb);
      if (wr && sel == R_CMP_LO)  mtimecmp[31:0]  <= merge(mtimecmp[31:0], pwdata, pstrb);
      if (wr && sel == R_CMP_HI)  mtimecmp[63:32] <= merge(mtimecmp[63:32], pwdata, pstrb);
      if (wr && sel == R_MSIP && pstrb[0]) msip_q <= pwdata[0];
    end
  end

  always_comb begin
    prdata = 32'h0;
    if (rd) begin
      case (sel)
        R_MSIP:    prdata = {31'h0, msip_q};
        R_CMP_LO:  prdata = mtimecmp[31:0];
        R_CMP_HI:  prdata = mtimecmp[63:32];
        R_TIME_LO: prdata = mtime[31:0];
        R_TIME_HI: prdata = mtime[63:32];
        default:   prdata = 32'h0;
      endcase
    end
  end

  assign pready  = 1'b1;
  assign pslverr = access && !hit;
  assign mtip    = (mtime >= mtimecmp);
  assign msip    = msip_q;

`ifdef FORMAL
  // Reset is asserted in the first cycle; after that any input sequence is allowed.
  logic past_valid = 1'b0;
  always_ff @(posedge pclk) past_valid <= 1'b1;
  always_comb if (!past_valid) assume (!presetn);

  always_ff @(posedge pclk) begin
    if (past_valid && $past(presetn) && presetn) begin
      // time only moves by TICK unless software writes it
      if (!($past(wr) && ($past(sel) == R_TIME_LO || $past(sel) == R_TIME_HI)))
        assert (mtime == $past(mtime) + {63'h0, $past(tick)});
      // the compare value and MSIP only change on a write to them
      if (!($past(wr) && ($past(sel) == R_CMP_LO || $past(sel) == R_CMP_HI)))
        assert (mtimecmp == $past(mtimecmp));
      if (!($past(wr) && $past(sel) == R_MSIP && $past(pstrb[0])))
        assert (msip == $past(msip));
      // a write to one time word never disturbs the other word beyond the tick
      if ($past(wr) && $past(sel) == R_TIME_LO)
        assert (mtime[63:32] == $past(time_next[63:32]));
      if ($past(wr) && $past(sel) == R_TIME_HI)
        assert (mtime[31:0] == $past(time_next[31:0]));
      // carry into the high word
      cover (mtime[31:0] == 32'h0 && $past(mtime[31:0]) == 32'hFFFF_FFFF && !$past(wr));
      cover (mtip && !$past(mtip) && !$past(wr));   // interrupt raised by time passing
      cover (!mtip && $past(mtip));                 // interrupt cleared by a compare write
    end
    if (presetn) begin
      assert (pready);
      assert (pslverr == (access && !hit));
      if (!rd) assert (prdata == 32'h0);
      assert (mtip == (mtime >= mtimecmp));
    end
  end
`endif
endmodule
