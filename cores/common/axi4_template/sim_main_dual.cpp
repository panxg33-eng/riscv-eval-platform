// cores/common/axi4_template/sim_main_dual.cpp
// 平台标准哈佛双口 AXI4 免写 C++ 通用 Verilator 仿真主控
//
// 接入方只需让顶层 RTL 模块对齐 core_axi4_dual_top.sv 的标准端口名（clk, resetn, trap, i_axi_*, d_axi_*），
// 并在 build_sim.sh 中传入编译宏即可零 C++ 接入统一 SRAM/MMIO/波形/访存延迟/随机反压底座：
//   -DAXI4_DUT_HEADER='"Vmy_core_soc.h"'
//   -DAXI4_DUT_CLASS=Vmy_core_soc
//   -DAXI4_DEFAULT_LOG='"my_core_sim.log"'
//   -DAXI4_TRAP_TAG='"MY_CORE_TRAP"'

#define AXI4_ENABLE_VERILATOR_RUNNER 1
#include "axi4_soc_base.hpp"

#ifndef AXI4_DUT_HEADER
#error "Please define -DAXI4_DUT_HEADER='\"V<top>.h\"' when compiling sim_main_dual.cpp"
#endif
#ifndef AXI4_DUT_CLASS
#error "Please define -DAXI4_DUT_CLASS=V<top> when compiling sim_main_dual.cpp"
#endif
#ifndef AXI4_DEFAULT_LOG
#define AXI4_DEFAULT_LOG "core_sim.log"
#endif
#ifndef AXI4_TRAP_TAG
#define AXI4_TRAP_TAG "CORE_TRAP"
#endif

#include AXI4_DUT_HEADER

int main(int argc, char **argv) {
  return riscv_eval::run_axi4_dual_port_sim<AXI4_DUT_CLASS>(
      argc, argv, AXI4_DEFAULT_LOG, AXI4_TRAP_TAG);
}
