"""业务异常。抛它 = 让 API 返回 4xx 和统一响应体，而不是 500 堆栈。"""

from __future__ import annotations


class BizException(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class BusyException(BizException):
    """上一轮流水线还没跑完。它不是故障：接口回 409，定时入口记一条 warning 后让路。"""

    def __init__(self, message: str = "上一轮还在执行，等它结束再试（同一时间只跑一轮，避免重复出文档、重复推送）") -> None:
        super().__init__(message, status_code=409)
