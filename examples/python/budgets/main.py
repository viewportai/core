"""Budgets limit resources; ranges constrain counts."""

# region budgets
from viewportai.core import check_budget, format_range, in_range, stable_json

checks = check_budget({"tokens": 1000, "cost_usd": 0.01}, {"tokens": 1240})
print(stable_json([c.message for c in checks]))  # ["1240 exceeds 1000","not measured"]
print(str(in_range(2, {"min": 1, "max": 3})).lower(), format_range({"min": 1}))  # true >= 1
# endregion budgets
