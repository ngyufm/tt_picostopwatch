# Tang Primer 20K build with the open-source Gowin flow (OSS CAD Suite):
#   yosys (synth_gowin) -> nextpnr-himbaechel -> gowin_pack -> openFPGALoader
#
#   make            build build/stopwatch.fs
#   make prog       load into SRAM (lost on power cycle)
#   make flash      write to the SPI flash

DEVICE  = GW2A-LV18PG256C8/I7
FAMILY  = GW2A-18C
BOARD   = tangprimer20k
TOP     = fpga_top

SRC     = ../src/project.v ../src/tdc_ring.v ../src/sns_ring.v ../src/spi_slave.v \
          ../src/ripple_counter.v ../src/sync2.v \
          gf180_cells_fpga.v fpga_top.v

all: build/stopwatch.fs

build/stopwatch.json: $(SRC)
	mkdir -p build
	yosys -q -l build/yosys.log -p "read_verilog -sv $(SRC); synth_gowin -top $(TOP) -json $@"

# --ignore-loops: the ring oscillators are intentional combinational loops
build/pnr.json: build/stopwatch.json tangprimer20k.cst
	nextpnr-himbaechel --json $< --write $@ --device $(DEVICE) \
	    --vopt family=$(FAMILY) --vopt cst=tangprimer20k.cst \
	    --ignore-loops --freq 27 -l build/nextpnr.log

build/stopwatch.fs: build/pnr.json
	gowin_pack -d $(FAMILY) -o $@ $<

prog: build/stopwatch.fs
	openFPGALoader -b $(BOARD) $<

flash: build/stopwatch.fs
	openFPGALoader -b $(BOARD) -f $<

clean:
	rm -rf build

.PHONY: all prog flash clean
