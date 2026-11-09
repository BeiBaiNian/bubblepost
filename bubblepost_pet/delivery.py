"""消息投递结果语义。"""


class DeliveryUnknown(RuntimeError):
    """已尝试投递但无法确认结果；不支持幂等的通道不应自动重发。"""
