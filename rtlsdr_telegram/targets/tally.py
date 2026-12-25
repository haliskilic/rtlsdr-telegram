"""Per-hour numbers for the daily summary (Storage.tally)."""
from __future__ import annotations


def tally(storage, key: str, value: float, info: str = "", keep: str = "last") -> None:
    """Storage.tally(), or nothing when the storage does not keep tallies."""
    fn = getattr(storage, "tally", None)
    if fn is not None:
        fn(key, value, info=info, keep=keep)


def tally_pass(storage, satellite: str, got: bool, snr_db: float) -> None:
    """One finished satellite pass."""
    tally(storage, "pass_total", 1, keep="sum")
    if not got:
        tally(storage, "pass_empty", 1, keep="sum")
    if snr_db > 0:
        tally(storage, "pass_best_snr", round(snr_db, 1), satellite, keep="max")
