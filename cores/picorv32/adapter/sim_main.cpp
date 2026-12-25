// cores/picorv32/adapter/sim_main.cpp
// PicoRV32 (picorv32_axi) 统一 AXI4 Verilator 仿真主控：
//   直接复用 cores/common/axi4_soc_base.hpp 的标准单口 AXI4 驱动模板，无需重复编写 SRAM/MMIO/反压/波形样板代码。

#define AXI4_ENABLE_VERILATOR_RUNNER 1
#include "axi4_soc_base.hpp"
#include "Vpicorv32_soc.h"

int main(int argc, char **argv) {
  return riscv_eval::run_axi4_single_port_sim<Vpicorv32_soc>(
      argc, argv, "picorv32_sim.log", "PICORV32_TRAP");
}
