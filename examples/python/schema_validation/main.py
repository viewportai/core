"""Authored documents are strict: an unknown key is an issue with a did-you-mean."""

# region budget-issues
from viewportai.core import stable_json
from viewportai.core.schema import validate

issues = validate("budget/v1", {"tokns": 1000, "cost_usd": -1})
print(
    stable_json([[i.path, i.code, i.suggestion] for i in issues])
)  # [["cost_usd","minimum",null],["tokns","unknown_key","tokens"]]
# endregion budget-issues
