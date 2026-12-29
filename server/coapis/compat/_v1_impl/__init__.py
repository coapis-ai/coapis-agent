"""agentscope 1.0.21 的函数式工具实现, 原样 vendoring 进来(Apache-2.0)。

仅在 agentscope 2.x 下启用, 用于保住 execute_python_code / view_text_file /
write_text_file 的行为逐字一致 —— 自行重写语义极易与 v1 产生细微分歧,
而 v1 的实现本身就带若干怪行为(见 MEMORY), 复刻反而更危险。

禁止手工编辑这些文件; 需要变更时从 v1 包重新 vendor。
"""
