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
from UT_SaturatingCounter.formal import Formal

def stays_saturated(pre, post):
    return (pre["rst"] == 1) | (pre["count"] != 3) | (post["count"] == 3)

result = Formal().check("stays_saturated", stays_saturated,
                        initial=lambda pre: pre["rst"] == 1, depth=8)
```

- `pre` 和 `post` 是同一上升沿前后的端口字典。输入在这个沿前后保持相同，下一个沿的输入可以自由变化。端口位宽来自 RTL，单比特也是一位位向量，溢出遵循位宽。可用 Z3 表达式，或用如上所示的比较和 `|`、`&` 同时兼容具体值与符号值。避免 Python `and`、`or`、链式比较及对符号值执行 Python 分支。
- `initial(pre)` 只约束第一个采样点。`assume(pre)` 约束每个采样点。`depth` 以有效沿计数。回调应为只依赖于参数的纯表达式。普通 pytest 中的驱动、随机数、文件读写继续按 Python 执行。
- `fail` 附带可达反例的输入和沿前、沿后输出。`bounded_pass` 表示给定深度内各沿都通过。`prove=True` 加做 k 归纳，基例和归纳步骤均通过时返回 `proved`。`unknown` 附带超时或归纳失败原因。`infeasible` 表示环境约束已无合法前缀。`timeout_ms` 针对单次求解调用生效。
- `result.replay(fresh_dut)` 逐拍比较仿真实际输出，遇到差异报告沿号、采样阶段、端口及两端的值，并在成功时返回仿真采样结果。未初始化寄存器在形式化中可取任意值。为了可重复回放，应提供使相关状态确定的复位序列。首拍复位前的输出允许不同，首拍本身是失败沿时也会核对沿前输出。

## 实现范围

`--formal` 在生成 Verilator Python 扩展的同时，从相同的 RTL 文件清单用 Verilator 预处理，再用 Yosys 生成 SMT2 状态转移模型。`Formal.check` 在运行时通过 z3-solver 检查该模型；反例回放时才需要创建仿真 DUT。包内的 `formal-model.json` 记录时钟、端口方向和位宽，`model.smt2` 记录模型。

首版面向 Yosys Verilog 前端可综合的、单顶层、单上升沿、二值寄存器逻辑，使用默认模块参数和普通位向量输入输出。多时钟、异步复位、锁存器、保留的存储器单元及黑盒超出当前模型范围。端口轨迹可以说明哪个沿违反性质。追溯到内部 RTL 的具体赋值行、四态仿真等价性和求解性能优化均未在本例验证。
