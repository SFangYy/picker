# Sbuffer 写入三个条目后排空

本例复用 UCAgent 的 Sbuffer 顶层及两个子模块。Python 环境需与 Picker 导出的 Verilator 扩展匹配，并安装 pytest、z3-solver 和 Yosys（也支持 yowasp-yosys）。

在 picker-formal 根目录运行：

```sh
rtl=../UCAgent/examples/Sbuffer
out=$(mktemp -d)
./build/bin/picker export "$rtl/Sbuffer.v" "$rtl/SbufferData.v" "$rtl/ValidPLRUWrapper.v" \
    --sname Sbuffer --formal --tdir "$out/Sbuffer"
PYTHONPATH="$out" python -m pytest -q --basetemp="$out/results" example/FormalSbuffer/test_flush_drain.py
```

场景通过通道 0 向三个不同的缓存行写入各一个 64 位字，字节掩码均为 0xff。每笔入队均按上升沿前的 valid 和 ready 确认。三笔都被接受后，环境停止入队，拉高 sqempty，第 10 拍起保持 flush_valid。替换阈值设为 15。DCache 持续 ready，每次实际接收写回后的下一拍按该请求的 ID 返回 main-pipe hit，其余响应无效。

用例按地址和有效字节核对每笔写回数据，检查 ID 与响应一一匹配、每个地址恰好写回一次，并检查 flush_empty 只能在所有写回和响应完成以后出现。地址之间的写回顺序由 DUT 决定。

仿真和 formal 分别运行相同的输入驱动与检查逻辑，每一端使用自己观测到的握手与 ID。formal 侧用示例内的 FormalEdges 读取 Picker 导出的完整 Yosys 网表，并采用 clk2fflogic 和 write_smt2 -stbv 生成位向量状态。它在初始条件下求出合法状态，再用 Z3 逐步求解，每步将上一步求得的完整状态作为起点。这个方法检查一个给定环境下的可达轨迹，包括未复位寄存器的一种合法初值选择。

pytest 将每一端独立产生的事件写入用例临时目录中的 simulation.json 与 formal-witness.json，并检查二者一致。该结果只覆盖此输入序列和 DCache 响应策略；长时间背压、重试以及任意响应时序下的最终排空是不同的性质。
