# `flow/eda_template/` — 脱敏 EDA 配置占位模板

> **安全红线**：本目录仅存放不含任何晶圆厂保密信息的环境变量占位模板，真实工艺库路径必须仅在受控内网环境中通过环境变量注入，严禁入仓。

示例占位环境变量（切勿填写真实保密路径或上传任何工艺库文件）：

```bash
export PDK_ROOT="/path/to/internal/pdk"
export STDCELL_LIB_TT="${PDK_ROOT}/lib/stdcell_tt.lib"
export STDCELL_LEF="${PDK_ROOT}/lef/stdcell.lef"
```
