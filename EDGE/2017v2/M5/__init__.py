"""M5 distributed execution; Cloud imports do not require M1–M4."""
from .detectors import CloudFP32Detector, EdgeINT7Detector

def __getattr__(name):
    if name in ('M5Runner', 'M5RunResult'):
        from . import module
        return getattr(module, name)
    raise AttributeError(name)
