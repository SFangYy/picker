# 用 FormalMC 运行 Picker 的 Python 性质

在 Picker 根目录用当前分支重新导出六路仲裁器。仿真和 formal 各自的 pytest 文件在 `example/UCAgentPython/arbiter`，其中的 Python 断言和 cover 可以直接复用。

```sh
source .venv/bin/activate
out=$(mktemp -d)
rtl=../UCAgent/examples/Formal/arbiter
./build/bin/picker export "$rtl/arbiter.v" "$rtl/gnt2bin.v" --sname arbiter \
    --formal --tdir "$out/arbiter"
export PYTHONPATH="$PWD/integrations/pytest:$out"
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

## 从 Python 断言直接构造 MC 原生 VDB

选择 `--picker-formal-backend=formalmc-vdb`。用 `picker export --formal` 重新打包 DUT 后，运行已有的仲裁器用例即可：

```sh
export PYTHONPATH="$PWD/integrations/pytest:$out"
python -m pytest -q example/UCAgentPython/arbiter/test_formal.py::test_grant_requires_request \
  --picker-formal-backend=formalmc-vdb
```

用例里的 `assert (grant & request) == grant` 检查每个获准位都有对应的请求。读取输入取驱动该次寄存器更新的值，读取已注册的输出取更新后的值。在 MC 的上升沿采样点，这等价于检查当前 grant 和上一拍 request。端口名来自用例，端口方向、位宽和时钟来自导出包。Python 按位核对 VDB 顶层端口，解析数据库为这些端口和原语分配的编号。Z3 的 bit-blast 将表达式展开成布尔逻辑，FormalMC 负责时序证明和反例搜索。

每个作业先从导出包的 RTL 生成零断言的 `base.vdb`，再用 Python 创建所需的连线、采样触发器、逻辑门和一个时钟断言。MC 从 `query.vdb` 加载断言并执行 prove，全程无需生成 SVA。作业目录中的 `binding.json` 给出 Python 源码位置、按低位到高位排列的端口对象编号及新增节点数。`work/avis.log` 保存 MC 的判定，反例文件是 `work/avis/picker_goal/picker_goal.vcd`。

在有 `ue FormalMC` 的 SSH 主机上复现 6 路和 8 路两组实验：

```sh
source .venv/bin/activate
export PICKER_FORMALMC_HOST=172.38.8.191
python test/scripts/verify_native_arbiter.py --exec "$PWD/example/FormalMC/ue-formalmc"
```

脚本从相邻 UCAgent 仓库取仲裁器源文件，也可以用 `--rtl-dir` 指定路径。它在临时目录里修改两个模块的 RTL 参数默认值，分别导出四个 DUT 包。故障版在只有最高位请求时错误地给第 0 位授权。四次均执行同一个 pytest 节点。脚本核对 MC 的证明状态，并从两个故障版的 VCD 独立读取相邻上升沿、验证违规位，结果写入 `results.json`。

当前原生适配器已在 FormalMC 2025.12_cea6c741 上验证。同步寄存器输出沿用上一拍输入与当前输出配对的方式。含异步复位的设计在同一个采样沿使用触发器的数据、时钟和异步置位或清零引脚计算沿后值，原电路中的触发器继续处理两沿之间的复位。支持单上升沿、已识别的布尔门和单个异步控制的原生触发器。解析器对其他 VDB 目录布局会报告具体限制。完整 BIU 的目录布局仍待适配。

从导出包直接运行时，可调用 `formal.prove(property_fn, backend="formalmc-vdb", executable=launcher, log_dir=directory)`。调用返回每条断言的状态和作业目录；失败抛出 AssertionError，其中包含 MC 的反例路径。直接调用无需导入 pytest。Z3 路径使用 `formal.prove(property_fn, log_dir=directory)`，在失败时记录可回放的 JSON、文本报告和逐事件 JSONL。已有依赖标记或夹具的用例可单独加载 `picker_pytest` 并用 `--picker-dut` 选择包。

### 验证两沿之间的复位脉冲

MC 对单边沿任务可以合并两沿之间的输入变化。对单异步复位的 VDB 任务，包在下降沿采样复位，分别检查采样为 0 和 1 的子性质。任一子性质失败即返回原生反例。两个子性质均证明通过，且 MC 报告两个边沿参与建模时，包才报告 proved。result.json 记录子任务状态和反例相对路径。

以下测试用两个受 en 控制的 2 位计数器检查这一点。正确版两个计数器采用异步复位。通过 SYNC_SECOND 编译故障版时，仅第二个计数器改用同步复位。两沿之间的复位脉冲可以使两者分离。

```sh
out=$(mktemp -d)
src=test/data/formal_reset
mkdir "$out/good" "$out/fault"
./build/bin/picker export "$src/ResetPair.sv" --formal --tdir "$out/good/ResetPair"
./build/bin/picker export "$src/ResetPair.sv" --formal --rtl-define SYNC_SECOND --tdir "$out/fault/ResetPair"
# 使用远程 MC 时设置 FORMALMC 为 ue-formalmc 启动器的绝对路径，并设置 PICKER_FORMALMC_HOST。
PYTHONPATH="$out/good" python -m pytest -q "$src/check_pair.py"
PYTHONPATH="$out/fault" python -m pytest -q "$src/check_pair.py"
```

第二次 pytest 应失败并给出原生 VCD。只有运行时实际见到的信号会出现在 MC 波形中。使用 `log_dir` 时，Picker 保存每条性质的源码位置、绑定和相位信息，Z3 可达失败另外生成回放 JSON 与跨拍追踪。当前已验证的 VDB 结构需要相应的原语或带常量的多路选择器。多个独立异步复位域及其他未识别的数据库布局会在运行时报告限制。
