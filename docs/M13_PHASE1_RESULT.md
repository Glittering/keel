# M13 Phase 1 验收记录（Host ↔ Core-1 C ABI v1）

> 日期：2026-12-27
> 环境：macOS Darwin arm64，Apple clang 21.0.0，Python 3.13.15
> 对应提交：P1.1 `15b0d96`；P1.2/P1.3 `a11fb1d`；P1.4 `f4e0e50`；P1.5 见本记录所在提交。

## 1. 实现交付

- `keel.corelang.compile_core_library()` 与 `keel core build FILE --emit-lib DIR`：
  - 输出 `core1_lib.c`、`core1.h`、`libkeelcore1.dylib/.so`、`manifest.json`（schema `keel.m13.coreabi.v1`，ABI v1）。
  - 导出纯函数（非 `main`、无 `print`/`extern`、标量/一维数值数组/固定字段 record 签名）为 `keel_core1_fn_<name>`；固定辅助符号 `keel_core1_abi_version`、`keel_core1_last_error_code`、`keel_core1_last_error_message`。
  - `-fvisibility=hidden` + 显式导出，`nm` 检查无内部 helper/全局状态泄漏。
- C 运行时从全局错误/分配状态改为线程局部（`_Thread_local`）单调用上下文；可执行文件 `main` 与库导出函数共用上下文；错误/分配/长跳转均在返回前清理，支持多线程并发调用。
- P1.5 record ABI：生成头 `core1.h` 在原型前输出 `CoreT_r_<Name>` 固定布局 typedef；manifest 增加 `records`（字段顺序/类型）；C wrapper 按值接收 record 参数、经 `CoreT_r_<Name> *out` 返回；Host 按 manifest 构建 `ctypes.Structure` 并公开 `lib.record_type(name)`，record 入参为严格键集合/字段类型的 dict，返回嵌套 dict。
- 共享库缓存 `compile_library_cached()`：按源码哈希/编译 flags/平台/硬件/编译器分桶，manifest 校验 library/header/C 哈希，篡改拒绝并重建，支持无编译器时复用完整缓存。
- Python Host 绑定 `keel.host.core_abi`：
  - `CoreLibrary.load(path)` 校验 schema、ABI 版本、文件哈希、导出符号；
  - 严格类型/数量/范围预检，拒绝 int/float/bool 之间隐式混用、bool 当 int、非一维/错误元素序列；
  - `CoreAbiTypeError`（C 调用前）、`CoreAbiArgumentError`（状态 2）、`CoreRuntimeError`（状态 1，带 `.code/.message`）、`CoreBufferTooSmallError`（状态 3，带 `.required_length`）；
  - 数组返回显式容量协议 + 默认两阶段查询长度；输入数组零拷贝借用只读 Host 缓冲区（Core-1 参数数组静态只读），不修改 Host 数据；
  - 数组输入转换用 `array.array`/`bytes` 快路径，严格类型校验使用 `set(map(type, ...))` + `array('q')` 溢出捕获。

## 2. 测试结果

- `tests/test_m13_core_abi.py`：**21 tests OK**（3.525s，含 P1.5 新增 3 项 record 测试），覆盖：
  - artifact/header/manifest 契约；无导出函数拒绝；CLI `--emit-lib`；缓存命中/篡改重建；
  - 标量/特殊浮点；数组输入输出/空数组/10 万元素单次调用/输入不被修改/非法元素；输出容量与所需长度；
  - 运行时错误码映射与错误后恢复；manifest/库篡改拒绝；导出符号可见性；
  - 重复调用（3000 次含错误路径）RSS 增长实测 **0.0 MB**（阈值 <64MB）；4 线程 × 200 次并发调用（含错误隔离）全部正确；
  - ASan/UBSan 共享库 + C harness 干净运行；
  - P1.5 record：`Inner{int,float}`（16B，偏移 0/8）与嵌套 `Pair{Inner,bool}`（24B，偏移 0/16）的 ctypes 布局与生成 C 头 harness 的 `sizeof`/`offsetof` 完全一致；`make_inner`/`shift_inner`/`make_pair`/`flip_pair`/`nested_x` 按值与嵌套读写正确；缺字段/多字段/错误标量类型/非 dict 全部在 C 调用前抛 `CoreAbiTypeError`；
  - 10 万元素数组对比：进程内 ABI 中位数 **1.77–2.01 ms**，子进程文本协议中位数 **7.35–9.48 ms**（多次运行波动；最新 9 次测量为 `7.349 ms` vs `1.771 ms`，约 **4.15x**，输入文本预先构造，对 subprocess 路径偏有利）；测试断言 in-process < subprocess。
- 回归：P1.4 的 8 模块 **74 tests OK**（37.165s，`/tmp/m13_p14_reg.log`）；P1.5 后运行 6 个 Core-1/CLI 模块共 47 tests，其中既有负载敏感计时用例 `test_five_core1_benchmarks_vs_clang_c_and_cpython` 在并发回归进程中失败（geomean_vs_c=0.748），单独重跑通过（`/tmp/m13_p15_bench_isolated.log`），其余 46 项通过；未修改该计时阈值。日志：`/tmp/m13_p15_red.log`、`/tmp/m13_p15_all.log`、`/tmp/m13_p15_reg.log`。
- **Phase 1 出口门**：P1.1–P1.5 全部完成；ABI v1 契约（标量/数组/固定 record、TLS 错误、所有权、严格预检、哈希/符号校验）已实现并由 21 项 ABI 测试与既有 Core-1 回归验证；可进入 Phase 2（项目清单/构建图/统一 build）。

## 3. 已知限制 / 后续

- record ABI 当前仅支持固定字段 record（标量/嵌套 record），不支持 record 数组或含动态类型字段；布局依赖平台 C ABI 自然对齐，本次仅在 macOS arm64 实测，Linux 分支待实机/CI 验证。
- 输出数组目前最大长度/输出由 Host 按显式容量或两阶段查询处理；尚无字符串/对象/动态结构跨层（按计划不做）。
- 缓存目前对库文件校验完整；无编译器时扫描已有缓存条目复用（实现已有，后续项目层测试补充）。
- Linux `.so` 编译分支已按平台名生成，但本机 macOS 未实机验证；Phase 6/CI 跨平台时验证。