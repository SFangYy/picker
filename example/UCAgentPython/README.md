# 用普通 Python 断言检查 UCAgent DUT

`test_fsm.py` 复用 UCAgent 已有的 `FSM_api.py`、pytest 的 `dut` fixture 和 Toffee 覆盖组。仿真在读到端口后调用 `check_key_output(key_in, pulse_out)`。函数内可直接写 Python 的 `if` 和 `assert`。`cover("名称", 表达式)` 在仿真中记录该次调用是否命中，打开 INFO 日志即可看到。原有的 `mark_function` 仍用于 Toffee 的功能点映射。

formal 测试将同一个函数传给 `Formal().check_python`。Picker 从该函数的 Python 源码提取 assert 和 cover。在同一上升沿，按形参名称读取顶层端口，输入取沿前已稳定的值，输出取沿后值。formal 自行展开时钟，请求在各拍可自由变化；仿真的样本不会成为约束。`initial` 可以要求第一拍复位，`prove=True` 在有界搜索后还会尝试归纳证明断言。每条 cover 单独寻找指定深度内的可达样本。断言失败会让 pytest 失败并包含具体输入轨迹。cover 未命中会报告 `unreached`；需要强制命中时可对返回的 Result 状态写 pytest 断言。

## 复跑六路仲裁器

在本分支源码根目录，激活与 Picker 构建匹配的 Python 环境，并准备 Verilator、Yosys、z3-solver 和 pytest。

```sh
out=$(mktemp -d)
rtl=../UCAgent/examples/Formal/arbiter
./build/bin/picker export "$rtl/arbiter.v" "$rtl/gnt2bin.v" --sname arbiter \
    --formal --tdir "$out/arbiter"
PYTHONPATH="$out" python -m pytest -q --log-cli-level=INFO example/UCAgentPython/test_arbiter.py
```

仿真 fixture 把输入设成即时写入，以便驱动值在 Step 的上升沿之前生效。实际施加的样本没有给第 5 路授权，formal 可以找到该路获准的轨迹。在 RTL 副本中将 `request=100000` 时的授权改为 `000001`，这些仿真样本仍通过；formal 找到失败输入。将输出轨迹回放给原生 Verilator DUT 后，同一个 Python `assert` 也会失败。

## 复用真实 FSM 测试环境

准备 UCAgent 用到的 pytoffee 和 toffee-test 后，可同时运行本示例和仓库里的原始用例：

```sh
out=$(mktemp -d)
fsm=../UCAgent/examples/FSM
./build/bin/picker export "$fsm/FSM.v" --sname FSM --formal --tdir "$out/FSM"
PYTHONPATH="$out:$fsm/unity_test/tests" python -m pytest -q --log-cli-level=INFO \
    example/UCAgentPython/test_fsm.py \
    "$fsm/unity_test/tests/test_FSM_api_basic.py::test_api_FSM_step_and_check_pulse"
```

## 当前可提取的 Python 语义

检查函数需有可读取的 Python 源码，使用与顶层端口同名的位置参数。支持嵌套 if/else、assert、cover、整数和布尔常量、比较、and/or/not、按位与或异或及取反、加减。以 Python 整数语义处理位宽，例如对无符号端口取反会产生负整数。随机数、循环、对象方法和文件 I/O 可以继续用在 pytest 驱动中，放入性质函数则会报错。一个断言表示在该沿的分支条件成立时要求表达式成立；cover 要求同一沿的分支条件与目标都成立。此版本共享逐沿的性质，运行的 RTL 仍由 `--formal` 从已有设计导出。
