"""熟食包装线批次放行：事件溯源式现场消息处理。

子模块：
- events：把按 wire_fields 顺序编码的现场帧解码为业务事件
- model：料批、清线凭证、打印请求与标签的领域状态
- engine：按现场时刻重放事件，逐包给出行/暂存/放行结论
- console：门店操作员命令行
"""

__all__ = ["events", "model", "engine", "console"]
