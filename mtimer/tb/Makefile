SIM ?= icarus
TOPLEVEL_LANG = verilog
RTL ?= $(CURDIR)/../rtl/riscv_mtimer.sv
VERILOG_SOURCES = $(RTL)
COCOTB_TOPLEVEL = riscv_mtimer
COCOTB_TEST_MODULES = test_riscv_mtimer
# reuse the APB master and protocol checker from the APB VIP
export PYTHONPATH := $(CURDIR)/../../apb/tb:$(PYTHONPATH)
include $(shell cocotb-config --makefiles)/Makefile.sim
