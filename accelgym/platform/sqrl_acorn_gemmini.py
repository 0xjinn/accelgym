#!/usr/bin/env python3

# SPDX-License-Identifier: BSD-2-Clause
#
# Gemmini on SQRL Acorn CLE-215+ — LiteX SoC builder
#
# Based on sqrl_acorn_tpu.py, adapted for Gemmini's port set:
#   - cmd:  AXI-Stream input (141-bit payload) ← PCIe DMA1 via 2-beat deserializer
#   - resp: AXI-Stream output (69-bit payload) → tied off (resp ready=1)
#   - bus:  AXI4 master (32-bit addr, 128-bit data) → DRAM
#   - ctrl: AXI4-Lite slave (3-bit addr, 32-bit data) ← PCIe Wishbone
#
# Build/Load:
#   python sqrl_acorn_gemmini.py --gemmini gemmini.v --dep GemminiChisel.v --build --driver --load
#
# Host software (after build):
#   cd build/<platform>/driver/kernel && make && sudo ./init.sh
#   cd build/<platform>/driver/user && make
#   ./litepcie_util info
#   ./litepcie_util dma_test

import os

from migen import *

from litex.gen import *

from litex_boards.platforms import sqrl_acorn

from litex.soc.interconnect import wishbone
from litex.soc.interconnect.csr import *
from litex.soc.interconnect.axi import *
from litex.soc.integration.soc import SoCRegion
from litex.soc.integration.soc_core import *
from litex.soc.integration.builder import *

from litex.soc.cores.clock import *
from litex.soc.cores.led import LedChaser
from litex.soc.cores.xadc import XADC
from litex.soc.cores.dna  import DNA

from litedram.modules import MT41K512M16
from litedram.phy import s7ddrphy
from litedram.frontend.axi import *
from litedram.frontend.dma import *

from litepcie.phy.s7pciephy import S7PCIEPHY
from litepcie.software import generate_litepcie_software

# CRG ----------------------------------------------------------------------------------------------

class CRG(LiteXModule):
    def __init__(self, platform, sys_clk_freq):
        self.rst          = Signal()
        self.cd_sys       = ClockDomain()
        self.cd_sys4x     = ClockDomain()
        self.cd_sys4x_dqs = ClockDomain()
        self.cd_idelay    = ClockDomain()

        # Clk/Rst
        clk200 = platform.request("clk200")

        # PLL
        self.pll = pll = S7PLL()
        self.comb += pll.reset.eq(self.rst)
        pll.register_clkin(clk200, 200e6)
        pll.create_clkout(self.cd_sys,       sys_clk_freq)
        pll.create_clkout(self.cd_sys4x,     4*sys_clk_freq)
        pll.create_clkout(self.cd_sys4x_dqs, 4*sys_clk_freq, phase=90)
        pll.create_clkout(self.cd_idelay,    200e6)
        platform.add_false_path_constraints(self.cd_sys.clk, pll.clkin)

        self.idelayctrl = S7IDELAYCTRL(self.cd_idelay)

# Command Deserializer -----------------------------------------------------------------------------
# Gemmini cmd payload is 141 bits, PCIe DMA stream is 128 bits.
# Each command is sent as 2 x 128-bit DMA beats:
#   Beat 0: payload[127:0]
#   Beat 1: payload[140:128] (13 bits, rest padding)
#
# Host software packs each command as 32 bytes (256 bits) in the DMA buffer.

CMD_PAYLOAD_WIDTH = 141  # funct[7] + rs1[64] + rs2[64] + xd[1] + rd[5]

class CmdDeserializer(LiteXModule):
    def __init__(self, dma_data_width=128):
        # DMA source interface (input)
        self.dma_data  = Signal(dma_data_width)
        self.dma_valid = Signal()
        self.dma_ready = Signal()

        # Gemmini cmd interface (output)
        self.cmd_payload = Signal(CMD_PAYLOAD_WIDTH)
        self.cmd_valid   = Signal()
        self.cmd_ready   = Signal()

        # # #

        cmd_lo = Signal(dma_data_width)
        remaining = CMD_PAYLOAD_WIDTH - dma_data_width  # 13 bits

        self.submodules.fsm = fsm = FSM(reset_state="BEAT0")
        fsm.act("BEAT0",
            self.dma_ready.eq(1),
            If(self.dma_valid,
                NextValue(cmd_lo, self.dma_data),
                NextState("BEAT1"),
            ),
        )
        fsm.act("BEAT1",
            self.dma_ready.eq(1),
            If(self.dma_valid,
                NextValue(self.cmd_payload, Cat(cmd_lo, self.dma_data[:remaining])),
                NextState("SEND"),
            ),
        )
        fsm.act("SEND",
            self.dma_ready.eq(0),
            self.cmd_valid.eq(1),
            If(self.cmd_ready,
                NextState("BEAT0"),
            ),
        )

# BaseSoC -----------------------------------------------------------------------------------------

class BaseSoC(SoCCore):
    def __init__(self, variant="cle-215+", sys_clk_freq=100e6, name="Gemmini Acorn",
                 gemmini_src="gemmini.v", dep=None, with_led_chaser=True, **kwargs):
        platform = sqrl_acorn.Platform(variant=variant)
        print("SYS CLK: ", sys_clk_freq)

        # CRG --------------------------------------------------------------------------------------
        self.crg = CRG(platform, sys_clk_freq)

        # SoCCore ----------------------------------------------------------------------------------
        kwargs["cpu_type"]             = None
        kwargs["integrated_rom_size"]  = 0
        kwargs["integrated_sram_size"] = 0
        kwargs["with_timer"]           = False
        kwargs["with_ctrl"]            = False
        kwargs["csr_data_width"]       = 32
        kwargs["with_uart"]            = False
        SoCCore.__init__(self, platform, sys_clk_freq, ident=name, **kwargs)

        # XADC -------------------------------------------------------------------------------------
        self.xadc = XADC()

        # DNA --------------------------------------------------------------------------------------
        self.dna = DNA()
        self.dna.add_timing_constraints(platform, sys_clk_freq, self.crg.cd_sys.clk)

        # DDR3 SDRAM -------------------------------------------------------------------------------
        self.ddrphy = s7ddrphy.A7DDRPHY(platform.request("ddram"),
            memtype          = "DDR3",
            nphases          = 4,
            sys_clk_freq     = sys_clk_freq,
            iodelay_clk_freq = 200e6)
        self.add_sdram("sdram", phy=self.ddrphy, module=MT41K512M16(sys_clk_freq, "1:4"),
                       l2_cache_size=0, with_soc_interconnect=False)

        # Gemmini AXI4 -> SDRAM (crossbar port with automatic arbitration)
        user_port = self.sdram.crossbar.get_port()
        axi_port  = LiteDRAMAXIPort(
            data_width=user_port.data_width,
            address_width=user_port.address_width + log2_int(user_port.data_width // 8))
        axi2native = LiteDRAMAXI2Native(axi=axi_port, port=user_port)
        self.submodules += axi2native

        # PCIe -------------------------------------------------------------------------------------
        self.comb += platform.request("pcie_clkreq_n").eq(0)
        self.pcie_phy = S7PCIEPHY(platform, platform.request("pcie_x4"),
                                  data_width=128, bar0_size=0x20000)
        self.add_pcie(phy=self.pcie_phy, ndmas=2, address_width=64)
        platform.add_period_constraint(self.crg.cd_sys.clk, 1e9 / sys_clk_freq)

        # PCIe -> Gemmini ctrl (AXI4-Lite CSR access via Wishbone bridge)
        gemmini_ctrl_origin = 0x10000
        gemmini_ctrl_size   = 0x1000

        gemmini_ctrl_wb = wishbone.Interface(data_width=32)
        gemmini_ctrl_axi = AXILiteInterface(data_width=32, address_width=32)
        wb2axi = Wishbone2AXILite(gemmini_ctrl_wb, gemmini_ctrl_axi,
                                  base_address=gemmini_ctrl_origin)
        self.submodules += wb2axi
        self.bus.add_slave(
            name   = "gemmini_ctrl",
            slave  = gemmini_ctrl_wb,
            region = SoCRegion(origin=gemmini_ctrl_origin, size=gemmini_ctrl_size, cached=False),
        )

        # ICAP (FPGA reload over PCIe)
        from litex.soc.cores.icap import ICAP
        self.icap = ICAP()
        self.icap.add_reload()
        self.icap.add_timing_constraints(platform, sys_clk_freq, self.crg.cd_sys.clk)

        # Flash (SPIFlash update over PCIe)
        from litex.soc.cores.gpio import GPIOOut
        from litex.soc.cores.spi_flash import S7SPIFlash
        self.flash_cs_n = GPIOOut(platform.request("flash_cs_n"))
        self.flash      = S7SPIFlash(platform.request("flash"), sys_clk_freq, 25e6)

        # PCIe DMA0 <-> DRAM (host loads data / reads results)
        self.dram_dma_reader = LiteDRAMDMAReader(self.sdram.crossbar.get_port("read"),
                                                 fifo_buffered=True, with_csr=True)
        self.submodules += self.dram_dma_reader
        self.comb += [
            self.pcie_dma0.sink.valid.eq(self.dram_dma_reader.source.valid & self.pcie_dma0.writer.enable),
            self.dram_dma_reader.source.ready.eq(self.pcie_dma0.sink.ready & self.pcie_dma0.writer.enable),
            self.pcie_dma0.sink.last.eq(self.dram_dma_reader.source.last),
            self.pcie_dma0.sink.data.eq(self.dram_dma_reader.source.data),
            self.pcie_dma0.sink.first.eq(self.dram_dma_reader.source.first),
        ]
        self.dram_dma_writer = LiteDRAMDMAWriter(self.sdram.crossbar.get_port("write"),
                                                 fifo_buffered=True, with_csr=True)
        self.submodules += self.dram_dma_writer
        self.comb += [
            self.dram_dma_writer.sink.valid.eq(self.pcie_dma0.source.valid & self.pcie_dma0.reader.enable),
            self.pcie_dma0.source.ready.eq(self.dram_dma_writer.sink.ready | ~self.pcie_dma0.reader.enable),
            self.dram_dma_writer.sink.last.eq(self.pcie_dma0.source.last),
            self.dram_dma_writer.sink.data.eq(self.pcie_dma0.source.data),
            self.dram_dma_writer.sink.first.eq(self.pcie_dma0.source.first),
        ]

        # PCIe DMA1 -> Gemmini cmd stream (host sends instructions)
        self.cmd_deser = CmdDeserializer(dma_data_width=128)
        self.submodules += self.cmd_deser
        self.comb += [
            self.cmd_deser.dma_data.eq(self.pcie_dma1.source.data),
            self.cmd_deser.dma_valid.eq(self.pcie_dma1.source.valid & self.pcie_dma1.reader.enable),
            self.pcie_dma1.source.ready.eq(self.cmd_deser.dma_ready & self.pcie_dma1.reader.enable),
        ]

        # Gemmini cmd/resp signals
        cmd_payload = Signal(CMD_PAYLOAD_WIDTH)
        cmd_valid   = Signal()
        cmd_ready   = Signal()
        resp_payload = Signal(69)  # rd[5] + data[64]
        resp_valid   = Signal()

        self.comb += [
            cmd_payload.eq(self.cmd_deser.cmd_payload),
            cmd_valid.eq(self.cmd_deser.cmd_valid),
            self.cmd_deser.cmd_ready.eq(cmd_ready),
        ]

        # Gemmini ----------------------------------------------------------------------------------
        platform.add_source(gemmini_src)
        if dep is not None:
            platform.add_source(dep)

        self.specials += Instance("Gemmini",
            # Clock and Reset
            i_clk = ClockSignal("sys"),
            i_rst = ResetSignal("sys"),

            # AXI4 Master (bus) — Gemmini DMA to DRAM
            # AW Channel
            o_bus__awid     = axi_port.aw.id,
            o_bus__awaddr   = axi_port.aw.addr,
            o_bus__awlen    = axi_port.aw.len,
            o_bus__awsize   = axi_port.aw.size,
            o_bus__awburst  = axi_port.aw.burst,
            o_bus__awlock   = axi_port.aw.lock,
            o_bus__awcache  = axi_port.aw.cache,
            o_bus__awprot   = axi_port.aw.prot,
            o_bus__awqos    = axi_port.aw.qos,
            o_bus__awvalid  = axi_port.aw.valid,
            i_bus__awready  = axi_port.aw.ready,

            # W Channel
            o_bus__wid      = axi_port.w.id,
            o_bus__wdata    = axi_port.w.data,
            o_bus__wstrb    = axi_port.w.strb,
            o_bus__wlast    = axi_port.w.last,
            o_bus__wvalid   = axi_port.w.valid,
            i_bus__wready   = axi_port.w.ready,

            # B Channel
            i_bus__bid      = axi_port.b.id,
            i_bus__bresp    = axi_port.b.resp,
            i_bus__bvalid   = axi_port.b.valid,
            o_bus__bready   = axi_port.b.ready,

            # AR Channel
            o_bus__arid     = axi_port.ar.id,
            o_bus__araddr   = axi_port.ar.addr,
            o_bus__arlen    = axi_port.ar.len,
            o_bus__arsize   = axi_port.ar.size,
            o_bus__arburst  = axi_port.ar.burst,
            o_bus__arlock   = axi_port.ar.lock,
            o_bus__arcache  = axi_port.ar.cache,
            o_bus__arprot   = axi_port.ar.prot,
            o_bus__arqos    = axi_port.ar.qos,
            o_bus__arvalid  = axi_port.ar.valid,
            i_bus__arready  = axi_port.ar.ready,

            # R Channel
            i_bus__rid      = axi_port.r.id,
            i_bus__rdata    = axi_port.r.data,
            i_bus__rresp    = axi_port.r.resp,
            i_bus__rlast    = axi_port.r.last,
            i_bus__rvalid   = axi_port.r.valid,
            o_bus__rready   = axi_port.r.ready,

            # AXI4-Lite Slave (ctrl) — CSR control from PCIe
            # AW Channel
            i_ctrl__awaddr  = gemmini_ctrl_axi.aw.addr,
            i_ctrl__awprot  = gemmini_ctrl_axi.aw.prot,
            i_ctrl__awvalid = gemmini_ctrl_axi.aw.valid,
            o_ctrl__awready = gemmini_ctrl_axi.aw.ready,

            # W Channel
            i_ctrl__wdata   = gemmini_ctrl_axi.w.data,
            i_ctrl__wstrb   = gemmini_ctrl_axi.w.strb,
            i_ctrl__wvalid  = gemmini_ctrl_axi.w.valid,
            o_ctrl__wready  = gemmini_ctrl_axi.w.ready,

            # B Channel
            o_ctrl__bresp   = gemmini_ctrl_axi.b.resp,
            o_ctrl__bvalid  = gemmini_ctrl_axi.b.valid,
            i_ctrl__bready  = gemmini_ctrl_axi.b.ready,

            # AR Channel
            i_ctrl__araddr  = gemmini_ctrl_axi.ar.addr,
            i_ctrl__arprot  = gemmini_ctrl_axi.ar.prot,
            i_ctrl__arvalid = gemmini_ctrl_axi.ar.valid,
            o_ctrl__arready = gemmini_ctrl_axi.ar.ready,

            # R Channel
            o_ctrl__rdata   = gemmini_ctrl_axi.r.data,
            o_ctrl__rresp   = gemmini_ctrl_axi.r.resp,
            o_ctrl__rvalid  = gemmini_ctrl_axi.r.valid,
            i_ctrl__rready  = gemmini_ctrl_axi.r.ready,

            # Command stream (from PCIe DMA1 via deserializer)
            i_cmd__payload  = cmd_payload,
            i_cmd__valid    = cmd_valid,
            o_cmd__ready    = cmd_ready,

            # Response stream (tied off — accept and discard)
            o_resp__payload = resp_payload,
            o_resp__valid   = resp_valid,
            i_resp__ready   = 1,
        )

        # Leds -------------------------------------------------------------------------------------
        if with_led_chaser:
            self.leds = LedChaser(
                pads         = platform.request_all("user_led"),
                sys_clk_freq = sys_clk_freq)


# Build --------------------------------------------------------------------------------------------

def main():
    from litex.build.parser import LiteXArgumentParser
    parser = LiteXArgumentParser(platform=sqrl_acorn.Platform,
                                 description="Gemmini SoC on SQRL Acorn CLE-215+.")
    parser.add_target_argument("--flash",        action="store_true", help="Flash bitstream.")
    parser.add_target_argument("--variant",      default="cle-215+",  help="Board variant.")
    parser.add_target_argument("--sys-clk-freq", default=100e6,       type=float, help="System clock frequency.")
    parser.add_target_argument("--driver",       action="store_true", help="Generate PCIe driver.")
    parser.add_target_argument("--gemmini",      default=None,        type=str, help="Gemmini Verilog source (default: first file in verilog/).")
    parser.add_target_argument("--dep",          default=None,        type=str, help="Additional Verilog dependency (default: remaining files in verilog/).")
    parser.add_target_argument("--name",         default="Gemmini Acorn", type=str, help="SoC identifier.")

    args = parser.parse_args()

    # Auto-discover Verilog sources from verilog/ if not specified
    if args.gemmini is None:
        from glob import glob as _glob
        verilog_files = sorted(_glob("verilog/*.v"))
        if not verilog_files:
            parser.error("no --gemmini specified and no .v files found in verilog/")
        args.gemmini = verilog_files[0]
        if args.dep is None and len(verilog_files) > 1:
            args.dep = verilog_files[1]

    soc = BaseSoC(
        variant=args.variant,
        sys_clk_freq=args.sys_clk_freq,
        name=args.name,
        gemmini_src=args.gemmini,
        dep=args.dep,
        **parser.soc_argdict,
    )

    builder = Builder(soc, **parser.builder_argdict)
    if args.build:
        builder.build(**parser.toolchain_argdict)

    if args.driver:
        generate_litepcie_software(soc, os.path.join(builder.output_dir, "driver"))

    if args.load:
        prog = soc.platform.create_programmer()
        prog.load_bitstream(builder.get_bitstream_filename(mode="sram"))

    if args.flash:
        print(builder.get_bitstream_filename(mode="flash"))

if __name__ == "__main__":
    main()
