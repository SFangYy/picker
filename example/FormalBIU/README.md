# 用普通 pytest 验证 BIU 仲裁优先级

先用 `picker export --formal` 将 BIU 导出为可导入的 `e203_biu` 包。导出阶段只读取 RTL 及构建参数。`test_priority.py` 位于包外，使用包内的 `formal.prove` 验证同一函数中的两条断言。将导出目录的父目录加入 PYTHONPATH 后运行：

```sh
python -m pytest -q example/FormalBIU/test_priority.py
```

Python 程序也可以直接调用 `formal.prove(lsu_has_priority, log_dir="logs")`。Z3 找到反例时，包在新的子目录写入 failure.json（逐拍回放）、failure.log（源码位置与信号值）和 failure-history.jsonl（可解析的跨拍事件）。无法追到的 RTL 写入会记录为 unresolved。

`integrations/pytest` 是独立的可选组件。旧的 marked 用例可通过 `pip install ./integrations/pytest` 安装它，然后以 `-p picker_pytest --picker-dut=e203_biu` 指定目标。本示例直接使用 DUT 包的接口。
