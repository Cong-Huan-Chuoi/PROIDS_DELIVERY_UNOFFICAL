
"""
PRO-IDS M1 package.

Flow ingestion and request generation.
"""

from .request import FlowRequest
from .module import M1Module
from .request_producer import RequestProducer

__all__ = [
    "FlowRequest",
    "M1Module",
    "RequestProducer",
]
