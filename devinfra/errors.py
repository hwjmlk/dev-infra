"""dev-infra 共享异常。"""


class DevError(Exception):
    """面向用户的错误；CLI 直接打印消息，不带 traceback。"""
