# 一份 pytest 用例驱动仿真和 formal

`Grant.sv` 有六路请求。复位后，每个上升沿把当前请求中编号最低的有效位写入 `grant`，没有请求时写 0。`test_grant.py` 检查获准的每一位都有对应的请求。pytest 为每个标记的测试生成 `[sim]` 和 `[formal]` 两个实例。

## 运行

在本分支 Picker 源码根目录，激活与构建匹配的 Python 环境。示例需要 Verilator、Yosys（或 yowasp-yosys）、z3-solver 和 pytest。

```sh
run_dir=$(mktemp -d)
./build/bin/picker export example/FormalGrant/Grant.sv --formal --tdir "$run_dir/UT_Grant"
PYTHONPATH="$run_dir" python -m pytest -q example/FormalGrant/test_grant.py
```

`pytest.ini` 加载导出包中的 `UT_Grant.pytest_plugin` 并指定同步复位引脚和有效电平。两个测试各运行两种模式，共四项。pytest 的 Picker checks 中分别列出断言和 cover 的结果。

## 从输入到结果

导出时，Verilator 将 RTL 编译成可执行的仿真模型，Yosys 从同一份 RTL 导出 `model.smt2`。运行用例时，`dut.reset()` 用第一拍复位，并为下一拍撤销复位。用例的 `Step()` 再推进一拍，所以断言检查的是第 2 个上升沿后的输出。

| 用例操作 | 仿真 | Formal |
| --- | --- | --- |
| `input("request", sample=2, symbolic=True)` | 取 6 位具体值 2 | 建立一个新的 6 位变量 |
| `request.value = req`、`Step()` | 将 2 驱动到 DUT 并运行一个沿，得到 2 | 约束这一拍的请求等于该变量，输出遵守 Yosys 导出的状态转移 |
| `expect((grant & ~req) == 0)` | 检查这次输出 | 询问 Z3 是否存在一个输入让未请求的位获准，找不到则返回 `bounded_pass` |
| `cover(grant == 32)` | 样本 2 的结果为 `miss` | Z3 找到输入 32、输出 32，返回 `covered` 和可回放的轨迹 |

`dut.expect` 和 `dut.assert_` 使用相同的断言语义。`dut.assume` 约束从调用位置往后的查询，仿真样本也必须满足条件。互相矛盾的假设会使测试失败。`dut.cover` 报告当前检查点能否命中目标；未命中单独列出，不使 pytest 失败。formal 命中时，可将返回的 `Result` 交给 `result.replay(新建的原生DUT)`，逐拍比对输出。

`symbolic=False` 时，两种模式都使用 `sample`。同一个变量或未重新赋值的输入会保持原值；再次调用 `input` 才会获得新的符号变量。除配置的复位无效电平外，未驱动的普通输入初值为 0。输入写入在下一次 Step 的上升沿前生效，输出读取对应最近一个上升沿之后的值。端口与输入使用与 RTL 等宽的位向量。用 `dut.port("名称").value` 也可以访问与方法同名的端口。

上述 formal 查询只覆盖脚本已走过的拍数和当前显式检查点。对符号条件请用 `dut.assert_` 或 `dut.expect`，组合布尔条件可用 `&` 和 `|`。普通 Python `assert`、`if`、`and`、`or` 会要求一个具体的真值，不适合直接检查符号信号。

## 让工具找出一个错误输入

在新目录再次导出，加入 `--rtl-define BROKEN_GRANT`。此开关只在请求等于二进制 `100000` 时，把授权错误地写成 `000001`。对这个包运行同一个测试文件，两个仿真实例继续通过，两个 formal 实例都失败。失败信息中的反例包含每拍的 `request` 和 `grant`，其中第 2 拍为十进制 32 和 1。
