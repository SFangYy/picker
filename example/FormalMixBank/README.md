# 从延迟报错的 Python 断言追到寄存器写入

本例保留了 MixBank 的故障 RTL 和原 Python 仿真用例。用例第 8 拍读出一对端口，第 12 拍才比较保存的元组。加入三个空闲周期的另一个参数也会在同一条 Python 断言失败。

在与 Picker 匹配的 Python 环境中安装 pyslang、pywellen、pytest 和 z3-solver。从源码根目录执行：

```sh
out=$(mktemp -d)
./build/bin/picker export example/FormalMixBank/MixBank.sv --sname MixBank \
    --formal -w dump.fst --tdir "$out/MixBank"
PYTHONPATH="$PWD/integrations/pytest:$out" python -m pytest -q example/FormalMixBank
```

示例的 pytest.ini 已加载独立的 Picker pytest 插件并启用 `--picker-history`。已有用例也可以在命令行使用 `-p picker_pytest --picker-dut=包名 --picker-history`。在 macOS 上若编译 Verilator FST 提示找不到 lz4.h，可在导出前将 Homebrew 的 lz4/include 加入 CPLUS_INCLUDE_PATH，将 lz4/lib 加入链接搜索路径。

终端给出每个失败用例的 `picker-history.jsonl`。按行读取即可看到断言位置、元组各项来自哪次端口采样、哪一项不同，以及该值来自哪次写入。每条 `register_write` 含使该赋值生效的条件及操作数、沿前 RHS 操作数、寄存器沿前和沿后值、导出包内预处理 RTL 的路径和行号。这里第 7 拍和第 5 拍都发生了同值写入。用例的另一组参数使写入链整体后移三拍。将低位分支中的异或改为加法，两组参数均通过。

仿真路径通过 Python 读端口的源码位置和返回元组的对象身份，将延迟比较连回采样，保留最近 512 个受支持的采样。当前支持两个局部变量的平坦整数元组相等比较，元组元素从直接的 `.value` 或 `int(...value)` 读取。需要 CPython 3.11+、空闲的 Python profiler、由单个 DUT fixture 注册的时钟，以及从开始连续记录的内部波形。本例在下降沿驱动，在上升沿前后取样。运行时只沿失配端口的依赖查询波形。

对带 `@pytest.mark.formal` 的逐沿断言，同一开关会在出现可达反例时输出 `picker-failure-*-history.jsonl`。它从断言和分支引用的输出出发，在导致失败的那个 Z3 模型中读取内部值。两条路径共用赋值索引及回查逻辑，支持平坦单时钟 always_ff、整寄存器非阻塞赋值、嵌套 if/else、直接别名和部分整型运算。回查沿数据操作数递归，记录每个分支条件在该沿的值。缺少可读信号、支持的写入点或核对值时，日志记录 `unresolved`。


启用历史记录时，每次失败同时生成可独立查询的 SQLite 索引。原始波形和 JSONL 仍可用于核对。在导出包的 Python 环境中逐级查询，例如：

```python
from MixBank.history_db import query

db = "results/test_delayed_readback_3_0/picker-history.sqlite"
checkpoint, = query(db)["events"]
reads = query(db, checkpoint["id"])["events"]
wrong = next(row for row in reads if row.get("mismatch"))
observation, = query(db, wrong["id"])["events"]
writes = [row for row in query(db, observation["id"])["events"]
          if row["event"] == "register_write"]
```

每个 ID 标识这一份历史中的事件；参数 limit 和 offset 用于分页。重现本例时可把 --basetemp 指向工作区里的新目录 results。为 UCAgent 设置 PICKER_FORMAL_RUNTIME 为可信 Picker 安装的 template/formal 绝对路径后，在 UnitTest 或 Python Formal 工作流中用 PickerHistory 执行同样的查询。
