# 用同一个 Picker Python 包做形式化检查和仿真回放

`SaturatingCounter.sv` 有一个刻意保留的错误。规格要求计数器达到 3 后保持，RTL 却继续做两位加法。`test_counter.py` 用 Python 表达这个性质，求出从同步复位开始的最短反例，再把每拍输入送进 Picker 导出的 Verilator DUT。整个过程无需开启波形。

## 运行

从本分支的 Picker 源码根目录运行。使用带 Python xspcomm 的 Picker 构建，激活与该构建匹配的 Python 环境。导出需要 Verilator 和 Yosys。已有原生 `yosys` 时可从安装命令中省略 `yowasp-yosys`。

```sh
python -m pip install pytest z3-solver yowasp-yosys
run_dir=$(mktemp -d)
./build/bin/picker export example/FormalCounter/SaturatingCounter.sv \
    --sim verilator --lang python --formal --tdir "$run_dir/UT_SaturatingCounter"
PYTHONPATH="$run_dir" PICKER_COUNTER_TRACE="$run_dir/counterexample.json" \
    python -m pytest -q example/FormalCounter/test_counter.py
cat "$run_dir/counterexample.json"
```

示例的五个测试预期全部通过。其中第一个测试要求形式化确实找到反例，并要求仿真逐拍复现。用于验证待交付 RTL 时，可直接用 `assert result.status == "proved", result.to_json()` 检查需要无界证明的性质。

| 上升沿（从 1 计数） | rst | en | 沿后 count |
| --- | --- | --- | --- |
| 1 | 1 | 任意 | 0 |
| 2 | 0 | 1 | 1 |
| 3 | 0 | 1 | 2 |
| 4 | 0 | 1 | 3 |
| 5 | 0 | 1 | 0，违反饱和性质 |

将 RTL 中的 `else if (en)` 改成 `else if (en && count != 2'd3)` 后重新导出，用同一性质执行 `prove=True, depth=1` 即可证明饱和成立。

## Python 接口

```python
from UT_SaturatingCounter.formal import Formal, when

def stays_saturated(before, after):
    return when(
        before["rst"] == 0,
        before["count"] == 3,
        expect=after["count"] == 3,
    )

def reset_first(before):
    return before["rst"] == 1

result = Formal().check(stays_saturated, initial=reset_first, depth=8)
```

读法是“在一个上升沿到来前，如果复位无效、计数已经是 3，那么在这个沿更新后，计数仍应是 3”。`when` 的前两项共同决定在哪些沿检查，`expect` 写这些沿上必须成立的结论。复位沿允许从 3 回到 0。`when` 表达的是性质；求解器仍能探索复位和未满的拍，才能找到从 0 到 3 的路径。

`initial=reset_first` 只要求第一个沿采到复位。`depth=8` 让 Z3 从第 1 个沿开始，逐沿搜索“条件都满足，但期望为假”的合法输入序列，到第 8 个沿为止。它找到第 5 拍后就返回，pytest 再把这五拍的具体输入送入 Verilator。用函数名作为结果名称；旧的 `check("自定义名称", 函数, ...)` 写法仍可用。

- `before` 和 `after` 是同一上升沿前后的端口字典。输入在这个沿前后保持相同，下一个沿的输入可以自由变化。端口位宽来自 RTL，单比特也是一位位向量，溢出遵循位宽。形式化运行时，`when` 用这些端口的符号值构造 Z3 公式；用仿真采样值调用同一个性质时，它返回 Python 布尔值。每一项都应写成布尔条件，如 `before["rst"] == 0`。避免对符号值使用普通 Python `if`、`and` 或 `or`。
- `initial(pre)` 只约束第一个采样点。`assume(pre)` 约束每个采样点。`depth` 以有效沿计数。回调应为只依赖于参数的纯表达式。普通 pytest 中的驱动、随机数、文件读写继续按 Python 执行。
- `fail` 附带可达反例的输入和沿前、沿后输出。`bounded_pass` 表示给定深度内各沿都通过。`prove=True` 加做 k 归纳，基例和归纳步骤均通过时返回 `proved`。`unknown` 附带超时或归纳失败原因。`infeasible` 表示环境约束已无合法前缀。`timeout_ms` 针对单次求解调用生效。
- `result.replay(fresh_dut)` 逐拍比较仿真实际输出，遇到差异报告沿号、采样阶段、端口及两端的值，并在成功时返回仿真采样结果。未初始化寄存器在形式化中可取任意值。为了可重复回放，应提供使相关状态确定的复位序列。首拍复位前的输出允许不同，首拍本身是失败沿时也会核对沿前输出。

## 实现范围

`--formal` 在生成 Verilator Python 扩展的同时，从相同的 RTL 文件清单用 Verilator 预处理，再用 Yosys 生成 SMT2 状态转移模型。`Formal.check` 在运行时通过 z3-solver 检查该模型；反例回放时才需要创建仿真 DUT。包内的 `formal-model.json` 记录时钟、端口方向和位宽，`model.smt2` 记录模型。

增加异步复位的版本见 `async_reset/SaturatingCounter.sv`。单顶层、单上升沿、普通位向量端口仍是本接口的范围。异步复位应直接连到标量顶层输入，Picker 从 Yosys 网表取得有效电平，在仿真启动时先驱动无效电平，以便首个复位动作可复现。寄存器复位值和更新逻辑均由 Yosys 建模。多时钟、锁存器、保留的存储器单元及黑盒超出本例支持范围。

## 同一条性质如何验证异步复位

```sh
async_dir=$(mktemp -d)
./build/bin/picker export example/FormalCounter/async_reset/SaturatingCounter.sv \
    --formal --tdir "$async_dir/UT_SaturatingCounter"
PYTHONPATH="$async_dir" PICKER_COUNTER_TRACE="$async_dir/wrap.json" \
    PICKER_PULSE_TRACE="$async_dir/reset-pulse.json" python -m pytest -q \
    example/FormalCounter/test_counter.py example/FormalCounter/check_reset_pulse.py
```

原来的五个测试和 `stays_saturated` 可以直接跑在异步复位版上。不指定额外输入时，最早失败仍在第 5 拍。为验证模型能看见纯粹发生在两个沿之间的复位，`check_reset_pulse.py` 给同一性质传入三拍输入前缀 `prefix`。先让计数到 1，再在时钟为低时拉高、撤销复位，之后的输入交给求解器。前缀只适用于有界搜索，每一项只约束写出的输入；对于更早就失败的性质，反例在失败沿结束。

| 采样点 | 异步复位版 count | 对同步版施加相同前缀 |
| --- | --- | --- |
| 第 2 个上升沿后 | 1 | 1 |
| 拉高 rst，clk 为低 | 0 | 1 |
| 撤销 rst，clk 仍为低 | 0 | 1 |
| 第 3 个上升沿后 | 1 | 2 |
| 首次违反饱和性质 | 第 6 个上升沿 | 第 5 个上升沿 |

两个版本都用 Yosys 的 `clk2fflogic` 降低寄存器，再由 `write_smt2` 生成状态转移模型。Picker 为求解与回放约定同一事件顺序：上一上升沿后保持输入，拉低时钟，在低电平采一次可自由设置的 `between` 输入，再设置本沿的 `inputs` 并采 `before`，最后拉高时钟采 `after`。时钟和输入分开驱动并求值。返回 JSON 中的沿号按 RTL 上升沿计数；Yosys 的内部转换步数不计入 `depth`。

回放在这些采样点比较端口值。`assume` 在 `before` 上生效，`between` 上的输入可用前缀单独指定。此例每两个上升沿之间提供一个额外低电平采样点，可表示一次在上升沿前已经撤销的复位脉冲。它验证的是数字事件顺序，复位撤销与时钟跳变重合、任意多个毛刺和物理脉宽不在本次实验范围。[Yosys clk2fflogic 文档](https://yosyshq.readthedocs.io/projects/yosys/en/v0.70/cmd/index_formal.html#clk2fflogic-convert-clocked-ffs-to-generic-ff-cells)
