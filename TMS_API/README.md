# TMS 接口自动化

| 目录 | 职责 |
| --- | --- |
| `interface/` | 按业务模块编写 `*_api.py`，构造请求并返回响应 |
| `lib/` | 按业务流程组合接口，提取后续步骤需要的单据 ID 和单号 |
| `testcase/` | 编写 `test_*.py`，使用 `Test` 类和 `test_*_link` 方法调用链路并断言结果 |

首个业务接口接入后，在 `wecharmer` 根目录单独运行 TMS 接口用例：

```powershell
python -m pytest -o addopts= TMS_API/testcase
```

命令沿用根目录的 pytest 收集规则，并覆盖默认运行参数。

## 业务链路

- `lib/account/login.py` 统一登录。
- `lib/order/create_order.py` 创建订单，运行入口的 `serviceIds` 决定委托服务。
- `lib/order/dispatch_order.py` 对已有订单按服务派单。
- `lib/order/order_attachment.py` 处理订单测试附件。

在 PyCharm 中从 `lib/order/create_order.py` 运行建单入口。
