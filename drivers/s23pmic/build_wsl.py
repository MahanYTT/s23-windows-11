import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "scripts")))
from build_driver_wsl import build_wdm_driver

build_wdm_driver(
    driver_name="s23pmic",
    drv_dir=os.path.dirname(os.path.abspath(__file__)),
    caller_file=__file__,
    extra_exports=['KeInitializeEvent', 'KeInitializeSpinLock', 'KeAcquireSpinLockRaiseToDpc', 'KeReleaseSpinLock'],
)
