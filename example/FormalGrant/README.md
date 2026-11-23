# request/grant 示例：驱动和性质分开写

`test_grant.py` 定义了一个仿真驱动和两个性质。驱动负责复位、给 `request` 赋值和推进时钟。性质只接收同一个上升沿前后的端口值：

```python
def grant_requires_request(before, after):
    return (after["grant"] & ~before["request"]) == 0

def lane_5_granted(before, after):
    return after["grant"] == 0b100000
```

用例中的 `dut.verify(driver=drive_requests, assertions=[grant_requires_request], covers=[lane_5_granted], initial=..., depth=4, prove=True)` 把它们交给 pytest 的两个实例。

- **sim** 执行 `drive_requests`。驱动用第一拍复位，第二拍送入 `000010`。每次 `Step()` 都在输入稳定后、上升沿之前采集 `before`，在上升沿更新后采集 `after`。断言通过；本次驱动没有给第 5 路授权，cover 报告 `miss`。
- **formal** 只使用性质和环境约束。Picker 自动展开至 4 个上升沿。第一拍要求 `rst=1`，未约束的请求和后续复位由求解器选择。断言在每个沿上检查；`prove=True` 还执行 k 归纳。cover 独立搜索给定深度内的最早命中路径。正确 RTL 上断言为 `proved`，cover 在第 2 拍找到 `request=100000, grant=100000`。
- `initial(before)` 只约束第一个沿；可选的 `assume(before)` 约束每个被检查的沿。仿真也会核对驱动是否满足这些环境条件。`depth` 是 formal 的搜索界限；仿真监看驱动实际执行的所有沿。
- `verify` 返回按声明顺序排列的结果。formal 的 cover 命中时包含可回放轨迹。断言反例会打印在 pytest 失败信息中。未命中的 cover 单独报告，同时保留其他性质的结果。

## 运行

在本分支源码根目录激活与 Picker 构建匹配的 Python 环境。示例需要 Verilator、Yosys（或 yowasp-yosys）、z3-solver 和 pytest。

```sh
run_dir=$(mktemp -d)
./build/bin/picker export example/FormalGrant/Grant.sv --formal --tdir "$run_dir/UT_Grant"
PYTHONPATH="$PWD/integrations/pytest:$run_dir" python -m pytest -q example/FormalGrant/test_grant.py
```

`pytest.ini` 加载独立的 picker_pytest 插件并指定同步复位引脚与有效电平。在新目录重新导出并加入 `--rtl-define BROKEN_GRANT`，会启用一个只在请求为 `100000` 时把授权写成 `000001` 的错误。对这个包运行同一个文件，仿真样本仍然通过，formal 断言在第 2 拍失败，第 5 路的 cover 在 4 拍内也无法命中。

之前用 `dut.input(..., symbolic=True)` 让两个后端共享驱动的示例保留在 `test_scenario.py`；该文件可以用相同的 pytest 命令单独运行。
