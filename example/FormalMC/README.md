# 用 FormalMC 运行 Picker 的 Python 性质

在 Picker 根目录用当前分支重新导出六路仲裁器。仿真和 formal 各自的 pytest 文件在 `example/UCAgentPython/arbiter`，其中的 Python 断言和 cover 可以直接复用。

```sh
source .venv/bin/activate
out=$(mktemp -d)
rtl=../UCAgent/examples/Formal/arbiter
./build/bin/picker export "$rtl/arbiter.v" "$rtl/gnt2bin.v" --sname arbiter \
    --formal --tdir "$out/arbiter"
export PYTHONPATH="$out"
suite=example/UCAgentPython/arbiter
python -m pytest -q "$suite" -m formal --picker-formal-backend=z3
python -m pytest -q "$suite" -m formal --picker-formal-backend=formalmc
```

第二次运行要求本机 PATH 中有 `FormalMC`。若使用提供 `ue FormalMC` 的 SSH 主机，可将第二条 pytest 命令换成以下命令。每条性质使用独立的远程临时目录，运行结束后把原生 work 目录复制回本地。远程作业路径保存在本地日志首行。

```sh
export PICKER_FORMALMC_HOST=172.38.8.191
python -m pytest -q "$suite" -m formal --picker-formal-backend=formalmc \
    --picker-formalmc-exec="$PWD/example/FormalMC/ue-formalmc"
```

## 每条性质如何求解

插件复用 `@pytest.mark.formal` 测试的 Python 表达式解析器，用带有明确位宽的线网生成 `assert property` 或 `cover property`，将导出包中的 RTL 和 checker 一同交给 FormalMC。pytest 报告给出每条性质的作业目录。其中 `checker.sv` 可以查看实际采样逻辑，`run.tcl` 可以复查时钟和初态约束，`formalmc.log` 记录控制台输出，完整的工具判定保存在 `work/avis.log`。反例或覆盖见证的波形位于 `work/avis/picker_goal/picker_goal.vcd`。

Python 读入的是同一沿的沿前输入和沿后寄存器输出。checker 在上升沿锁存输入，于下一采样点将它与上一次更新的寄存器输出对齐。辅助计数器 `age` 从 0 开始，首个沿按 pytest 的 `picker_reset` 配置约束。FormalMC 脚本显式初始化这个计数器，DUT 的其他同步寄存器保留其任意初态。assert 使用原生 prove，cover 只接受 `picker_formal_depth` 指定的沿数范围。超时或未决结果会使 pytest 报告未完成。

当前 Python 到 SVA 的路径要求单上升沿时钟、同步寄存器，性质读取的输出位须直接来自寄存器或常量。DUT 寄存器带初始化值的设计也会收到明确错误。带 Step 的 scenario 路径、JSON 反例回放和跨拍写入解释由现有 Z3 后端提供。

## 复用 checker 到 VC Formal FPV

在本地运行以下命令即可同时验证 Z3 性质并导出每条性质的标准 SystemVerilog 源文件，无需安装 FormalMC。

```sh
python -m pytest -q "$suite" -m formal --picker-emit-sva
```

pytest 报告会给出 `sva-1` 等作业目录。在该目录用 `files.f` 读入 `design.sv` 和 `checker.sv`，选择顶层 `picker_formal_top` 和上升沿时钟 `check_clk`，将辅助寄存器 `age` 的初值设为 0，并保留 checker 中的首沿复位假设。该命令报告的证明结果来自 Z3。VC Formal FPV 的原生启动、初态配置和结果回收仍需在有 VC Formal 的环境中验证。
