# 用 pytest 运行 SymbiYosys

在当前分支的 Picker 根目录执行。环境需要 Verilator、Yosys、SBY、Z3 和可执行的 `yosys-abc`。也支持 YoWASP 提供的 `yowasp-yosys` 和 `yowasp-sby`，ABC 仍需在 PATH 中。

```sh
source .venv/bin/activate
out=$(mktemp -d)
./build/bin/picker export example/SymbiYosys/Complement.v --sname Complement \
    --formal --tdir "$out/Complement"
export PYTHONPATH="$PWD/integrations/pytest:$out"
suite=example/SymbiYosys/test_alarm.py
python -m pytest -q "$suite" --picker-formal-backend=sby -o 'picker_sby_prove_engines=abc pdr'
python -m pytest -q "$suite" --picker-formal-backend=sby -o 'picker_sby_prove_engines=smtbmc z3'
python -m pytest -q "$suite" --picker-formal-backend=sby --picker-sby-mode=bmc
```

复位后两个寄存器互补，随后同时翻转或保持。执行同一条 Python 断言 `assert dut.alarm.value == 0`，上面三次运行分别得到 `proved`、`unknown` 和 `bounded_pass`。第二个 pytest 命令会以失败退出。归纳可从两个寄存器都为 1 的不可达状态开始，先保持 `sample=0` 再置 1。ABC PDR 可以排除这类状态。

普通 `@pytest.mark.formal` 测试中的 `assert` 对应 SBY 的 prove 或 bmc 任务，`cover("目标", 条件)` 对应 cover 任务。每个任务的求解引擎可通过 pytest.ini 的 `picker_sby_prove_engines`、`picker_sby_bmc_engines`、`picker_sby_cover_engines` 配置。每行是 SBY 原生的一行引擎配置，可以配置多行。默认均为 `smtbmc z3`。SBY 决定该模式是否支持所选引擎。`picker_formal_depth` 提供 SBY 的 depth 配置，具体用途随模式和引擎变化。

Picker 从导出包的 Yosys 网表出发，按 Python 表达式的位宽生成布尔逻辑，并把目标写成 Yosys 的 `$assert` 或 `$cover` 单元。配置的首沿复位是 `$assume` 单元。SBY 第 0 个状态对应 Python 的第 1 个采样沿。输入取沿前值，输出使用该沿更新后的寄存器值重新计算，包括输出端的组合逻辑。SBY 的普通 Q 信号显示沿前值，见证中的 `picker_after_<输出名>` 给出 Python 读取的沿后值；如与设计名称冲突，附加下划线。

pytest 给出的任务目录包含 `design.json` 和标准 `job.sby`。可以用原生 SBY 再次运行，或者在新工作目录使用自己的引擎、超时和多任务配置。SBY 的日志、VCD 和 Yosys witness 等原生产物在 `work/` 下。Python 属性适配器目前支持导出器接受的单上升沿同步设计，遇到异步复位直接报告错误。SBY 见证到 Picker JSON 的回放和跨拍追踪尚未接入。

## 运行已有的 .sby 任务

每个新导出的 Python 包都提供轻量的 `sby_runner`，包括常规仿真包。可以在普通 pytest 中运行已有的单个 SBY 任务；调用原生任务无需安装 z3 的 Python 包。题设、模式和输入文件都由该工程的 .sby 指定。这条入口也适用于已有的多时钟或 live 工程，运行所需的前端和引擎须已安装。

```python
from Complement.sby_runner import run_sby

def test_native_proof(tmp_path):
    status = run_sby("verification/design.sby", tmp_path / "proof", task="prove")
    assert status == "PASS"
```

config 路径相对当前 Python 工作目录解析，.sby 的源文件路径相对 config 所在目录解析。每次运行使用新的工作目录。该原生入口按 .sby 所列文件验证设计；要验证 Picker 打包的具体模型，必须让 .sby 读取该模型。Python 形式化用例目前表达单沿 safety 和 cover，原生 live 任务沿用工程已有的活性性质。
