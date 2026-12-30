"""Agentic case triage: hypotheses, facts, assessments and Bayesian verdict scoring.

Kept apart from ``tracecat.cases`` on purpose so the feature stays reversible:
it owns its own tables and never adds columns to ``case``.
"""
