# 在 UCAgent 的原生 pytest 用例旁使用 SVA

UCAgent 的 UnityTest 模板通过 fixture 创建 DUT，调用 `api_*`、推进时钟，并用 Python `assert` 检查具体结果。它的 Formal 模板另外生成 SystemVerilog checker 和 wrapper。Picker 的 `export --sva <checker.sv>` 可让一个带 `bind` 的 checker 同时参与仿真和 formal；Python 用例继续按原方式运行。

## 六路仲裁器

假设两个源码库分别位于同一目录下的 `picker-formal` 和 `UCAgent`。在 Picker 源码根目录、匹配当前构建的 Python 环境下运行。安装 Verilator，以及带 `read_slang` 的 Yosys、SBY、Z3、pytest。已验证的 YoWASP 组合是 `yowasp-yosys 0.71.0.0.post1285` 和 PATH 下可执行的 `z3`。

```sh
out=$(mktemp -d)
rtl=../UCAgent/examples/Formal/arbiter
./build/bin/picker export "$rtl/arbiter.v" "$rtl/gnt2bin.v" --sname arbiter \
    --sva example/UCAgentSVA/arbiter_checker.sv --tdir "$out/arbiter"
PYTHONPATH="$out" python -m pytest -q example/UCAgentSVA/test_arbiter.py
```

`test_last_requester` 是为真实 arbiter RTL 新写的普通 pytest 用例。它创建原生 DUT，让第 5 路持续请求并检查授权。仿真编译启用 Verilator assertions 和 coverage，`cp_last_lane` 的实际命中次数可在临时目录的 `arbiter.dat` 中看到。`test_arbiter_sva[prove]` 和 `[cover]` 运行随包导出的标准 SBY 配置。三项测试中，只有仿真实例创建 DUT、调用 Step。使用原生工具链也可在包的 `sva/` 子目录中直接运行 `sby properties.sby prove` 或 `sby properties.sby cover`。

仲裁器把 `token & request` 写入寄存器 `grant`。并发 SVA 在上升沿对信号采样，此时看到的是前一个上升沿写入的值。因此 checker 用 `$past(request)` 检查对应的请求；辅助位保护了第一次采样和复位周期。cover 要求实际经历复位才允许命中，避免把任意上电令牌当成可达路径。没有把具体 pytest 测试序列用作 formal 的环境假设。

## 直接运行 UCAgent 已有的用例

这个例子使用 UCAgent 的 FSM 源码、原始 fixture、覆盖组和测试文件。执行环境还需要 UCAgent 使用的 pytoffee 和 toffee-test 依赖。

```sh
out=$(mktemp -d)
fsm=../UCAgent/examples/FSM
./build/bin/picker export "$fsm/FSM.v" --sname FSM \
    --sva example/UCAgentSVA/FSM_checker.sv --tdir "$out/FSM"
PYTHONPATH="$out" python -m pytest -q \
    "$fsm/unity_test/tests/test_FSM_api_basic.py::test_api_FSM_step_and_check_pulse"
(cd "$out/FSM/sva" && sby properties.sby)
```

YoWASP 安装使用 `yowasp-sby --yosys yowasp-yosys --smtbmc yowasp-yosys-smtbmc properties.sby`。FSM 原例在仿真中调用 API 并用 Python assert 核对读到的脉冲；另加的 checker 检查松开按键时不得输出脉冲，并覆盖按下时产生脉冲的场景。Toffee 的 `mark_function` 继续记录用例与功能点的关联。formal 的 cover 表示在 RTL 模型中存在一条达到目标的轨迹。

## 工具范围

`--sva` 适用于单顶层的 Verilator Python 导出。checker 作为源文件加入同一份文件清单并绑定至目标模块。包内的 `sva/design.sv` 来自 Verilator 对该清单的预处理，`sva/properties.sby` 用 Yosys 的 `read_slang`、SBY、Z3 处理 SVA。运行 prove 时要求设计至少含有一个 assert 单元，运行 cover 时要求至少有一个 cover 单元。默认任务按单时钟建模，cover 深度为 12，prove 用基例和归纳。见证文件和工具日志位于 SBY 任务输出目录。

已验证 `bind`、显式 `@(posedge clk)`、布尔表达式和一拍 `$past`。在所测版本中，含有 `property p; @(posedge clk) a |=> b; endproperty` 的探针被 formal 前端拒绝。不要打开跳过 assertions 的选项。使用完整时序 SVA 的既有工程可保留 UCAgent 原有 formal 工具流，并按目标前端分别核对支持的语法和采样语义。

本次实测：原始 FSM pytest 通过，Verilator 对 `cp_pressed_pulse` 计数为 1。仲裁器的仿真、prove、cover 三项 pytest 均通过；要求先经历复位的 `cp_last_lane` 在 SBY 的 step 4 命中。在临时 RTL 副本中使 `request=100000` 错授第 0 路后，Verilator 和 SBY 都报告 `ap_grant_requested` 失败。额外尝试放开时钟切换（SBY multiclock 模式）后，正确版在相同深度下的归纳结果为 UNKNOWN；此处的 PASS 属于上述默认单时钟模型。
