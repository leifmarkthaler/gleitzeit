"""
Structured decisions (gz.model_decision) - the offline check.

    from gleitzeit import decisions
    report = await decisions.check(manifest)          # a run's manifest (archive / export)
    report = await decisions.check_run(redis, run_id) # a live run's records

Each decision: verdict "verified" | "inconsistent" | "incomplete" | "missing", its status
(accepted / rejected) and the problems found. No model is called. See core/decision_check.py for
what is recomputed and what the check cannot establish.
"""

from .core.decision_check import check, check_run

__all__ = ["check", "check_run"]
