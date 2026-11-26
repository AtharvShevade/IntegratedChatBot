"""Enumeration (cvc-enumeration-valid) explanation: options split correctly, near-miss named."""
from backend.tools import report_lookup as rl

MSG = ("cvc-enumeration-valid: Value '{v}' is not facet-valid with respect to enumeration "
       "'[A) NBFC, B) Construction/ Development, C) Others (If others, then the same may be mentioned in the Remark Column)] '.")


def test_a_comma_inside_brackets_stays_in_its_option():
    got = rl._split_enumeration("A) NBFC, B) Construction/ Development, C) Others (If others, then the same may be mentioned)")
    assert got == ["A) NBFC", "B) Construction/ Development", "C) Others (If others, then the same may be mentioned)"]


def test_a_value_that_differs_only_in_spacing_names_the_allowed_option():
    text = rl._build_fallback_business_explanation({"message": MSG.format(v="B) Construction/Development,")})
    assert "differs from the allowed option 'B) Construction/ Development' only in spaces or punctuation" in text
    assert "(If others, then the same may be mentioned in the Remark Column)**" in text      # not split into 'If others, and then ...'


def test_a_value_with_no_near_option_has_no_hint():
    text = rl._build_fallback_business_explanation({"message": MSG.format(v="Zzz")})
    assert "differs from the allowed option" not in text and "is **Invalid**" in text
