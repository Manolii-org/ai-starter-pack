"""The subscription classifier reports a bounded reason code, never payload text."""

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
SPEC = importlib.util.spec_from_file_location("pr_classifier_reason", ROOT / "scripts/run-pr-classifier.py")
classifier = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(classifier)


class AutomationHold(RuntimeError):
    pass


@pytest.mark.parametrize(
    "exc,code",
    [
        (AutomationHold("unsafe_review_input"), "unsafe_review_input"),
        (RuntimeError("subscription_text_input_exhausted"), "subscription_text_input_exhausted"),
        (ValueError("Expecting value: line 1 column 1 (char 0) token=abc123secret"), "ValueError"),
        (KeyError("invoke_skills"), "invoke_skills"),
        (RuntimeError(), "RuntimeError"),
        (RuntimeError("UPPER_or spaced reason"), "RuntimeError"),
    ],
)
def test_hold_reason_is_a_code_or_the_exception_class(exc, code):
    assert classifier._hold_reason(exc) == code


def test_free_text_never_reaches_the_reason():
    secret = "api_key=sk-live-" + "x" * 24
    assert classifier._hold_reason(ValueError(secret)) == "ValueError"
