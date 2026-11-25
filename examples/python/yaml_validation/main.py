"""Authored documents fail with a file, a line, a column and a did-you-mean."""

from viewportai.core import SpecError
from viewportai.core.schema import validate
from viewportai.core.yaml import load_yaml

text = """tool:
  name: issue_refund
  input_schema: { type: object }
  provider_option: { anthropic: { defer_loading: true } }
"""

doc = load_yaml(text, file="tools/refund.yaml")
issues = validate("tool/v1", doc.value["tool"], at=["tool"], source=doc)
print(SpecError(issues, subject="tools/refund.yaml"))
