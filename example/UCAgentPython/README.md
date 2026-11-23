# 用 pytest 分别管理仿真和 formal

## 六路仲裁器

`arbiter/test_sim.py` 用原生 DUT fixture 和 `api_request_lane` 检查第 1 路单独请求时能否在限定时间内得到授权。`arbiter/test_formal.py` 独立检查两个问题：所有获准端口是否都有请求，以及最后一路是否可达。两个文件分别收集为普通 pytest 用例，使用 `sim` 和 `formal` 标签筛选。两边共用 `arbiter_api.py` 的端口掩码函数，仿真另用带 Step 的事务函数。

在本分支源码根目录激活匹配的 Python 环境并导出一次 DUT：

```sh
out=$(mktemp -d)
rtl=../UCAgent/examples/Formal/arbiter
./build/bin/picker export "$rtl/arbiter.v" "$rtl/gnt2bin.v" --sname arbiter \
    --formal --tdir "$out/arbiter"
export PYTHONPATH="$PWD/integrations/pytest:$out"
suite=example/UCAgentPython/arbiter
python -m pytest -q "$suite" -m sim
python -m pytest -q "$suite" -m formal
python -m pytest -q "$suite"
```

仲裁器的两个 formal 用例可以直接读端口：

```python
import pytest
from arbiter.formal import cover
from arbiter_api import NUM_PORTS, lane_mask

pytestmark = pytest.mark.formal
LAST_LANE = lane_mask(NUM_PORTS - 1)


def test_grant_requires_request(dut):
    request = dut.request.value
    grant = dut.grant.value
    assert (grant & request) == grant, "每个获准端口都应有请求"


def test_last_lane_reachable(dut):
    cover("最后一路获准", dut.grant.value == LAST_LANE)
```

这段 RTL 在上升沿采样请求并更新授权。因此同一次检查中，`request.value` 表示上升沿前的输入，`grant.value` 表示该沿更新后的输出。`pytest.ini` 加载导出包的插件，指定首个上升沿的复位条件（`picker_reset = rst 1`）和搜索深度（`picker_formal_depth = 6`）。插件自行展开时钟。对每条 assert，先检查有界反例，再尝试归纳证明。对每个 cover，搜索一条在界内命中的轨迹。反例、未能完成证明、界内未命中覆盖目标都会使对应用例失败，pytest 报告区分这几种结果。

将 RTL 改为“当请求值为 32 时错发授权 1”，第 1 路的仿真通过，授权断言在第 2 个上升沿失败。pytest 显示失败断言的 Python 位置、沿号、相关端口的采样值，并为简单等式列出两侧的值和不同的位。完整反例与简短日志保存在该用例的 pytest 临时目录，终端会给出路径。

重新用本分支导出时，包内的 `formal-debug/design.sv` 保存 Yosys 实际读取的预处理源码，`design.json` 保存相应网表。对于直接连接同步寄存器的整组输出，日志可以用沿前端口值和常量判定数据选择器走了哪一支，再用沿后输出核对选出的数据。当前支持直接可读的选择位和等宽相等比较。遇到未观测的内部条件会标记 `unresolved`。这段解释只覆盖失败沿；原始 JSON 保留了用于回放的所有沿和输入。

## 复用 UCAgent 的 FSM 测试环境

`test_fsm.py` 的仿真用例直接使用 UCAgent 的 `FSM_api.py`、`dut` fixture 和 Toffee 覆盖组。单独的 formal 用例读取同名端口，用 Python 的 `if`、`assert` 和 `cover` 检查按键与脉冲。两个用例可与 UCAgent 原始测试一同运行。准备 UCAgent 使用的 pytoffee 和 toffee-test 后执行：

```sh
out=$(mktemp -d)
fsm=../UCAgent/examples/FSM
./build/bin/picker export "$fsm/FSM.v" --sname FSM --formal --tdir "$out/FSM"
PYTHONPATH="$PWD/integrations/pytest:$out:$fsm/unity_test/tests" python -m pytest -q -p picker_pytest --picker-dut=FSM \
    example/UCAgentPython/test_fsm.py \
    "$fsm/unity_test/tests/test_FSM_api_basic.py::test_api_FSM_step_and_check_pulse"
```

## formal 能读取哪些 Python 语句

插件读取所标记测试函数的源码，将每条断言和覆盖目标分别交给求解器。支持顶层端口的 `dut.<端口>.value`、函数体顶层的简单局部赋值、模块级整数和布尔常量、嵌套 if/else、比较、and/or/not、按位与或异或及取反、加减。运算遵循 Python 整数语义。if 分支中的 assert 只约束进入该分支的沿，分支内的 cover 要求在同一个沿既进入分支又命中目标。带循环、随机数、I/O 或 Step 的驱动放在普通仿真用例中。
